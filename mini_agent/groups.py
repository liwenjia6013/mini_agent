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
from . import jobs as jobs_mod
from . import memory as memory_mod
from . import mcp as mcp_mod
from . import permission as permission_mod
from . import secrets as secrets_mod
from . import skills as skills_mod
from . import work_tools as work_tools_mod
from . import webtools as webtools_mod

BOT_ID_RE = re.compile(r"^b_[0-9a-f]{8}$")
GROUP_ID_RE = re.compile(r"^g_[0-9a-f]{8}$")
MAX_MEMBERS = 4
MAX_CHAIN_TURNS = 12  # max bot rounds per user message; guards A<->B @ loops and work chains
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
            "model": str(body.get("model") or "").strip(),
            "effort": str(body.get("effort") or "").strip(),
            "work_dir": str(body.get("work_dir") or "").strip(),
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
        if "model" in body:
            bot["model"] = str(body["model"] or "").strip()
        if "effort" in body:
            bot["effort"] = str(body["effort"] or "").strip()
        if "work_dir" in body:
            bot["work_dir"] = str(body["work_dir"] or "").strip()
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


def _group_preamble(bot: dict, member_names: dict, lead: str = "") -> str:
    name = bot.get("name") or bot["id"]
    role = (bot.get("role") or "").strip()
    members = "、".join(member_names.get(mid, mid) for mid in member_names)
    role_part = f"（{role}）" if role else ""
    lead_part = ""
    if lead and bot["id"] == lead:
        lead_part = ("你是本群主 Agent：用户不 @ 任何人时，消息会直接交给你。"
                     "你可以用 delegate_work 给成员派工单，或用 @成员名 让 TA 接着回答，并负责汇总。")
    return (
        f"你是 {name}{role_part}，在一个群聊里。成员有：{members}。"
        f"别人的话以 [名字] 开头，你自己的话不需要前缀。只说你作为 {name} 该说的话。"
        f"你可以在回复里用 @成员名 让 TA 接着回答。"
        + (f"\n{lead_part}" if lead_part else "")
    )


def build_member_messages(bot: dict, member_names: dict, events: list[dict],
                          skill_block_text: str = "", memory_block_text: str = "",
                          lead: str = "") -> list[dict]:
    """Rebuild one bot's view of the shared transcript (before the current user message).

    bot: {id, name, role, system_prompt, skills}. member_names: {bot_id: name}.
    events: group events up to (not including) the current user message.
    skill_block_text / memory_block_text: optional blocks injected into the system prompt.
    lead: optional lead-agent id — its member gets an extra routing hint.
    Own speeches -> assistant; other members' -> user with a `[name] ` prefix.
    """
    persona = (bot.get("system_prompt") or "").strip() or DEFAULT_SYSTEM_PROMPT
    system = f"{persona}\n\n{_group_preamble(bot, member_names, lead)}"
    if skill_block_text:
        system += "\n\n" + skill_block_text
    if memory_block_text:
        system += "\n\n" + memory_block_text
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
                 created: float | None = None, events: list[dict] | None = None,
                 lead: str = "") -> None:
        self.base_dir = base_dir
        self.id = gid
        self.name = name
        self.cwd = cwd
        self.members = list(members)
        self.lead = lead or ""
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
        # work tickets: restored from work_start / work_end events
        self.works: dict = {}
        for ev in self.events:
            if ev.get("type") == "group_state":
                self.goal = ev.get("goal")
                self.tasks = ev.get("tasks") or []
                self.todos = ev.get("todos") or []
            elif ev.get("type") == "work_start":
                self.works[ev["id"]] = {
                    "id": ev["id"], "from": ev["from"], "from_name": ev.get("from_name", ""),
                    "to": ev["to"], "to_name": ev.get("to_name", ""), "goal": ev.get("goal", ""),
                    "status": "open", "result": "",
                }
            elif ev.get("type") == "work_end":
                if ev["id"] in self.works:
                    self.works[ev["id"]]["status"] = ev.get("status", "done")
                    self.works[ev["id"]]["result"] = ev.get("result", "")
            elif ev.get("type") == "work_question":
                if ev["id"] in self.works:
                    self.works[ev["id"]]["status"] = "waiting"
                    self.works[ev["id"]]["question"] = ev.get("question", "")
            elif ev.get("type") == "work_answer":
                if ev["id"] in self.works:
                    self.works[ev["id"]]["status"] = "open"
                    self.works[ev["id"]]["answer"] = ev.get("answer", "")

    # ------------------------------------------------------- collaboration state
    def _state_snapshot(self) -> dict:
        return {"goal": self.goal, "tasks": self.tasks, "todos": self.todos}

    def _set_state(self, new_state: dict) -> None:
        self.goal = new_state["goal"]
        self.tasks = new_state["tasks"]
        self.todos = new_state["todos"]
        self.record({"type": "group_state", **new_state})

    # ------------------------------------------------------------ work tickets
    def _resolve_member(self, ref, member_names: dict):
        ref = str(ref or "").strip()
        if not ref:
            return None
        if ref in member_names:
            return ref, member_names[ref]
        for mid, name in member_names.items():
            if name == ref:
                return mid, name
        return None

    def _next_work_id(self) -> str:
        max_n = 0
        for wid in self.works:
            if wid.startswith("W") and wid[1:].isdigit():
                max_n = max(max_n, int(wid[1:]))
        return f"W{max_n + 1}"

    def _create_work(self, from_id: str, from_name: str, to_id: str, to_name: str, goal: str) -> dict:
        wid = self._next_work_id()
        work = {"id": wid, "from": from_id, "from_name": from_name, "to": to_id, "to_name": to_name,
                "goal": goal, "status": "open", "result": ""}
        self.works[wid] = work
        self.record({"type": "work_start", "id": wid, "from": from_id, "from_name": from_name,
                     "to": to_id, "to_name": to_name, "goal": goal})
        return work

    def _finish_work(self, work_id: str, status: str, result: str, by_id: str, by_name: str) -> None:
        w = self.works.get(work_id)
        if w is None:
            return
        w["status"] = status
        w["result"] = result
        self.record({"type": "work_end", "id": work_id, "status": status, "result": result,
                     "by": by_id, "by_name": by_name})

    def _ask_work(self, work_id: str, from_id: str, from_name: str, question: str) -> None:
        w = self.works.get(work_id)
        if w is None:
            return
        w["status"] = "waiting"
        w["question"] = question
        self.record({"type": "work_question", "id": work_id, "from": from_id, "from_name": from_name,
                     "to": w["from"], "to_name": w.get("from_name", ""), "question": question})

    def _answer_work(self, work_id: str, from_id: str, from_name: str, answer: str) -> None:
        w = self.works.get(work_id)
        if w is None:
            return
        w["status"] = "open"
        w["answer"] = answer
        self.record({"type": "work_answer", "id": work_id, "from": from_id, "from_name": from_name,
                     "answer": answer})

    def _note_bot(self, from_id: str, from_name: str, to_id: str, to_name: str, text: str) -> None:
        self.record({"type": "bot_note", "from": from_id, "from_name": from_name,
                     "to": to_id, "to_name": to_name, "text": text})

    def _build_work_tools(self, bot: dict, member_names: dict, outbox: list, work_id=None) -> list[dict]:
        def resolve(ref):
            return self._resolve_member(ref, member_names)

        def create_work(from_id, from_name, to_id, to_name, goal):
            return self._create_work(from_id, from_name, to_id, to_name, goal)

        def cancel_work(work_id, from_id):
            w = self.works.get(work_id)
            if w is None:
                return False, f"找不到工单：{work_id}"
            if w["from"] != from_id:
                return False, f"只有发起者能取消工单 {work_id}"
            if w["status"] not in ("open", "waiting"):
                return False, f"工单 {work_id} 已结束"
            self._finish_work(work_id, "cancelled", "", from_id, bot["name"])
            return True, f"已取消工单 {work_id}"

        def note(from_id, from_name, to_id, to_name, text):
            self._note_bot(from_id, from_name, to_id, to_name, text)

        def ask(wid, question):
            self._ask_work(wid, bot["id"], bot["name"], question)

        def answer(wid, ans):
            w = self.works.get(wid)
            if w is None:
                return False, f"找不到工单：{wid}"
            if w["status"] != "waiting":
                return False, f"工单 {wid} 不在等待回答状态"
            if w["from"] != bot["id"]:
                return False, f"只有发起者能回答工单 {wid}"
            self._answer_work(wid, bot["id"], bot["name"], ans)
            return True, f"已回答工单 {wid}"

        return work_tools_mod.build_work_tools(bot, resolve, create_work, cancel_work, note, outbox,
                                               work_id=work_id, ask_back=ask, answer_work=answer)

    # ------------------------------------------------------------------ state
    def info(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "cwd": self.cwd,
            "members": self.members,
            "lead": self.lead,
            "created": self.created,
            "running": self.is_running(),
            "messages": sum(1 for e in self.events if e.get("type") == "user"),
            "goal": self.goal,
            "tasks": self.tasks,
            "todos": self.todos,
            "works": [dict(w) for w in self.works.values()],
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
                      "members": self.members, "lead": self.lead, "created": self.created})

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
                # queue items are dicts: {bot_id, prompt, is_initial, work_id?}.
                # initial mentions run on the frozen history; relays / work items on a live snapshot.
                queue = [{"bot_id": m, "prompt": prompt, "is_initial": True} for m in mentions]
                queued = set(mentions)
                ran = 0
                while queue and not self._abort.is_set():
                    if ran >= MAX_CHAIN_TURNS:
                        self.record({"type": "group_notice",
                                     "text": f"已停止：成员互相 @ 达到连续 {MAX_CHAIN_TURNS} 回合上限"})
                        break
                    item = queue.pop(0)
                    bot_id = item["bot_id"]
                    queued.discard(bot_id)
                    bot = bots_by_id.get(bot_id)
                    if bot is None:
                        continue
                    # a cancelled work's execution / answer slot is skipped
                    work_id = item.get("work_id")
                    answer_for = item.get("answer_for")
                    if work_id and self.works.get(work_id, {}).get("status") == "cancelled":
                        continue
                    if answer_for and self.works.get(answer_for, {}).get("status") == "cancelled":
                        continue
                    ran += 1
                    events = history if item["is_initial"] else list(self.events)
                    outbox: list = []
                    reply = self._run_bot(bot, member_names, events, item["prompt"], run_context, outbox, work_id)

                    # delegate_work: enqueue each new work's target after this run
                    for w in outbox:
                        tid = w["to_id"]
                        if tid not in queued:
                            queued.add(tid)
                            queue.append({"bot_id": tid,
                                          "prompt": f"【工单 {w['id']}】来自 {w['from_name']}：{w['goal']}\n"
                                                    f"完成后把结果作为你的最终回复",
                                          "is_initial": False, "work_id": w["id"]})

                    # work execution round: asked → answer round; else finish + report
                    if work_id:
                        st = self.works.get(work_id, {}).get("status")
                        if st == "open":
                            w = self.works[work_id]
                            self._finish_work(work_id, "done", reply, bot_id, bot["name"])
                            if w["from"] in bots_by_id:
                                queue.append({"bot_id": w["from"],
                                              "prompt": f"【工单 {work_id} 的回报】{bot['name']}：{reply}",
                                              "is_initial": False})
                        elif st == "waiting":
                            w = self.works[work_id]
                            if w["from"] in bots_by_id:
                                queue.append({"bot_id": w["from"], "answer_for": work_id,
                                              "prompt": f"【工单 {work_id} · {bot['name']} 的问题】{w.get('question', '')}\n"
                                                        f"请用 answer_work 回答，或直接回复。",
                                              "is_initial": False})

                    # answer round: originator answered (tool sets status open) or fallback (reply is the answer)
                    if answer_for:
                        w = self.works.get(answer_for)
                        if w and w.get("status") == "waiting":
                            # fallback: the originator's reply is the answer
                            self._answer_work(answer_for, bot_id, bot["name"], reply)
                            w = self.works.get(answer_for)
                        if w and w.get("status") == "open" and w["to"] in bots_by_id:
                            queue.append({"bot_id": w["to"], "work_id": answer_for,
                                          "prompt": f"【工单 {answer_for} · {w['from_name']} 的回答】{w.get('answer', '')}\n"
                                                    f"请继续完成工单，完成后把结果作为你的最终回复",
                                          "is_initial": False})

                    # @ relay (unchanged)
                    for target in mention_targets(reply, member_names):
                        if target != bot_id and target not in queued:
                            queued.add(target)
                            queue.append({"bot_id": target,
                                          "prompt": f"（{bot['name']} 在回复里 @ 了你）请接着回答。",
                                          "is_initial": False})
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
                 prompt: str, run_context: dict, outbox: list | None = None, work_id: str | None = None) -> str:
        """Run one member and return its final reply text (all text_delta joined)."""
        bot_skills = [str(s) for s in (bot.get("skills") or [])]
        skills_dir = os.path.join(self.base_dir, "skills")
        skill_block_text = skills_mod.skill_block_for(bot_skills, skills_dir) if bot_skills else ""
        memory = memory_mod.Memory(self.base_dir)
        memory_block_text = memory.block([("own", bot["id"]), ("group", self.id), ("team", "")])
        # Filter out any global skill tool, then give this bot only its own (restricted) one.
        tools = [t for t in run_context["tools"] if t.get("name") != "skill"]
        if bot_skills:
            tools.append(skills_mod.create_skill_tool(skills_dir, allowed=bot_skills))
        # Group collaboration + work + memory tools are for group members only (never the main agent).
        tools += group_state_mod.build_group_state_tools(self._state_snapshot, self._set_state)
        tools += self._build_work_tools(bot, member_names, outbox if outbox is not None else [], work_id)
        tools += memory_mod.build_memory_tools(memory, bot["id"], self.id, {"own", "group", "team"})
        tools += jobs_mod.build_job_tools()
        tools += webtools_mod.build_web_tools()
        tools += mcp_mod.build_mcp_tools(self.base_dir)
        tools += secrets_mod.build_secret_tools(secrets_mod.SecretsStore(self.base_dir))

        # per-bot overrides: copy the shared model dict (never mutate it), then apply model /
        # reasoning_effort / work_dir when the bot sets them.
        model = dict(run_context["model"])
        if bot.get("model"):
            model["model"] = bot["model"]
        if bot.get("effort"):
            model["reasoning_effort"] = bot["effort"]

        agent = Agent(
            model=model,
            cwd=bot.get("work_dir") or self.cwd,
            approve=self._approve,
            permission_mode=run_context.get("permission_mode") or "",
            max_turns=int(run_context["max_turns"]),
            system_prompt=bot.get("system_prompt") or DEFAULT_SYSTEM_PROMPT,
            tools=tools,
            context_window=int(run_context["context_window"]),
            summarize=bool(run_context["summarize"]),
        )
        agent.messages = build_member_messages(bot, member_names, history, skill_block_text, memory_block_text, lead=self.lead)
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
        """Block the tool thread until the page answers, so a gated tool is never a leap of faith."""
        if not self.approve_shell:
            return True
        if name == "bash":
            desc = str(args.get("command", ""))
        else:
            desc = f"{name} → {permission_mod.resolve_path(self.cwd, str(args.get('path', '') or ''))}"
        request = Approval(uuid.uuid4().hex[:8], desc, tool=name)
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
            "lead": first.get("lead") or "",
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
            meta.update({k: rec[k] for k in ("name", "cwd", "members", "created", "lead") if k in rec})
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
        lead=str(meta.get("lead") or ""),
    )


def create_group(base_dir: str, name, member_ids, cwd: str, lead=None) -> GroupSession:
    name = str(name or "").strip()
    if not name:
        raise GroupError("群名不能为空", "empty_name")
    members = _normalize_members(member_ids, base_dir)
    lead = str(lead or "").strip()
    if lead and lead not in members:
        raise GroupError("主 Agent 必须是群成员", "bad_lead")
    session = GroupSession(base_dir, "g_" + uuid.uuid4().hex[:8], name, cwd, members, lead=lead)
    session.save_meta()
    return session


def update_group(base_dir: str, gid, name=None, member_ids=None, lead=None) -> GroupSession:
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
        # a lead that is no longer a member is cleared, not left dangling
        if session.lead and session.lead not in session.members:
            session.lead = ""
    if lead is not None:
        lead = str(lead or "").strip()
        if lead and lead not in session.members:
            raise GroupError("主 Agent 必须是群成员", "bad_lead")
        session.lead = lead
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
