"""Scheduled tasks: fire a prompt into a session on a schedule.

Storage lives in `<base_dir>/schedules.json` (atomic write, thread-safe, corruption
tolerant). A background thread calls `ScheduleStore.tick(now, fire)`; `fire` is passed in by
the web layer so the store stays testable without a live HTTP server.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timedelta

__all__ = ["ScheduleStore", "next_run", "parse_when", "build_schedule_tools", "SCHEDULE_TOOL_NAMES"]

SCHEDULE_TOOL_NAMES = ("schedule_create", "schedule_list", "schedule_view", "schedule_edit")

_lock = threading.RLock()


def _parse_at(s: str) -> datetime:
    return datetime.strptime(s.strip(), "%Y-%m-%d %H:%M")


def _parse_hhmm(s: str) -> tuple[int, int]:
    t = datetime.strptime(s.strip(), "%H:%M")
    return t.hour, t.minute


def next_run(when: dict, after: float) -> float | None:
    """Epoch seconds of the next fire time strictly after `after` (once → its fixed time)."""
    t = datetime.fromtimestamp(after)
    typ = when.get("type")
    if typ == "once":
        return _parse_at(when["at"]).timestamp()
    if typ == "daily":
        hh, mm = _parse_hhmm(when["at"])
        candidate = t.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if candidate.timestamp() <= after:
            candidate += timedelta(days=1)
        return candidate.timestamp()
    if typ == "minutes":
        return after + int(when["every"]) * 60
    return None


def parse_when(args: dict, now: float) -> tuple[dict | None, str | None]:
    """Build a `when` dict from tool args. Exactly one of at/daily/every_minutes."""
    at = args.get("at")
    daily = args.get("daily")
    every = args.get("every_minutes")
    given = [x for x in (at, daily, every) if x not in (None, "")]
    if len(given) != 1:
        return None, "必须且只能指定 at / daily / every_minutes 之一"
    if at not in (None, ""):
        try:
            dt = _parse_at(str(at))
        except ValueError:
            return None, f"at 格式非法（需 YYYY-MM-DD HH:MM）：{at}"
        if dt.timestamp() <= now:
            return None, "at 不能是过去时间"
        return {"type": "once", "at": str(at).strip()}, None
    if daily not in (None, ""):
        try:
            _parse_hhmm(str(daily))
        except ValueError:
            return None, f"daily 格式非法（需 HH:MM）：{daily}"
        return {"type": "daily", "at": str(daily).strip()}, None
    if every not in (None, ""):
        try:
            n = int(every)
        except (TypeError, ValueError):
            return None, f"every_minutes 必须是整数：{every}"
        if n < 1:
            return None, "every_minutes 必须 >= 1"
        return {"type": "minutes", "every": n}, None
    return None, "必须且只能指定 at / daily / every_minutes 之一"


class ScheduleStore:
    def __init__(self, base_dir: str) -> None:
        self.path = os.path.join(base_dir, "schedules.json")

    def _load(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return []
        tasks = data.get("schedules") if isinstance(data, dict) else data
        return tasks if isinstance(tasks, list) else []

    def _save(self, tasks: list[dict]) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"schedules": tasks}, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def list(self) -> list[dict]:
        with _lock:
            return self._load()

    def get(self, sid: str) -> dict | None:
        with _lock:
            for t in self._load():
                if t["id"] == sid:
                    return t
        return None

    def create(self, title: str, prompt: str, target: str, when: dict, now: float) -> dict:
        task = {"id": "s_" + uuid.uuid4().hex[:8], "title": title, "prompt": prompt, "target": target,
                "when": when, "enabled": True, "created": now, "last_run": None,
                "next_run": next_run(when, now)}
        with _lock:
            tasks = self._load()
            tasks.append(task)
            self._save(tasks)
        return task

    def toggle(self, sid: str, enabled: bool) -> dict | None:
        with _lock:
            tasks = self._load()
            for t in tasks:
                if t["id"] == sid:
                    if enabled and t.get("next_run") is None:
                        if t["when"].get("type") == "once":
                            # a completed once task: only resumable if its fixed time is still ahead
                            nr = next_run(t["when"], time.time())
                            if nr is None or nr <= time.time():
                                self._save(tasks)
                                return t  # enabled stays False → caller reports "cannot resume"
                            t["next_run"] = nr
                        else:
                            t["next_run"] = next_run(t["when"], time.time())
                    t["enabled"] = bool(enabled)
                    self._save(tasks)
                    return t
        return None

    def delete(self, sid: str) -> bool:
        with _lock:
            tasks = self._load()
            remaining = [t for t in tasks if t["id"] != sid]
            if len(remaining) == len(tasks):
                return False
            self._save(remaining)
            return True

    def edit(self, sid: str, changes: dict) -> dict | None:
        with _lock:
            tasks = self._load()
            for t in tasks:
                if t["id"] == sid:
                    t.update(changes)
                    self._save(tasks)
                    return t
        return None

    def tick(self, now: float, fire) -> list[str]:
        """Fire every due enabled task; update last_run/next_run (once → disable).

        fire(task) -> bool: True when it actually fired. A busy session (False) on a `once`
        task keeps it enabled so it retries on the next tick; recurring tasks skip the busy
        occurrence (next_run advances).
        """
        with _lock:
            tasks = self._load()
        due = [t for t in tasks
               if t.get("enabled") and isinstance(t.get("next_run"), (int, float)) and t["next_run"] <= now]
        updates: list[tuple[str, float, float | None, bool | None]] = []
        for t in due:
            ok = False
            try:
                ok = bool(fire(t))
            except Exception:  # noqa: BLE001 - a fire failure must not stall the tick
                ok = False
            if t["when"]["type"] == "once" and not ok:
                continue  # busy: retry next tick
            if t["when"]["type"] == "once":
                updates.append((t["id"], now, None, False))
            else:
                # recurring: keep enabled as-is (fire may have toggled it off for a missing
                # session — `None` means "don't touch", so that side effect survives)
                updates.append((t["id"], now, next_run(t["when"], now), None))
        if not updates:
            return []
        with _lock:
            current = self._load()
            by_id = {x["id"]: x for x in current}
            for sid, last, nxt, en in updates:
                cur = by_id.get(sid)
                if cur is None:
                    continue
                cur["last_run"] = last
                cur["next_run"] = nxt
                if en is not None:
                    cur["enabled"] = en
            self._save(current)
        return [u[0] for u in updates]


def build_schedule_tools(store: ScheduleStore, session_id: str) -> list[dict]:
    """The four schedule tools, mounted on the main single-chat agent only."""

    def _err(msg):
        return {"content": msg, "isError": True}

    def _create(args, ctx):
        title = str(args.get("title") or "").strip()
        prompt = str(args.get("prompt") or "").strip()
        if not title or not prompt:
            return _err("schedule_create 需要 title 和 prompt")
        when, err = parse_when(args, time.time())
        if err:
            return _err(err)
        target = str(args.get("target") or "").strip() or session_id
        task = store.create(title, prompt, target, when, time.time())
        return {"content": json.dumps(task, ensure_ascii=False)}

    def _list(args, ctx):
        return {"content": json.dumps(store.list(), ensure_ascii=False)}

    def _view(args, ctx):
        sid = str(args.get("id") or "").strip()
        t = store.get(sid) if sid else None
        if t is None:
            return _err(f"找不到定时任务：{sid}")
        return {"content": json.dumps(t, ensure_ascii=False)}

    def _edit(args, ctx):
        sid = str(args.get("id") or "").strip()
        if not sid:
            return _err("schedule_edit 需要 id")
        action = str(args.get("action") or "pause").strip()
        if action in ("pause", "resume"):
            t = store.toggle(sid, action == "resume")
            if t is None:
                return _err(f"找不到定时任务：{sid}")
            if action == "resume" and not t.get("enabled"):
                return _err(f"该任务的时间已过，无法 resume")
            return {"content": json.dumps(t, ensure_ascii=False)}
        if action == "delete":
            if not store.delete(sid):
                return _err(f"找不到定时任务：{sid}")
            return {"content": f"已删除 {sid}"}
        if action == "update":
            changes: dict = {}
            if "title" in args:
                title = str(args["title"] or "").strip()
                if not title:
                    return _err("title 不能为空")
                changes["title"] = title
            if "prompt" in args:
                prompt = str(args["prompt"] or "").strip()
                if not prompt:
                    return _err("prompt 不能为空")
                changes["prompt"] = prompt
            if "target" in args and str(args["target"] or "").strip():
                changes["target"] = str(args["target"]).strip()
            if any(k in args and args[k] not in (None, "") for k in ("at", "daily", "every_minutes")):
                when, err = parse_when(args, time.time())
                if err:
                    return _err(err)
                changes["when"] = when
                changes["next_run"] = next_run(when, time.time())
            if not changes:
                return _err("没有要更新的字段")
            t = store.edit(sid, changes)
            if t is None:
                return _err(f"找不到定时任务：{sid}")
            return {"content": json.dumps(t, ensure_ascii=False)}
        return _err(f"未知 action：{action}")

    return [
        {
            "name": "schedule_create",
            "description": (
                "创建一个定时任务，到点把一个 prompt 送进指定会话触发一轮对话。"
                "at（一次性，YYYY-MM-DD HH:MM）/ daily（每天 HH:MM）/ every_minutes（每 N 分钟）三选一；"
                "target 默认当前会话。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "任务名（必填）"},
                    "prompt": {"type": "string", "description": "到点要发送的提示词（必填）"},
                    "at": {"type": "string", "description": "一次性：YYYY-MM-DD HH:MM"},
                    "daily": {"type": "string", "description": "每天：HH:MM"},
                    "every_minutes": {"type": "integer", "description": "每 N 分钟（>=1）"},
                    "target": {"type": "string", "description": "目标会话 id（默认当前会话）"},
                },
                "required": ["title", "prompt"],
            },
            "execute": _create,
        },
        {
            "name": "schedule_list",
            "description": "列出所有定时任务（含 id / 下次运行时间 / 状态）。",
            "parameters": {"type": "object", "properties": {}},
            "execute": _list,
        },
        {
            "name": "schedule_view",
            "description": "查看单个定时任务的详情。id 是任务 id。",
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "string", "description": "任务 id"}},
                "required": ["id"],
            },
            "execute": _view,
        },
        {
            "name": "schedule_edit",
            "description": (
                "修改定时任务。action：pause（暂停）/ resume（恢复）/ delete（删除）/ update（改 title/prompt/时间）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "任务 id（必填）"},
                    "action": {"type": "string", "description": "pause / resume / delete / update"},
                    "title": {"type": "string"},
                    "prompt": {"type": "string"},
                    "at": {"type": "string", "description": "一次性：YYYY-MM-DD HH:MM"},
                    "daily": {"type": "string", "description": "每天：HH:MM"},
                    "every_minutes": {"type": "integer", "description": "每 N 分钟（>=1）"},
                    "target": {"type": "string"},
                },
                "required": ["id"],
            },
            "execute": _edit,
        },
    ]
