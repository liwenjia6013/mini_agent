"""Group chat (Bot mode): bot profiles, group sessions, and @mention routing.

Domain layer for multi-agent group chat on top of the single-chat `core.Agent`.
Kept separate from `web.py` (which only routes): every storage path is passed in via
`base_dir` (== dirname of web.SETTINGS_PATH), so the module is testable in isolation.

A group holds a shared append-only transcript (`groups/<gid>.jsonl`); each bot rebuilds
its own view of that transcript (its own words as `assistant`, others' as `[name] ...`)
before speaking, so context window / compression stay per-bot.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid

from .approval import Approval
from .core import DEFAULT_SYSTEM_PROMPT, Agent
from . import group_state as group_state_mod
from . import skills as skills_mod

BOT_ID_RE = re.compile(r"^b_[0-9a-f]{8}$")
GROUP_ID_RE = re.compile(r"^g_[0-9a-f]{8}$")
MAX_MEMBERS = 4
MAX_CHAIN_TURNS = 8  # max bot rounds per user message; guards against A<->B @ loops
BOT_COLORS = ("blue", "violet", "green", "orange", "cyan", "magenta", "red", "yellow")
APPROVAL_TIMEOUT = 600


class GroupError(Exception):
    """A group/bot operation failed with a stable `code` for the page to key off."""

    def __init__(self, message: str, code: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status


# ------------------------------------------------------------------- bots
def _bots_path(base_dir: str) -> str:
    return os.path.join(base_dir, "bots.json")


def load_bots(base_dir: str) -> list[dict]:
    try:
        with open(_bots_path(base_dir), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    bots = data.get("bots") if isinstance(data, dict) else None
    return bots if isinstance(bots, list) else []


def _save_bots(base_dir: str, bots: list[dict]) -> None:
    os.makedirs(base_dir, exist_ok=True)
    tmp = _bots_path(base_dir) + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"bots": bots}, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, _bots_path(base_dir))


def _validate_name(name, bots: list[dict], exclude_id: str | None = None) -> str:
    name = str(name or "").strip()
    if not name:
        raise GroupError("名字不能为空", "bad_name")
    if len(name) > 24:
        raise GroupError("名字最多 24 个字符", "bad_name")
    if any(ch.isspace() for ch in name):
        raise GroupError("名字不能包含空白", "bad_name")
    for b in bots:
        if b["id"] != exclude_id and b["name"] == name:
            raise GroupError(f"名字「{name}」已存在", "duplicate_name")
    return name


def _pick_color(bots: list[dict]) -> str:
    used = {b.get("color") for b in bots}
    for c in BOT_COLORS:
        if c not in used:
            return c
    return BOT_COLORS[len(bots) % len(BOT_COLORS)]


def _normalize_skills(raw) -> list[str]:
    """Dedupe keep-order list of skill-name strings; non-list -> []."""
    if not isinstance(raw, list):
        return []
    seen: list[str] = []
    for s in raw:
        s = str(s).strip()
        if s and s not in seen:
            seen.append(s)
    return seen


def upsert_bot(base_dir: str, body: dict) -> tuple[dict, list[dict]]:
    """Create (no id) or update (id) a bot. Returns (bot, bots)."""
    bots = load_bots(base_dir)
    bot_id = body.get("id")
    if not bot_id:  # create
        name = _validate_name(body.get("name"), bots)
        bot = {
            "id": "b_" + uuid.uuid4().hex[:8],
            "name": name,
            "role": str(body.get("role") or "").strip(),
            "system_prompt": str(body.get("system_prompt") or ""),
            "color": body.get("color") if body.get("color") in BOT_COLORS else _pick_color(bots),
            "skills": _normalize_skills(body.get("skills")),
            "created": time.time(),
        }
        bots.append(bot)
    else:  # update
        bot_id = str(bot_id)
        if not BOT_ID_RE.match(bot_id):
            raise GroupError("非法的 bot id", "bad_id")
        bot = next((b for b in bots if b["id"] == bot_id), None)
        if bot is None:
            raise GroupError("bot 不存在", "not_found", 404)
        bot["name"] = _validate_name(body.get("name"), bots, exclude_id=bot_id)
        if "role" in body:
            bot["role"] = str(body["role"] or "").strip()
        if "system_prompt" in body:
            bot["system_prompt"] = str(body["system_prompt"] or "")
        if body.get("color") in BOT_COLORS:
            bot["color"] = body["color"]
        if "skills" in body:
            bot["skills"] = _normalize_skills(body["skills"])
    _save_bots(base_dir, bots)
    return bot, bots


def delete_bot(base_dir: str, bot_id) -> list[dict]:
    bot_id = str(bot_id or "")
    if not BOT_ID_RE.match(bot_id):
        raise GroupError("非法的 bot id", "bad_id")
    bots = load_bots(base_dir)
    remaining = [b for b in bots if b["id"] != bot_id]
    if len(remaining) == len(bots):
        raise GroupError("bot 不存在", "not_found", 404)
    _save_bots(base_dir, remaining)
    return remaining


# ------------------------------------------------------------------ groups
def _groups_dir(base_dir: str) -> str:
    return os.path.join(base_dir, "groups")


def _valid_gid(gid) -> bool:
    return bool(gid) and bool(GROUP_ID_RE.match(str(gid)))


def _group_path(base_dir: str, gid: str) -> str:
    if not _valid_gid(gid):
        raise GroupError("非法的 group id", "bad_id")
    return os.path.join(_groups_dir(base_dir), f"{gid}.jsonl")


def _normalize_members(member_ids, base_dir: str) -> list[str]:
    if not isinstance(member_ids, list):
        raise GroupError("members 必须是数组", "bad_members")
    seen: list[str] = []
    for mid in member_ids:
        mid = str(mid)
        if not BOT_ID_RE.match(mid):
            raise GroupError(f"非法的成员 id：{mid}", "bad_members")
        if mid not in seen:
            seen.append(mid)
    if not seen:
        raise GroupError("至少选择 1 个成员", "bad_members")
    if len(seen) > MAX_MEMBERS:
        raise GroupError(f"成员最多 {MAX_MEMBERS} 个", "too_many_members")
    existing = {b["id"] for b in load_bots(base_dir)}
    for mid in seen:
        if mid not in existing:
            raise GroupError(f"成员不存在：{mid}", "bad_members")
    return seen


def _group_preamble(bot: dict, member_names: dict) -> str:
    name = bot.get("name") or bot["id"]
    role = (bot.get("role") or "").strip()
    members = "、".join(member_names.get(mid, mid) for mid in member_names)
    role_part = f"（{role}）" if role else ""
    return (
        f"你是 {name}{role_part}，在一个群聊里。成员有：{members}。"
        f"别人的话以 [名字] 开头，你自己的话不需要前缀。只说你作为 {name} 该说的话。"
        f"你可以在回复里用 @成员名 让 TA 接着回答。"
    )


def build_member_messages(bot: dict, member_names: dict, events: list[dict], skill_block_text: str = "") -> list[dict]:
    """Rebuild one bot's view of the shared transcript (before the current user message).

    bot: {id, name, role, system_prompt, skills}. member_names: {bot_id: name}.
    events: group events up to (not including) the current user message.
    skill_block_text: optional "# Available skills" block injected into the system prompt.
    Own speeches -> assistant; other members' -> user with a `[name] ` prefix.
    """
    persona = (bot.get("system_prompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
    system = f"{persona}\n\n{_group_preamble(bot, member_names)}"
    if skill_block_text:
        system += "\n\n" + skill_block_text
    messages = [{"role": "system", "content": system}]

    speaker = None
    buf: list[str] = []
    for ev in events:
        t = ev.get("type")
        if t == "user":
            messages.append({"role": "user", "content": ev.get("text", "")})
        elif t == "speaker_start":
            speaker = ev.get("actor")
            buf = []
        elif t == "text_delta":
            if speaker is not None:
                buf.append(ev.get("text", ""))
        elif t == "speaker_end":
            if speaker is not None:
                text = "".join(buf).strip()
                if speaker == bot["id"]:
                    messages.append({"role": "assistant", "content": text})
                else:
                    nm = member_names.get(speaker, speaker)
                    messages.append({"role": "user", "content": f"[{nm}] {text}"})
            speaker = None
            buf = []
    if speaker is not None:  # trailing speaker without speaker_end (half-written log)
        text = "".join(buf).strip()
        if speaker == bot["id"]:
            messages.append({"role": "assistant", "content": text})
        else:
            nm = member_names.get(speaker, speaker)
            messages.append({"role": "user", "content": f"[{nm}] {text}"})
    return messages


def _mention_boundary(ch: str) -> bool:
    """A name match must end here: whitespace, punctuation, or any non-word char."""
    return not (ch.isalnum() or ch == "_")


def mention_targets(text: str, member_names: dict) -> list[str]:
    """Parse `@名字` mentions in a bot reply -> member ids, order-preserving and deduped.

    member_names: {bot_id: name}. Names are matched longest-first so `@小明` is not
    swallowed by `@小`; a match must end at a boundary (whitespace / punctuation / EOL).
    Non-member names are ignored.
    """
    if not text:
        return []
    hits: list[tuple[int, str]] = []
    for bot_id, raw_name in sorted(member_names.items(), key=lambda kv: -len(str(kv[1]))):
        name = str(raw_name or "").strip()
        if not name:
            continue
        for m in re.finditer(r"@" + re.escape(name), text):
            after = m.end()
            if after < len(text) and not _mention_boundary(text[after]):
                continue
            hits.append((m.start(), bot_id))
    hits.sort(key=lambda h: h[0])
    seen: list[str] = []
    for _, bot_id in hits:
        if bot_id not in seen:
            seen.append(bot_id)
    return seen


class GroupSession:
    """One group: shared event log + per-bot Agents, run one mention at a time.

    The jsonl is append-only; the first line is a `_group` record, everything after is an
    event (no seq field — seq is the index into `events`, matching the single-chat SSE).
    """

    def __init__(self, base_dir: str, gid: str, name: str, cwd: str, members: list[str],
                 created: float | None = None, events: list[dict] | None = None) -> None:
        self.base_dir = base_dir
        self.id = gid
        self.name = name
        self.cwd = cwd
        self.members = list(members)
        self.created = created or time.time()
        self.events = events or []
        self.approval: Approval | None = None
        self.approve_shell = True
        self._run_slot = threading.Lock()  # non-blocking acquire = "am I busy?"
        self._running = threading.Event()
        self._abort = threading.Event()
        self._current_agent: Agent | None = None
        self.deleted = False
        # collaboration state: restored from the last `group_state` event on load
        self.goal = None
        self.tasks: list = []
        self.todos: list = []
        for ev in self.events:
            if ev.get("type") == "group_state":
                self.goal = ev.get("goal")
                self.tasks = ev.get("tasks") or []
                self.todos = ev.get("todos") or []

    # ------------------------------------------------------- collaboration state
    def _state_snapshot(self) -> dict:
        return {"goal": self.goal, "tasks": self.tasks, "todos": self.todos}

    def _set_state(self, new_state: dict) -> None:
        self.goal = new_state["goal"]
        self.tasks = new_state["tasks"]
        self.todos = new_state["todos"]
        self.record({"type": "group_state", **new_state})

    # ------------------------------------------------------------------ state
    def info(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "cwd": self.cwd,
            "members": self.members,
            "created": self.created,
            "running": self.is_running(),
            "messages": sum(1 for e in self.events if e.get("type") == "user"),
            "goal": self.goal,
            "tasks": self.tasks,
            "todos": self.todos,
        }

    def is_running(self) -> bool:
        return self._running.is_set()

    def _append(self, record: dict) -> None:
        if self.deleted:
            return
        path = _group_path(self.base_dir, self.id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    def record(self, event: dict) -> None:
        self.events.append(event)
        self._append(event)

    def save_meta(self) -> None:
        self._append({"type": "_group", "name": self.name, "cwd": self.cwd,
                      "members": self.members, "created": self.created})

    # -------------------------------------------------------------- lifecycle
    def start(self, prompt: str, mentions: list[str], run_context: dict, bots: list[dict]) -> bool:
        """Kick a group turn off in the background. Returns False when one is already running."""
        if not self._run_slot.acquire(blocking=False):
            return False
        # Dedupe keep-order (the route already dedupes; this guards direct callers too).
        mentions = list(dict.fromkeys(mentions))
        self._running.set()
        self._abort.clear()
        # recorded here, not in the worker: the page subscribes after the POST returns and
        # must find the prompt already in the log
        self.record({"type": "user", "actor": "user", "text": prompt, "mentions": mentions})
        history = self.events[: len(self.events) - 1]  # before this user message
        bots_by_id = {b["id"]: b for b in bots}
        member_names = {mid: (bots_by_id.get(mid) or {}).get("name", mid) for mid in self.members}

        def work() -> None:
            try:
                # (bot_id, run_prompt, is_initial): initial mentions run on the frozen history
                # and the user's own words; relayed bots run on a live snapshot so they see the
                # current round's user message and every speaker before them.
                queue = [(m, prompt, True) for m in mentions]
                queued = set(mentions)
                ran = 0
                while queue and not self._abort.is_set():
                    if ran >= MAX_CHAIN_TURNS:
                        self.record({"type": "group_notice",
                                     "text": f"已停止：成员互相 @ 达到连续 {MAX_CHAIN_TURNS} 回合上限"})
                        break
                    bot_id, bot_prompt, is_initial = queue.pop(0)
                    queued.discard(bot_id)
                    bot = bots_by_id.get(bot_id)
                    if bot is None:
                        continue
                    ran += 1
                    events = history if is_initial else list(self.events)
                    reply = self._run_bot(bot, member_names, events, bot_prompt, run_context)
                    for target in mention_targets(reply, member_names):
                        if target != bot_id and target not in queued:
                            queued.add(target)
                            queue.append((target, f"（{bot['name']} 在回复里 @ 了你）请接着回答。", False))
            finally:
                self._current_agent = None
                self._running.clear()
                self._run_slot.release()

        try:
            threading.Thread(target=work, daemon=True).start()
        except RuntimeError:
            self._running.clear()
            self._run_slot.release()
            raise
        return True

    def _run_bot(self, bot: dict, member_names: dict, history: list[dict],
                 prompt: str, run_context: dict) -> str:
        """Run one member and return its final reply text (all text_delta joined)."""
        bot_skills = [str(s) for s in (bot.get("skills") or [])]
        skills_dir = os.path.join(self.base_dir, "skills")
        skill_block_text = skills_mod.skill_block_for(bot_skills, skills_dir) if bot_skills else ""
        # Filter out any global skill tool, then give this bot only its own (restricted) one.
        tools = [t for t in run_context["tools"] if t.get("name") != "skill"]
        if bot_skills:
            tools.append(skills_mod.create_skill_tool(skills_dir, allowed=bot_skills))
        # Group collaboration tools are for group members only (never the main agent).
        tools += group_state_mod.build_group_state_tools(self._state_snapshot, self._set_state)

        agent = Agent(
            model=run_context["model"],
            cwd=self.cwd,
            approve=self._approve,
            max_turns=int(run_context["max_turns"]),
            system_prompt=bot.get("system_prompt") or DEFAULT_SYSTEM_PROMPT,
            tools=tools,
            context_window=int(run_context["context_window"]),
            summarize=bool(run_context["summarize"]),
        )
        agent.messages = build_member_messages(bot, member_names, history, skill_block_text)
        self._current_agent = agent
        text_parts: list[str] = []
        reply = ""
        try:
            self.record({"type": "speaker_start", "actor": bot["id"], "name": bot["name"]})
            for event in agent.run(prompt):
                self.record({**event, "actor": bot["id"]})
                if event["type"] == "text_delta":
                    text_parts.append(event.get("text", ""))
        except Exception as err:  # noqa: BLE001 - surfaced in the stream; move on to the next bot
            self.record({"type": "error", "actor": bot["id"], "message": str(err)})
        finally:
            reply = "".join(text_parts)
            others = [t for t in mention_targets(reply, member_names) if t != bot["id"]]
            self.record({"type": "speaker_end", "actor": bot["id"], "mentions": others})
        return reply

    def abort(self) -> None:
        self._abort.set()
        agent = self._current_agent
        if agent is not None:
            agent.abort()
        self.deny_pending()

    def deny_pending(self) -> None:
        if self.approval and not self.approval.done.is_set():
            self.approval.allow = False
            self.approval.done.set()

    def _approve(self, name: str, args: dict) -> bool:
        """Block the tool thread until the page answers, so bash is never a leap of faith."""
        if not self.approve_shell:
            return True
        request = Approval(uuid.uuid4().hex[:8], str(args.get("command", "")))
        self.approval = request
        try:
            request.done.wait(timeout=APPROVAL_TIMEOUT)
        finally:
            self.approval = None
        return request.allow


# ------------------------------------------------------------ scan / load / CRUD
def scan_groups(base_dir: str) -> dict[str, dict]:
    """Index every group jsonl by reading only its first `_group` line."""
    out: dict[str, dict] = {}
    try:
        names = os.listdir(_groups_dir(base_dir))
    except OSError:
        return out
    for name in sorted(names):
        if not name.endswith(".jsonl"):
            continue
        gid = name[: -len(".jsonl")]
        if not GROUP_ID_RE.match(gid):
            continue
        path = os.path.join(_groups_dir(base_dir), name)
        try:
            with open(path, encoding="utf-8") as fh:
                first = json.loads(fh.readline())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(first, dict) or first.get("type") != "_group":
            continue
        members = first.get("members")
        out[gid] = {
            "id": gid,
            "name": first.get("name") or "",
            "cwd": first.get("cwd") or "",
            "members": members if isinstance(members, list) else [],
            "created": float(first.get("created") or 0.0),
            "running": False,
            "messages": 0,
        }
    return out


def load_group(base_dir: str, gid) -> GroupSession | None:
    if not _valid_gid(gid):
        return None
    try:
        with open(_group_path(base_dir, str(gid)), encoding="utf-8") as fh:
            lines = fh.readlines()
    except (OSError, ValueError):
        return None
    meta: dict = {}
    events: list[dict] = []
    for line in lines:
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # a half-written last line: skip it, keep the rest
        if rec.get("type") == "_group":
            meta.update({k: rec[k] for k in ("name", "cwd", "members", "created") if k in rec})
        else:
            events.append(rec)
    members = meta.get("members")
    return GroupSession(
        base_dir, str(gid),
        name=str(meta.get("name") or ""),
        cwd=str(meta.get("cwd") or ""),
        members=list(members) if isinstance(members, list) else [],
        created=float(meta.get("created") or time.time()),
        events=events,
    )


def create_group(base_dir: str, name, member_ids, cwd: str) -> GroupSession:
    name = str(name or "").strip()
    if not name:
        raise GroupError("群名不能为空", "empty_name")
    members = _normalize_members(member_ids, base_dir)
    session = GroupSession(base_dir, "g_" + uuid.uuid4().hex[:8], name, cwd, members)
    session.save_meta()
    return session


def update_group(base_dir: str, gid, name=None, member_ids=None) -> GroupSession:
    session = load_group(base_dir, gid)
    if session is None:
        raise GroupError("群不存在", "not_found", 404)
    if name is not None:
        name = str(name or "").strip()
        if not name:
            raise GroupError("群名不能为空", "empty_name")
        session.name = name
    if member_ids is not None:
        session.members = _normalize_members(member_ids, base_dir)
    session.save_meta()
    return session


def delete_group(base_dir: str, gid) -> bool:
    if not _valid_gid(gid):
        return False
    try:
        os.remove(_group_path(base_dir, str(gid)))
        return True
    except OSError:
        return False
