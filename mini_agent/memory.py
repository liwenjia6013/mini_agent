"""Cross-session memory: bot_remember / bot_recall / bot_forget.

Three scopes: `own` (per owner id: "main" for the single-chat agent, bot id for group
members), `group` (per group id), `team` (global). Entries live in
`<base_dir>/memory/entries.json` (atomic write, corruption-tolerant). `always` entries
are injected into the system prompt as a "# Memory" block.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid

__all__ = ["Memory", "build_memory_tools", "MEMORY_SCOPES", "MEMORY_TOOL_NAMES"]

MEMORY_SCOPES = ("own", "group", "team")
MEMORY_TOOL_NAMES = ("bot_remember", "bot_recall", "bot_forget")

# Memory instances are transient (web.py/`groups.py` build one per call), but they all
# share the same files — so the read-modify-write lock must be module-level.
_lock = threading.RLock()


class Memory:
    """File-backed memory store. Stateless-ish: every op re-reads the file, so multiple
    instances (main session + group bots) stay consistent."""

    def __init__(self, base_dir: str) -> None:
        self.path = os.path.join(base_dir, "memory", "entries.json")

    def _load(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return []
        entries = data.get("entries") if isinstance(data, dict) else data
        return entries if isinstance(entries, list) else []

    def _save(self, entries: list[dict]) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"entries": entries}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def remember(self, scope: str, key: str, text: str, topic: str = "", always: bool = False, by: str = "") -> dict:
        entry = {"id": uuid.uuid4().hex[:8], "scope": scope, "key": key, "text": text,
                 "topic": topic or "", "always": bool(always), "created": time.time(), "by": by or ""}
        with _lock:
            entries = self._load()
            entries.append(entry)
            self._save(entries)
        return entry

    def recall(self, query: str = "", pairs=None) -> list[dict]:
        """Return entries whose (scope, key) is in `pairs` (None = all) and whose text/topic
        contains `query` (case-insensitive; empty = all)."""
        q = (query or "").strip().lower()
        wanted = set(pairs) if pairs is not None else None
        out: list[dict] = []
        for e in self._load():
            if wanted is not None and (e["scope"], e.get("key")) not in wanted:
                continue
            if q and q not in e.get("text", "").lower() and q not in (e.get("topic") or "").lower():
                continue
            out.append(e)
        return out

    def forget(self, pairs, id: str | None = None, text: str | None = None) -> bool:
        wanted = set(pairs)
        with _lock:
            entries = self._load()
            remaining: list[dict] = []
            dropped = False
            for e in entries:
                if (e["scope"], e.get("key")) not in wanted:
                    remaining.append(e)
                    continue
                if id is not None and e["id"] == id:
                    dropped = True
                    continue
                if id is None and text is not None and e["text"] == text:
                    dropped = True
                    continue
                remaining.append(e)
            if dropped:
                self._save(remaining)
            return dropped

    def block(self, pairs) -> str:
        """`always` entries for the given (scope, key) pairs, joined as a '# Memory' block."""
        wanted = set(pairs)
        lines = []
        for e in self._load():
            if e.get("always") and (e["scope"], e.get("key")) in wanted:
                lines.append(f"- {e['text']}")
        if not lines:
            return ""
        return "# Memory\n" + "\n".join(lines) + "\n"


def build_memory_tools(memory: Memory, own_key: str, group_key, allowed_scopes) -> list[dict]:
    """The three memory tools bound to a context.

    own_key: owner id for the `own` scope ("main" or a bot id). group_key: gid for `group`
    (None when the caller is the single-chat agent). allowed_scopes: set of scope names.
    """

    def _key_for(scope: str):
        if scope == "own":
            return own_key
        if scope == "group":
            return group_key
        if scope == "team":
            return ""
        return None

    def _pairs(scope=None):
        if scope is not None:
            k = _key_for(scope)
            return [(scope, k)] if k is not None else []
        return [(s, _key_for(s)) for s in allowed_scopes if _key_for(s) is not None]

    def _remember(args, ctx):
        text = str(args.get("text") or "").strip()
        if not text:
            return {"content": "bot_remember 需要 text", "isError": True}
        scope = str(args.get("scope") or "own").strip() or "own"
        if scope not in allowed_scopes:
            return {"content": f"该作用域不可用：{scope}（可用：{'/'.join(sorted(allowed_scopes))}）", "isError": True}
        key = _key_for(scope)
        if key is None:
            return {"content": f"该作用域不可用：{scope}", "isError": True}
        entry = memory.remember(scope, key, text, str(args.get("topic") or "").strip(),
                                bool(args.get("always")), own_key)
        return {"content": json.dumps(entry, ensure_ascii=False)}

    def _recall(args, ctx):
        query = str(args.get("query") or "").strip()
        scope = str(args.get("scope") or "").strip() or None
        if scope is not None and scope not in allowed_scopes:
            return {"content": f"该作用域不可用：{scope}", "isError": True}
        return {"content": json.dumps(memory.recall(query, _pairs(scope)), ensure_ascii=False)}

    def _forget(args, ctx):
        eid = str(args.get("id") or "").strip()
        text = str(args.get("text") or "").strip()
        if not eid and not text:
            return {"content": "bot_forget 需要 id 或 text", "isError": True}
        dropped = memory.forget(_pairs(), id=eid or None, text=text or None)
        if not dropped:
            return {"content": "没找到可删除的记忆（或不在你的权限范围内）", "isError": True}
        return {"content": "已删除"}

    return [
        {
            "name": "bot_remember",
            "description": (
                "记一条跨会话记忆。scope：own（仅自己）/ group（本群共享）/ team（团队共享），默认 own；"
                "always=true 时会自动进入你的系统提示；topic 可选，便于分类。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要记住的内容（必填）"},
                    "scope": {"type": "string", "description": "own / group / team，默认 own"},
                    "topic": {"type": "string", "description": "分类主题（可选）"},
                    "always": {"type": "boolean", "description": "是否总是注入系统提示，默认 false"},
                },
                "required": ["text"],
            },
            "execute": _remember,
        },
        {
            "name": "bot_recall",
            "description": "搜索记忆。query 为空返回全部；scope 可选（own/group/team），不填则搜你有权访问的所有作用域。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "子串匹配（不区分大小写）"},
                    "scope": {"type": "string", "description": "own / group / team，可选"},
                },
                "required": [],
            },
            "execute": _recall,
        },
        {
            "name": "bot_forget",
            "description": "删除一条记忆。传 id（或 text 精确匹配）；只能删你有权访问的作用域内的条目。",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "记忆条目 id"},
                    "text": {"type": "string", "description": "记忆原文（精确匹配）"},
                },
                "required": [],
            },
            "execute": _forget,
        },
    ]
