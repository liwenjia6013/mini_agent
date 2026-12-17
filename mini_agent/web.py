"""Web UI for mini_agent — stdlib `http.server` + SSE, no dependencies.

    python -m mini_agent.web --port 8765 --cwd ~/Projects/some-repo
    # open http://127.0.0.1:8765

The browser never talks to the model. It POSTs a prompt, the server runs the same
`Agent.run` the CLI uses, and every agent event comes back as an SSE frame, so the
page shows streaming text, thinking, and tool calls as they happen.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

if __package__ in (None, ""):  # ran as a file (`python3 mini_agent/web.py`), not as a module
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "mini_agent"

from .core import (
    DEFAULT_SYSTEM_PROMPT,
    Agent,
    WINDOW_DEFAULT,
    WINDOW_MAX,
    WINDOW_MIN,
    estimate_messages_tokens,
)
from .llm import list_models, stream_chat
from .tools import TOOL_NAMES, build_tools
from .config import model_config as _model_config, model_from as _model_from
from .approval import Approval as _Approval
from . import groups as groups_mod
from . import manage_tools as manage_tools_mod
from . import memory as memory_mod
from . import schedule as schedule_mod
from . import jobs as jobs_mod
from . import webtools as webtools_mod
from . import mcp as mcp_mod
from . import secrets as secrets_mod
from . import ask as ask_mod
from . import permission as permission_mod
from . import skills as skills_mod

__all__ = ["Session"]

# A frozen (PyInstaller single-file) build bundles the static assets into the
# binary; PyInstaller extracts them to sys._MEIPASS at runtime, so the web/ dir
# must come from there instead of the on-disk source tree.
WEB_DIR = os.path.join(sys._MEIPASS, "web") if getattr(sys, "frozen", False) else os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "web"
)
STATIC = {"/": "index.html", "/index.html": "index.html", "/app.css": "app.css", "/app.js": "app.js"}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
}
APPROVAL_TIMEOUT = 600
MAX_BODY_BYTES = 16 * 1024 * 1024  # cap on POST body (upload uses base64, not this path)
SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
SESSIONS_DIR = os.path.join(os.path.dirname(SETTINGS_PATH), "sessions")
DEFAULT_MAX_TURNS = 40
HEARTBEAT_SECONDS = 15

_sessions: dict[str, "Session"] = {}
_sessions_lock = threading.Lock()
_workspace = os.getcwd()

_groups: dict[str, "groups_mod.GroupSession"] = {}
_groups_lock = threading.Lock()
_groups_meta: dict[str, dict] = {}  # scanned group index (like _disk_meta)


# ------------------------------------------------------------------- settings
def _defaults() -> dict:
    """Env vars seed the settings file; after that the file is the source of truth."""
    env = _model_config()
    return {
        "base_url": env["base_url"],
        "api_key": env["api_key"],
        "model": env["model"],
        "temperature": env.get("temperature"),
        "max_tokens": env.get("max_tokens"),
        "max_turns": DEFAULT_MAX_TURNS,
        "system_prompt": DEFAULT_SYSTEM_PROMPT,
        "ask_shell": True,
        "permission_mode": "ask",
        "context_window": WINDOW_DEFAULT,
        "summarize": False,
        "tools": list(TOOL_NAMES),
    }


def _settings() -> dict:
    config = _defaults()
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return config
    if isinstance(saved, dict):
        config.update({k: v for k, v in saved.items() if k in config})
    return config


def _save_settings(changes: dict) -> dict:
    config = _settings()
    config.update(changes)
    os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds the API key
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(config, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, SETTINGS_PATH)
    return config


def _settings_payload() -> dict:
    """What the page may see: the key itself never leaves the server."""
    config = _settings()
    key = config.get("api_key") or ""
    return {
        "base_url": config["base_url"],
        "model": config["model"],
        "temperature": config["temperature"],
        "max_tokens": config["max_tokens"],
        "max_turns": config["max_turns"],
        "system_prompt": config["system_prompt"],
        "ask_shell": bool(config["ask_shell"]),
        "permission_mode": config["permission_mode"],
        "context_window": int(config["context_window"]),
        "summarize": bool(config["summarize"]),
        "tools": [name for name in TOOL_NAMES if name in (config["tools"] or [])],
        "toolNames": list(TOOL_NAMES),
        "hasKey": bool(key),
        "keyHint": f"••••{key[-4:]}" if key else "",
        "defaultPrompt": DEFAULT_SYSTEM_PROMPT,
        "settingsPath": SETTINGS_PATH,
    }


def _clean_changes(body: dict) -> dict:
    """Validate what came off the wire; a bad number is a 400, not a stack trace mid-chat."""
    changes: dict = {}
    if "base_url" in body:
        changes["base_url"] = str(body["base_url"] or "").strip() or _defaults()["base_url"]
    if "api_key" in body:
        changes["api_key"] = str(body["api_key"] or "").strip()
    if body.get("clearKey"):
        changes["api_key"] = ""
    if "model" in body:
        changes["model"] = str(body["model"] or "").strip() or _defaults()["model"]
    if "temperature" in body:
        raw = body["temperature"]
        if raw in ("", None):
            changes["temperature"] = None
        else:
            value = float(raw)
            if not 0 <= value <= 2:
                raise ValueError("temperature must be between 0 and 2")
            changes["temperature"] = value
    if "max_tokens" in body:
        raw = body["max_tokens"]
        if raw in ("", None):
            changes["max_tokens"] = None
        else:
            value = int(raw)
            if value < 1:
                raise ValueError("max_tokens must be at least 1")
            changes["max_tokens"] = value
    if "max_turns" in body:
        value = int(body["max_turns"])
        if not 1 <= value <= 200:
            raise ValueError("max_turns must be between 1 and 200")
        changes["max_turns"] = value
    if "system_prompt" in body:
        changes["system_prompt"] = str(body["system_prompt"] or "").strip() or DEFAULT_SYSTEM_PROMPT
    if "ask_shell" in body:
        changes["ask_shell"] = bool(body["ask_shell"])
    if "permission_mode" in body:
        mode = str(body["permission_mode"] or "").strip()
        if mode not in permission_mod.MODES:
            raise ValueError(f"permission_mode must be one of {permission_mod.MODES}")
        changes["permission_mode"] = mode
    if "context_window" in body:
        raw = body["context_window"]
        if raw in ("", None):
            changes["context_window"] = WINDOW_DEFAULT
        else:
            value = int(raw)
            if not WINDOW_MIN <= value <= WINDOW_MAX:
                raise ValueError(f"context_window must be between {WINDOW_MIN} and {WINDOW_MAX}")
            changes["context_window"] = value
    if "summarize" in body:
        changes["summarize"] = bool(body["summarize"])
    if "tools" in body:
        raw = body["tools"]
        if not isinstance(raw, list):
            raise ValueError("tools must be a list of tool names")
        unknown = [name for name in raw if name not in TOOL_NAMES]
        if unknown:
            raise ValueError(f"unknown tool: {unknown[0]}")
        changes["tools"] = [name for name in TOOL_NAMES if name in raw]
    return changes


def _apply_settings() -> None:
    """Push saved settings into every live session, so a change does not need a new chat."""
    config = _settings()
    base_prompt = config["system_prompt"]
    base_tools = build_tools(config["tools"])
    with _sessions_lock:
        sessions = list(_sessions.values())
    for session in sessions:
        session.agent.model = _model_from(config)
        session.agent.max_turns = int(config["max_turns"])
        session.agent.context_window = int(config["context_window"])
        session.agent.summarize = bool(config["summarize"])
        session.agent.permission_mode = config["permission_mode"]
        _rebuild_agent_surface(session, base_prompt, base_tools)


def _test_settings() -> dict:
    """One real round trip — the only honest way to answer 'does this key work?'."""
    config = _settings()
    if not config.get("api_key"):
        return {"ok": False, "error": "No API key saved yet."}
    model = _model_from(config)
    model["max_tokens"] = 32
    model["timeout"] = 30
    try:
        for event in stream_chat(model, [{"role": "user", "content": "Reply with the single word: pong"}], None, threading.Event()):
            if event["type"] == "text":
                return {"ok": True, "model": config["model"], "reply": event["text"][:200]}
    except Exception as err:  # noqa: BLE001 - the point is to show the reason
        return {"ok": False, "error": str(err)[:600]}
    return {"ok": True, "model": config["model"], "reply": ""}


def _available_models() -> dict:
    """Ask the configured endpoint which models it serves.

    Never raises and never returns 500: the settings page always needs an answer it can
    render. A gateway that has no /models (404, HTML, or a bare-array dialect) ends up as
    ok:false with a readable reason, and the page falls back to typing the model by hand.
    """
    config = _settings()
    current = config.get("model") or ""
    base = config.get("base_url") or ""
    if not config.get("api_key"):
        return {
            "ok": False, "code": "no_key", "current": current, "base_url": base,
            "error": "save an API key first — the model list comes from the endpoint",
        }
    try:
        models = list_models({"base_url": base, "api_key": config.get("api_key"), "timeout": 10})
    except RuntimeError as err:
        message = str(err)
        parse_failure = "not answer with JSON" in message or "response shape" in message
        return {
            "ok": False,
            "code": "bad_response" if parse_failure else "request_failed",
            "current": current,
            "base_url": base,
            "error": message[:600],
        }
    except Exception as err:  # noqa: BLE001 - a listing failure must stay a message, not a 500
        return {"ok": False, "code": "request_failed", "current": current, "base_url": base,
                "error": str(err)[:600]}
    return {"ok": True, "models": models, "current": current, "base_url": base}


# ------------------------------------------------------------------- skills
def _skills_dir() -> str:
    """Skill storage follows SETTINGS_PATH, so tests (and the user) stay isolated."""
    return os.path.join(os.path.dirname(SETTINGS_PATH), "skills")


def _skills_state_path() -> str:
    return os.path.join(os.path.dirname(SETTINGS_PATH), "skills-state.json")


def _memory() -> memory_mod.Memory:
    return memory_mod.Memory(_groups_base())


def _effective_prompt(base: str) -> str:
    prompt = skills_mod.effective_system_prompt(base, _skills_dir(), _skills_state_path())
    block = _memory().block([("own", "main"), ("team", "")])
    if block:
        prompt = prompt.rstrip() + "\n\n" + block
    return prompt


def _effective_tools(base: list[dict]) -> list[dict]:
    return skills_mod.effective_tools(base, _skills_dir(), _skills_state_path())


def _register_group(group) -> None:
    """Put a freshly created group into the live registry so /api/groups shows it now."""
    with _groups_lock:
        _groups[group.id] = group


def _manage_tools() -> list[dict]:
    return manage_tools_mod.build_manage_tools(_groups_base(), _register_group)


def _memory_tools() -> list[dict]:
    return memory_mod.build_memory_tools(_memory(), "main", None, {"own", "team"})


def _schedules() -> schedule_mod.ScheduleStore:
    return schedule_mod.ScheduleStore(_groups_base())


def _schedule_tools(session_id: str | None) -> list[dict]:
    return schedule_mod.build_schedule_tools(_schedules(), session_id or "")


def _secrets() -> secrets_mod.SecretsStore:
    return secrets_mod.current_store()


def _secret_tools() -> list[dict]:
    return secrets_mod.build_secret_tools(_secrets())


def _session_tools(base_tools: list[dict], session=None) -> list[dict]:
    """The main (single-chat) agent's tool surface: base + skill + manage + memory + schedule + jobs + web + mcp + secrets + ask_user."""
    sid = session.id if session is not None else None
    ask_tools = [ask_mod.build_ask_tool(session)] if session is not None else []
    return (_effective_tools(base_tools) + _manage_tools() + _memory_tools()
            + _schedule_tools(sid) + jobs_mod.build_job_tools() + webtools_mod.build_web_tools()
            + mcp_mod.build_mcp_tools(_groups_base()) + _secret_tools() + ask_tools)


def _rebuild_agent_surface(session, base_prompt: str, base_tools: list[dict]) -> None:
    """Recompose the system prompt and tool list. A running turn picks the new value up
    on its next model call — the run itself is never interrupted."""
    session.agent.system_prompt = base_prompt
    session.agent.use_tools(_session_tools(base_tools, session))
    if session.agent.messages:
        session.agent.messages[0]["content"] = _effective_prompt(base_prompt)


# ------------------------------------------------------------------- scheduler
_scheduler_started = False
_scheduler_lock = threading.Lock()


def _fire_scheduled(task: dict) -> bool:
    """Deliver a due task's prompt into its target session. Returns True when it fired."""
    session = _get_session(task.get("target"))
    if session is None:
        # target session is gone: disable the task so it doesn't keep missing
        _schedules().toggle(task["id"], False)
        return False
    return session.start(task.get("prompt", ""))


def _start_scheduler(interval: float = 10.0) -> None:
    """Idempotent: one background daemon thread ticks the schedule store every `interval`s."""
    global _scheduler_started
    with _scheduler_lock:
        if _scheduler_started:
            return
        _scheduler_started = True

    def loop() -> None:
        store = _schedules()
        while True:
            try:
                store.tick(time.time(), _fire_scheduled)
            except Exception:  # noqa: BLE001 - a tick failure must not kill the scheduler
                pass
            time.sleep(interval)

    threading.Thread(target=loop, daemon=True).start()


def _apply_skills() -> None:
    """Push a skill add/remove/enable/disable into every live session."""
    config = _settings()
    base_prompt = config["system_prompt"]
    base_tools = build_tools(config["tools"])
    with _sessions_lock:
        sessions = list(_sessions.values())
    for session in sessions:
        _rebuild_agent_surface(session, base_prompt, base_tools)


# --------------------------------------------------------------- transcripts
def _valid_sid(sid: str) -> bool:
    """A session id becomes a filename, so it must be a plain name and nothing else.

    Unchecked, `?session=../../x` loads and `/api/session/delete` removes transcripts outside
    the sessions directory — on Windows `\\` and `:` (drive/stream) matter too.
    """
    return bool(sid) and sid not in (".", "..") and not any(c in sid for c in ("/", "\\", "\x00", ":"))


def _session_path(sid: str) -> str:
    if not _valid_sid(sid):
        raise ValueError(f"bad session id: {sid!r}")
    return os.path.join(SESSIONS_DIR, f"{sid}.jsonl")


def _write_line(sid: str, record: dict) -> None:
    """Append one JSON line, 0600: a transcript holds whatever the agent read."""
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    fd = os.open(_session_path(sid), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class Session:
    """One conversation: an Agent, its event log, and the jsonl that outlives the process.

    The jsonl is append-only and mixes three record shapes:
      _session   title / cwd / created — the last one wins
      _messages  the model context — the last one wins, written when a run ends
      anything else: an agent event, replayed to the page in order
    """

    def __init__(self, model: dict | None = None, cwd: str = ".", approve_shell: bool | None = None) -> None:
        config = _settings()
        self.id = uuid.uuid4().hex[:12]
        self.title = ""
        self.cwd = cwd
        self.created = time.time()
        self.events: list[dict] = []
        self.approval: _Approval | None = None
        self.ask: ask_mod.Ask | None = None
        self.approve_shell = bool(config["ask_shell"]) if approve_shell is None else approve_shell
        self._run_slot = threading.Lock()  # non-blocking acquire = "am I busy?"
        self._running = threading.Event()
        self.deleted = False
        self.agent = Agent(
            model=model or _model_from(config),
            cwd=cwd,
            approve=self._approve,
            permission_mode=config["permission_mode"],
            max_turns=int(config["max_turns"]),
            system_prompt=_effective_prompt(config["system_prompt"]),
            tools=_session_tools(build_tools(config["tools"]), self),
            context_window=int(config["context_window"]),
            summarize=bool(config["summarize"]),
        )

    # ------------------------------------------------------------------ state
    def info(self) -> dict:
        return {
            "id": self.id,
            "title": self.title or "New chat",
            "created": self.created,
            "cwd": self.cwd,
            "messages": sum(1 for m in self.agent.history() if m["role"] == "user"),
            "running": self.is_running(),
            "context": {
                "current_tokens": estimate_messages_tokens(self.agent.messages),
                "window_tokens": int(self.agent.context_window),
            },
        }

    def is_running(self) -> bool:
        return self._running.is_set()

    def _append(self, record: dict) -> None:
        """Every disk write goes through here, so a deleted session cannot be recreated."""
        if not self.deleted:
            _write_line(self.id, record)

    def set_title(self, text: str) -> None:
        self.title = text
        self._append({"type": "_session", "title": text, "cwd": self.cwd, "created": self.created})

    def record(self, event: dict) -> None:
        """Append to the replay log and to disk in one move, so both stay in step."""
        self.events.append(event)
        self._append(event)

    def snapshot(self) -> None:
        """Persist the model context; without it a resumed chat loses every tool result."""
        self._append({"type": "_messages", "messages": self.agent.history()})

    # -------------------------------------------------------------- lifecycle
    def start(self, prompt: str) -> bool:
        """Kick a turn off in the background. Returns False when one is already running.

        The run is deliberately not tied to an HTTP connection: closing the tab mid-turn
        must not kill it, and the page can re-attach to /api/events later.
        """
        if not self._run_slot.acquire(blocking=False):
            return False
        self._running.set()
        # Refresh the system prompt so `always` memory added last turn is visible this turn.
        try:
            if self.agent.messages:
                self.agent.messages[0]["content"] = _effective_prompt(_settings()["system_prompt"])
        except Exception:  # noqa: BLE001 - a settings/skills/memory read must never block a turn
            pass
        # recorded here, not in the worker: the page subscribes after the POST returns and
        # must find the prompt already in the log
        self.record({"type": "user", "text": prompt})

        def work() -> None:
            try:
                for event in self.agent.run(prompt):
                    self.record(event)
            except Exception as err:  # noqa: BLE001 - surfaced in the stream
                self.record({"type": "error", "message": str(err)})
            finally:
                self.snapshot()
                self._running.clear()
                self._run_slot.release()

        try:
            threading.Thread(target=work, daemon=True).start()
        except RuntimeError:
            self._running.clear()
            self._run_slot.release()
            raise
        return True

    def load_events(self, records: list[dict], messages: list[dict] | None) -> None:
        self.events = records
        if messages:
            # Keep the system prompt from current settings and replay only the conversation.
            # The snapshot carries whatever prompt was active when it was written; restoring it
            # verbatim would make an edit in Settings silently miss every resumed chat, and the
            # tool list next to it does follow settings — that asymmetry is the bug.
            system = self.agent.messages[:1] or []
            self.agent.messages = system + [m for m in messages if m.get("role") != "system"]

    @classmethod
    def load(cls, sid: str) -> "Session | None":
        try:
            with open(_session_path(sid), encoding="utf-8") as fh:
                lines = fh.readlines()
        except (OSError, ValueError):
            return None
        meta: dict = {}
        messages: list[dict] | None = None
        records: list[dict] = []
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue  # a half-written last line: skip it, keep the rest
            kind = rec.get("type")
            if kind == "_session":
                meta.update({k: rec[k] for k in ("title", "cwd", "created") if k in rec})
            elif kind == "_messages":
                messages = rec.get("messages") or None
            else:
                records.append(rec)
        session = cls(cwd=str(meta.get("cwd") or _workspace))
        session.id = sid
        session.title = str(meta.get("title") or "")
        session.created = float(meta.get("created") or session.created)
        session.load_events(records, messages)
        return session

    def deny_pending(self) -> None:
        if self.approval and not self.approval.done.is_set():
            self.approval.allow = False
            self.approval.done.set()
        if self.ask and not self.ask.done.is_set():
            self.ask.cancelled = True
            self.ask.done.set()

    def _approve(self, name: str, args: dict) -> bool:
        """Block the tool thread until the page answers, so a gated tool is never a leap of faith."""
        if not self.approve_shell:
            return True
        if name == "bash":
            desc = str(args.get("command", ""))
        else:
            desc = f"{name} → {permission_mod.resolve_path(self.cwd, str(args.get('path', '') or ''))}"
        request = _Approval(uuid.uuid4().hex[:8], desc, tool=name)
        self.approval = request
        try:
            request.done.wait(timeout=APPROVAL_TIMEOUT)
        finally:
            self.approval = None
        return request.allow


# Metadata for transcripts that are on disk but not loaded into memory yet. Filled once at
# startup: only this process creates session files, so a later rescans would find nothing new.
_disk_meta: dict[str, dict] = {}

TAIL_WINDOW = 256 * 1024  # bytes read from the end of a transcript when indexing it
EVENT_TAIL = 800  # events returned on open: a long chat renders its recent history only


def _scan_one(path: str, sid: str) -> dict:
    """Index one transcript by reading only its ends.

    A run of 1200 turns is ~4MB and 31k lines, but the sidebar needs four fields: title,
    cwd and created sit in the first `_session` record, and the message count is the user
    roles in the last `_messages` record — the same thing `Session.info()` would report.
    Reading the middle costs seconds across a few hundred chats and buys nothing.
    """
    meta = {"id": sid, "title": "", "cwd": _workspace, "created": 0.0, "messages": 0, "running": False}
    with open(path, "rb") as fh:
        try:
            head = json.loads(fh.readline())
            if head.get("type") == "_session":
                meta["title"] = head.get("title") or ""
                meta["cwd"] = head.get("cwd") or meta["cwd"]
                meta["created"] = float(head.get("created") or 0.0)
        except (json.JSONDecodeError, ValueError):
            return meta  # empty or truncated-on-first-line: a placeholder still lists fine

        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - TAIL_WINDOW))
        tail = fh.read()

    # Walk the tail backwards for the two records that matter. Matching their type by bytes
    # first keeps json.loads off the thousands of unrelated event lines in the window — our
    # own writer always emits `{"type": "..."` with a space, so the prefix is a safe filter.
    found_messages = False
    found_title = False
    for raw in reversed(tail.split(b"\n")):
        if not raw.strip():
            continue
        if not found_messages and b'"type": "_messages"' in raw:
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue  # the window cut this line in half
            meta["messages"] = sum(1 for m in rec.get("messages") or [] if m.get("role") == "user")
            found_messages = True
        elif not found_title and b'"type": "_session"' in raw:
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if rec.get("title"):
                meta["title"] = rec["title"]  # first one found walking back = newest
                found_title = True
        if found_messages and found_title:
            break
    return meta


def _scan_sessions() -> None:
    _disk_meta.clear()
    try:
        names = os.listdir(SESSIONS_DIR)
    except OSError:
        return
    for name in sorted(names):
        if not name.endswith(".jsonl"):
            continue
        sid = name[: -len(".jsonl")]
        try:
            meta = _scan_one(os.path.join(SESSIONS_DIR, name), sid)
        except OSError:
            continue
        meta["title"] = meta["title"] or "New chat"
        _disk_meta[sid] = meta


def _get_session(sid: str | None) -> Session | None:
    """Live sessions first, then the transcript on disk (loaded on first touch)."""
    sid = sid or ""
    if not _valid_sid(sid):
        return None
    with _sessions_lock:
        if sid in _sessions:
            return _sessions[sid]
    if not os.path.exists(_session_path(sid)):
        return None
    with _sessions_lock:
        if sid in _sessions:
            return _sessions[sid]
        session = Session.load(sid)
        if session:
            _sessions[sid] = session
        return session


def _new_session(cwd: str, model: dict | None = None) -> Session:
    session = Session(model, cwd)
    with _sessions_lock:
        _sessions[session.id] = session
    return session


def _delete_session(sid: str) -> bool:
    if not _valid_sid(sid):
        return False
    with _sessions_lock:
        session = _sessions.pop(sid, None)
    if session:
        # a running thread would keep writing events for a chat nobody can see, and its next
        # append would recreate the file we are about to remove
        session.deleted = True
        session.agent.abort()
        session.deny_pending()
        # let the worker's in-flight append finish before the file goes, or it lands afterwards
        if session.is_running() and session._run_slot.acquire(timeout=5):
            session._run_slot.release()
    _disk_meta.pop(sid, None)
    try:
        os.remove(_session_path(sid))
    except OSError:
        return False
    return True


# ------------------------------------------------------------------- groups
def _groups_base() -> str:
    return os.path.dirname(SETTINGS_PATH)


def _scan_groups() -> None:
    _groups_meta.clear()
    _groups_meta.update(groups_mod.scan_groups(_groups_base()))


def _get_group(gid) -> "groups_mod.GroupSession | None":
    gid = str(gid or "")
    if not groups_mod._valid_gid(gid):
        return None
    with _groups_lock:
        if gid in _groups:
            return _groups[gid]
    session = groups_mod.load_group(_groups_base(), gid)
    if session:
        with _groups_lock:
            if gid in _groups:
                return _groups[gid]
            _groups[gid] = session
    return session


def _new_group(name, member_ids, cwd: str, lead=None) -> "groups_mod.GroupSession":
    session = groups_mod.create_group(_groups_base(), name, member_ids, cwd, lead=lead)
    with _groups_lock:
        _groups[session.id] = session
    return session


def _delete_group(gid) -> bool:
    gid = str(gid or "")
    if not groups_mod._valid_gid(gid):
        return False
    with _groups_lock:
        session = _groups.pop(gid, None)
    if session:
        session.deleted = True
        session.abort()
        if session.is_running() and session._run_slot.acquire(timeout=5):
            session._run_slot.release()
    _groups_meta.pop(gid, None)
    return groups_mod.delete_group(_groups_base(), gid)


def _group_run_context() -> dict:
    config = _settings()
    return {
        "model": _model_from(config),
        "tools": _effective_tools(build_tools(config["tools"])),
        "context_window": int(config["context_window"]),
        "summarize": bool(config["summarize"]),
        "max_turns": int(config["max_turns"]),
        "permission_mode": config["permission_mode"],
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "mini-agent-web/0.1"

    # ---------------------------------------------------------------- plumbing
    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_skill_error(self, err) -> None:
        status = {
            "too_large": 413, "not_zip": 400, "missing_skill_md": 422, "missing_name": 422,
            "bad_frontmatter": 422, "zip_slip": 422, "duplicate": 409, "not_found": 404,
            "invalid_path": 400,
        }.get(err.code, 400)
        return self._json({"error": err.message, "code": err.code}, status)

    def _group_error(self, err) -> None:
        return self._json({"error": err.message, "code": err.code}, err.status)

    def _file(self, name: str) -> None:
        path = os.path.join(WEB_DIR, name)
        try:
            with open(path, "rb") as fh:
                body = fh.read()
        except OSError:
            return self._json({"error": f"missing asset {name}"}, 500)
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES[os.path.splitext(name)[1]])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._json({"error": "invalid Content-Length"}, 400)
            return None
        if not length:
            return {}
        if length > MAX_BODY_BYTES:
            self._json({"error": "request body too large"}, 413)
            return None
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def log_message(self, fmt, *args):  # keep the terminal readable
        if "/api/" in (args[0] if args else ""):
            return
        super().log_message(fmt, *args)

    # -------------------------------------------------------------------- GET
    def do_GET(self):  # noqa: N802
        url = urlparse(self.path)
        if url.path in STATIC:
            return self._file(STATIC[url.path])
        handler = {
            "/api/state": self._get_state,
            "/api/settings": self._get_settings,
            "/api/models": self._get_models,
            "/api/session": self._get_session_route,
            "/api/events": self._get_events,
            "/api/approval": self._get_approval,
            "/api/ask": self._get_ask,
            "/api/skills": self._get_skills,
            "/api/skills/read": self._get_skills_read,
            "/api/bots": self._get_bots,
            "/api/schedules": self._get_schedules,
            "/api/secrets": self._get_secrets,
            "/api/groups": self._get_groups,
            "/api/groups/get": self._get_group_get,
            "/api/groups/events": self._get_group_events,
            "/api/groups/approval": self._get_group_approval,
        }.get(url.path)
        if handler is None:
            return self._json({"error": "not found"}, 404)
        return handler(parse_qs(url.query))

    def _get_state(self, query) -> None:
        return self._json(_state_payload())

    def _get_settings(self, query) -> None:
        return self._json(_settings_payload())

    def _get_models(self, query) -> None:
        # Read-only, and the answer is already fail-soft ({ok:false, error}) — the page
        # shows a note instead of an exception, so a gateway without /models is not a bug.
        return self._json(_available_models())

    def _get_session_route(self, query) -> None:
        session = _get_session((query.get("id") or [""])[0])
        if not session:
            return self._json({"error": "no such session"}, 404)
        # A long chat has tens of thousands of events; rendering all of them costs over a
        # second in the browser for history nobody scrolls to. Send the tail, tell the page
        # where it starts, and let it ask for everything (`tail=all`) on demand.
        total = len(session.events)
        want = (query.get("tail") or [""])[0]
        if want == "all":
            offset = 0
        else:
            try:
                limit = max(1, int(want))
            except ValueError:
                limit = EVENT_TAIL
            offset = max(0, total - limit)
        return self._json({
            "session": session.info(),
            "events": session.events[offset:],
            "offset": offset,
            "total": total,
        })

    def _get_events(self, query) -> None:
        session = _get_session((query.get("session") or [""])[0])
        if not session:
            return self._json({"error": "no such session"}, 404)
        return self._events(session, (query.get("since") or ["0"])[0])

    def _get_approval(self, query) -> None:
        session = _get_session((query.get("session") or [""])[0])
        request = session.approval if session else None
        pending = {"rid": request.rid, "command": request.command, "tool": request.tool} if request else None
        return self._json({"approval": pending})

    def _get_ask(self, query) -> None:
        session = _get_session((query.get("session") or [""])[0])
        ask = session.ask if session else None
        if ask is None or ask.done.is_set():
            return self._json({"ask": None})
        return self._json({"ask": {"rid": ask.rid, "question": ask.question, "options": ask.options}})

    def _post_ask_answer(self, body) -> None:
        session = _get_session(body.get("session"))
        if not session:
            return self._json({"error": "no such session"}, 404)
        ask = session.ask
        if ask is None or ask.done.is_set():
            return self._json({"error": "no pending question", "code": "stale"}, 409)
        if ask.rid != body.get("rid"):
            return self._json({"error": "stale question", "code": "stale"}, 409)
        answer = str(body.get("answer") or "").strip()
        if not answer:
            return self._json({"error": "answer 不能为空"}, 400)
        ask.answer = answer
        ask.done.set()
        session.ask = None
        return self._json({"ok": True})

    def _get_skills(self, query) -> None:
        return self._json({"skills": skills_mod.list_skills(_skills_dir(), _skills_state_path())})

    def _get_skills_read(self, query) -> None:
        name = (query.get("name") or [""])[0]
        path = (query.get("path") or [""])[0]
        try:
            result = skills_mod.read_skill(name, path or None, _skills_dir())
        except skills_mod.SkillError as err:
            return self._json_skill_error(err)
        return self._json({"ok": True, "name": result["name"], "path": result["path"], "content": result["content"]})

    def _get_bots(self, query) -> None:
        return self._json({"bots": groups_mod.load_bots(_groups_base())})

    def _get_schedules(self, query) -> None:
        return self._json({"schedules": _schedules().list()})

    def _post_schedules_toggle(self, body) -> None:
        sid = str(body.get("id") or "").strip()
        enabled = bool(body.get("enabled"))
        t = _schedules().toggle(sid, enabled)
        if t is None:
            return self._json({"error": f"找不到定时任务：{sid}", "code": "not_found"}, 404)
        return self._json({"ok": True, "schedule": t})

    def _post_schedules_delete(self, body) -> None:
        sid = str(body.get("id") or "").strip()
        if not _schedules().delete(sid):
            return self._json({"error": f"找不到定时任务：{sid}", "code": "not_found"}, 404)
        return self._json({"ok": True})

    def _get_secrets(self, query) -> None:
        return self._json({"secrets": _secrets().list_meta()})

    def _post_secrets(self, body) -> None:
        name = str(body.get("name") or "").strip()
        value = str(body.get("value") or "")
        description = str(body.get("description") or "").strip()
        if not secrets_mod.validate_name(name):
            return self._json({"error": f"非法密钥名：{name}（需大写字母开头、仅 A-Z0-9_、≤64）", "code": "bad_name"}, 400)
        entry, err = _secrets().set(name, value, description or None)
        if err:
            return self._json({"error": err, "code": "bad_value"}, 400)
        return self._json({"ok": True, "secrets": _secrets().list_meta()})

    def _post_secrets_delete(self, body) -> None:
        name = str(body.get("name") or "").strip()
        if not _secrets().delete(name):
            return self._json({"error": f"找不到密钥：{name}", "code": "not_found"}, 404)
        return self._json({"ok": True})

    def _get_groups(self, query) -> None:
        with _groups_lock:
            live_infos = [g.info() for g in _groups.values()]
        live_ids = {i["id"] for i in live_infos}
        infos = live_infos + [meta for gid, meta in _groups_meta.items() if gid not in live_ids]
        infos = [i for i in infos if _same_dir(i.get("cwd", ""), _workspace)]
        infos.sort(key=lambda i: i.get("created", 0), reverse=True)
        return self._json({"groups": infos})

    def _get_group_get(self, query) -> None:
        group = _get_group((query.get("id") or [""])[0])
        if not group:
            return self._json({"error": "no such group"}, 404)
        return self._json({"group": group.info(), "events": group.events, "total": len(group.events)})

    def _get_group_events(self, query) -> None:
        group = _get_group((query.get("group") or [""])[0])
        if not group:
            return self._json({"error": "no such group"}, 404)
        return self._stream(group.events, group.is_running, (query.get("since") or ["0"])[0])

    def _get_group_approval(self, query) -> None:
        group = _get_group((query.get("group") or [""])[0])
        request = group.approval if group else None
        pending = {"rid": request.rid, "command": request.command, "tool": request.tool} if request else None
        return self._json({"approval": pending})

    # ------------------------------------------------------------------- POST
    def do_POST(self):  # noqa: N802
        # ponytail: a custom header is the whole CSRF story — no other site can send
        # it cross-origin without a preflight we never answer.
        if self.headers.get("X-Mini-Agent") != "1":
            return self._json({"error": "missing X-Mini-Agent header"}, 403)

        url = urlparse(self.path)
        body = self._body()
        if body is None:
            return

        handler = {
            "/api/sessions": self._post_sessions,
            "/api/workspace/pick": self._post_workspace_pick,
            "/api/workspace": self._post_workspace,
            "/api/chat": self._chat,
            "/api/settings": self._post_settings,
            "/api/settings/test": self._post_settings_test,
            "/api/skills/upload": self._post_skills_upload,
            "/api/skills/enable": self._post_skills_enable,
            "/api/skills/delete": self._post_skills_delete,
            "/api/bots": self._post_bots,
            "/api/bots/delete": self._post_bots_delete,
            "/api/schedules/toggle": self._post_schedules_toggle,
            "/api/schedules/delete": self._post_schedules_delete,
            "/api/secrets": self._post_secrets,
            "/api/secrets/delete": self._post_secrets_delete,
            "/api/groups": self._post_groups,
            "/api/groups/update": self._post_groups_update,
            "/api/groups/delete": self._post_groups_delete,
            "/api/groups/chat": self._group_chat,
            "/api/groups/approve": self._post_groups_approve,
            "/api/groups/abort": self._post_groups_abort,
        }.get(url.path)
        if handler is not None:
            return handler(body)

        session = _get_session(body.get("session"))
        if not session:
            return self._json({"error": "no such session"}, 404)

        if url.path == "/api/session/delete":
            sid = str(body.get("session") or "")
            if not sid:
                return self._json({"error": "which session?"}, 400)
            return self._json({"ok": _delete_session(sid)})

        if url.path == "/api/abort":
            session.agent.abort()
            session.deny_pending()
            return self._json({"ok": True})

        if url.path == "/api/approve":
            request = session.approval
            if request and request.rid == body.get("rid") and not request.done.is_set():
                request.allow = bool(body.get("allow"))
                request.done.set()
                return self._json({"ok": True})
            return self._json({"ok": False, "error": "stale approval"}, 409)

        if url.path == "/api/ask/answer":
            return self._post_ask_answer(body)

        return self._json({"error": "not found"}, 404)

    def _post_sessions(self, body) -> None:
        cwd = os.path.abspath(body.get("cwd") or _workspace)
        session = _new_session(cwd)
        return self._json({"session": session.info()}, 201)

    def _post_workspace_pick(self, body) -> None:
        if not _pick_lock.acquire(blocking=False):
            return self._json({"error": "a folder chooser is already open"}, 409)
        try:
            path = _pick_folder()
        except RuntimeError as err:
            return self._json({"error": str(err)}, 501)
        finally:
            _pick_lock.release()
        # Cancel is a normal answer, not an error: the page just leaves the box alone
        return self._json({"path": path} if path else {"cancelled": True})

    def _post_workspace(self, body) -> None:
        try:
            _load_workspace(body.get("path") or "")
        except (ValueError, OSError) as err:
            return self._json({"error": str(err)}, 400)
        _open_initial_session()  # land in that workspace's newest chat, or a blank one
        return self._json(_state_payload())

    def _post_settings(self, body) -> None:
        try:
            changes = _clean_changes(body)
        except (TypeError, ValueError) as err:
            return self._json({"error": str(err) or "invalid settings"}, 400)
        _save_settings(changes)
        _apply_settings()
        return self._json({"ok": True, "settings": _settings_payload()})

    def _post_settings_test(self, body) -> None:
        return self._json(_test_settings())

    def _post_skills_upload(self, body) -> None:
        try:
            data_b64 = body.get("zip")
            if not isinstance(data_b64, str) or not data_b64:
                raise skills_mod.SkillError("缺少 zip 内容", "not_zip")
            try:
                raw = base64.b64decode(data_b64, validate=False)
            except (binascii.Error, ValueError):
                raise skills_mod.SkillError("zip base64 解码失败", "not_zip")
            skill = skills_mod.install_zip(raw, bool(body.get("overwrite")), _skills_dir(), _skills_state_path())
        except skills_mod.SkillError as err:
            return self._json_skill_error(err)
        _apply_skills()
        return self._json({"ok": True, "skill": skill}, 201)

    def _post_skills_enable(self, body) -> None:
        try:
            skills = skills_mod.set_enabled(
                str(body.get("name") or ""), bool(body.get("enabled")), _skills_dir(), _skills_state_path()
            )
        except skills_mod.SkillError as err:
            return self._json_skill_error(err)
        _apply_skills()
        return self._json({"ok": True, "skills": skills})

    def _post_skills_delete(self, body) -> None:
        try:
            skills_mod.delete_skill(str(body.get("name") or ""), _skills_dir(), _skills_state_path())
        except skills_mod.SkillError as err:
            return self._json_skill_error(err)
        _apply_skills()
        return self._json({"ok": True})

    def _post_bots(self, body) -> None:
        if "skills" in body:
            raw = body["skills"]
            if not isinstance(raw, list):
                return self._json({"error": "skills 必须是数组", "code": "bad_skills"}, 400)
            installed = {s["name"] for s in skills_mod.list_skills(_skills_dir(), _skills_state_path())}
            cleaned: list[str] = []
            for s in raw:
                if not isinstance(s, str):
                    return self._json({"error": "skills 元素必须是字符串", "code": "bad_skills"}, 400)
                s = s.strip()
                if s not in installed:
                    return self._json({"error": f"未知 skill：{s}", "code": "bad_skills"}, 400)
                if s not in cleaned:
                    cleaned.append(s)
            body = {**body, "skills": cleaned}
        if "effort" in body:
            effort = str(body["effort"] or "").strip()
            if effort not in ("", "low", "medium", "high"):
                return self._json({"error": f"非法 effort：{effort}（low/medium/high）", "code": "bad_effort"}, 400)
            body = {**body, "effort": effort}
        if "work_dir" in body:
            wd = str(body["work_dir"] or "").strip()
            if wd:
                wd = os.path.abspath(os.path.expanduser(wd))
                if not os.path.isdir(wd):
                    return self._json({"error": f"work_dir 不是目录：{wd}", "code": "bad_work_dir"}, 400)
            body = {**body, "work_dir": wd}
        try:
            bot, bots = groups_mod.upsert_bot(_groups_base(), body)
        except groups_mod.GroupError as err:
            return self._group_error(err)
        return self._json({"ok": True, "bot": bot, "bots": bots})

    def _post_bots_delete(self, body) -> None:
        try:
            bots = groups_mod.delete_bot(_groups_base(), body.get("id"))
        except groups_mod.GroupError as err:
            return self._group_error(err)
        return self._json({"ok": True, "bots": bots})

    def _post_groups(self, body) -> None:
        try:
            group = _new_group(body.get("name"), body.get("members"), _workspace, lead=body.get("lead"))
        except groups_mod.GroupError as err:
            return self._group_error(err)
        return self._json({"ok": True, "group": group.info()}, 201)

    def _post_groups_update(self, body) -> None:
        try:
            # lead is passed only when the key is present, so "" clears and absent = no change
            lead = body.get("lead") if "lead" in body else None
            group = groups_mod.update_group(_groups_base(), body.get("id"),
                                            body.get("name"), body.get("members"), lead=lead)
        except groups_mod.GroupError as err:
            return self._group_error(err)
        with _groups_lock:
            _groups[group.id] = group
        return self._json({"ok": True, "group": group.info()})

    def _post_groups_delete(self, body) -> None:
        if not _delete_group(body.get("id")):
            return self._json({"error": "no such group"}, 404)
        return self._json({"ok": True})

    def _post_groups_approve(self, body) -> None:
        group = _get_group(body.get("group"))
        if not group:
            return self._json({"error": "no such group"}, 404)
        request = group.approval
        if request and request.rid == body.get("rid") and not request.done.is_set():
            request.allow = bool(body.get("allow"))
            request.done.set()
            return self._json({"ok": True})
        return self._json({"ok": False, "error": "stale approval"}, 409)

    def _post_groups_abort(self, body) -> None:
        group = _get_group(body.get("group"))
        if not group:
            return self._json({"error": "no such group"}, 404)
        group.abort()
        return self._json({"ok": True})

    # ------------------------------------------------------------------- chat
    def _chat(self, body: dict) -> None:
        """Start a turn and return. The answer arrives on /api/events, not on this response."""
        session = _get_session(body.get("session"))
        if not session:
            return self._json({"error": "no such session"}, 404)
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return self._json({"error": "empty prompt"}, 400)
        if session.is_running():
            return self._json({"error": "agent is already running"}, 409)

        session.approve_shell = bool(body.get("approveShell", True))
        if not session.title:
            session.set_title(prompt.splitlines()[0][:60])
        if not session.start(prompt):
            return self._json({"error": "agent is already running"}, 409)
        return self._json({"ok": True, "session": session.info()}, 202)

    # ----------------------------------------------------------------- events
    def _stream(self, events: list, is_running, since: str) -> None:
        """Generic SSE tail over an event list + a running predicate. `since` is the next
        index the caller wants. Read-only, so no CSRF header; EventSource opens it directly."""
        try:
            cursor = max(0, int(since))
        except ValueError:
            return self._json({"error": "since must be a number"}, 400)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        beat = time.monotonic()
        try:
            while True:
                while cursor < len(events):
                    self._sse({**events[cursor], "seq": cursor})
                    cursor += 1
                if not is_running() and cursor >= len(events):
                    self._sse({"type": "stream_end", "seq": cursor})
                    return
                if time.monotonic() - beat >= HEARTBEAT_SECONDS:
                    # a silent stream looks identical to a dead one; this tells them apart
                    self._sse({"type": "heartbeat"})
                    beat = time.monotonic()
                # ponytail: 50ms poll per open tab; a Condition signalled by record() is the
                # upgrade if this ever shows up in a profile
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError):
            return  # the tab went away; the run keeps going and can be re-tailed

    def _events(self, session: Session, since: str) -> None:
        return self._stream(session.events, session.is_running, since)

    def _group_chat(self, body: dict) -> None:
        group = _get_group(body.get("group"))
        if not group:
            return self._json({"error": "no such group"}, 404)
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return self._json({"error": "empty prompt", "code": "empty_prompt"}, 400)
        raw_mentions = body.get("mentions")
        mentions: list[str] = []
        if isinstance(raw_mentions, list):
            for m in raw_mentions:
                m = str(m)
                if not groups_mod.BOT_ID_RE.match(m):
                    return self._json({"error": "非法的成员 id", "code": "bad_mention"}, 400)
                if m not in mentions:
                    mentions.append(m)
        if not mentions:
            # no @: route to the lead agent if one is set and still a member
            if group.lead and group.lead in set(group.members):
                mentions = [group.lead]
            else:
                return self._json({"error": "请用 @ 选择要回答的成员", "code": "no_mentions"}, 400)
        member_set = set(group.members)
        if any(m not in member_set for m in mentions):
            return self._json({"error": "被 @ 的成员不在群里", "code": "bad_mention"}, 400)
        if group.is_running():
            return self._json({"error": "group is already running"}, 409)

        group.approve_shell = bool(body.get("approveShell", True))
        bots = groups_mod.load_bots(_groups_base())
        if not group.start(prompt, mentions, _group_run_context(), bots):
            return self._json({"error": "group is already running"}, 409)
        return self._json({"ok": True, "group": group.info()}, 202)

    def _sse(self, event: dict) -> None:
        self.wfile.write(f"data: {json.dumps(event, ensure_ascii=False)}\n\n".encode())
        self.wfile.flush()


def _open_initial_session() -> Session:
    """Resume the newest chat for this workspace; a blank one only when there is none."""
    newest = max(
        (meta for meta in _disk_meta.values() if _same_dir(meta["cwd"], _workspace)),
        key=lambda meta: meta["created"],
        default=None,
    )
    resumed = _get_session(newest["id"]) if newest else None
    return resumed or _new_session(_workspace)


_pick_lock = threading.Lock()
PICKER_TIMEOUT = 600  # seconds before a hung OS dialog is treated as cancel


def _windows_picker_script() -> str:
    """The Windows folder-picker body, kept in web/pick_folder.ps1 so it can be run standalone
    (pwsh -File / powershell -File). Read at call time, not import time, so a frozen build reads
    the bundled copy from WEB_DIR."""
    try:
        with open(os.path.join(WEB_DIR, "pick_folder.ps1"), encoding="utf-8") as fh:
            return fh.read()
    except OSError as err:
        raise RuntimeError(f"unable to read the folder picker script: {err}") from None


def _windows_shell() -> str:
    """pwsh (PowerShell 7) if installed, else powershell.

    shutil.which is wrapped: when tests mock sys.platform/os.name to "win32"/"nt" on a POSIX
    host, shutil's lazily-imported _winapi is still None and which() raises. On a real Windows
    box that path is fine, so we only guard the lookup, not the real behaviour.
    """
    for name in ("pwsh", "powershell"):
        try:
            found = shutil.which(name)
        except Exception:  # noqa: BLE001 - os/sys mocks can leave shutil._winapi unset
            found = None
        if found:
            return found
    return "powershell"


def _pick_folder() -> str:
    """Open the OS folder chooser. Returns "" when the user cancels.

    A browser cannot do this: `webkitdirectory` hands the page file handles with relative paths,
    never an absolute one, so the chooser has to run where the filesystem is — the server.

    Only reachable from the loopback page and behind the X-Mini-Agent header, so a cross-origin
    form cannot pop dialogs on the user's desktop.
    """
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["osascript", "-e", 'POSIX path of (choose folder with prompt "Choose a workspace")'],
                capture_output=True, text=True, timeout=PICKER_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return ""  # the dialog hung open; treat as cancel so the pick lock is released
        if proc.returncode != 0:
            # -128 is the user pressing Cancel; it is not a failure worth reporting
            if "-128" in proc.stderr or "User canceled" in proc.stderr:
                return ""
            raise RuntimeError(proc.stderr.strip()[:300] or "folder chooser failed")
        return proc.stdout.strip()

    if os.name == "nt":
        # Prefer pwsh (PowerShell 7) — its cold start is much faster than Windows PowerShell
        # 5.1. Fall back to `powershell` when pwsh is not installed. Both run -Sta (the dialog
        # is COM) and -WindowStyle Hidden (no console flash).
        # The picker body lives in web/pick_folder.ps1: a modern IFileOpenDialog (FOS_PICKFOLDERS)
        # instead of the old FolderBrowserDialog that walked the whole shell tree; it keeps the
        # invisible TopMost owner (z-order) and base64(UTF-8) output (BOM / code-page safe).
        shell = _windows_shell()
        script = _windows_picker_script()
        try:
            proc = subprocess.run([shell, "-NoProfile", "-Sta", "-WindowStyle", "Hidden", "-Command", script],
                                  capture_output=True, text=True, errors="replace", timeout=PICKER_TIMEOUT)
        except subprocess.TimeoutExpired:
            return ""  # the dialog hung open; treat as cancel so the pick lock is released
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[:300] or "folder chooser failed")
        encoded = proc.stdout.strip()
        if not encoded:  # Cancel prints nothing
            return ""
        try:
            return base64.b64decode(encoded, validate=True).decode("utf-8").strip()
        except (binascii.Error, UnicodeDecodeError, ValueError) as err:
            # ValueError, not binascii.Error: with validate=True, a non-ASCII character in
            # stdout raises plain ValueError (its .encode("ascii") fails) — an uncaught one
            # escaped /api/workspace/pick as a 500 with no JSON body for the page to show.
            raise RuntimeError(f"unreadable path from the folder chooser: {err}") from None

    # ponytail: GTK/Qt desktops only — no chooser on a bare server, which is where nobody is
    # clicking anyway; the text box stays as the fallback
    for argv in (["zenity", "--file-selection", "--directory", "--title=Choose a workspace"],
                 ["kdialog", "--getexistingdirectory", os.path.expanduser("~")]):
        if shutil.which(argv[0]):
            try:
                proc = subprocess.run(argv, capture_output=True, text=True, timeout=PICKER_TIMEOUT)
            except subprocess.TimeoutExpired:
                return ""  # the dialog hung open; treat as cancel so the pick lock is released
            if proc.returncode != 0:  # zenity exits 1 on Cancel
                return ""
            return proc.stdout.strip()
    raise RuntimeError("no folder chooser on this platform — type the path instead")


def _load_workspace(path: str) -> str:
    """Switch the workspace. Returns the resolved path, raises ValueError on a bad one.

    Tools already accept absolute paths, so allowing an arbitrary directory here widens
    nothing — it just decides which one a new chat starts in.
    """
    # A byte-order mark never belongs in a path, but it does arrive in them: PowerShell's
    # [Text.Encoding]::UTF8 prefixes one when it writes a file, and a path pasted out of such
    # a file keeps it. U+FEFF is not whitespace, so strip() below will not remove it, and
    # isdir("\ufeffC:\\...") is False — the folder exists and still reads as "Not a directory".
    raw = str(path or "").lstrip("\ufeff").strip()
    if not raw:
        # os.path.abspath("") is the server's own cwd, so an empty box would silently land
        # somewhere plausible instead of saying it was empty
        raise ValueError("Empty workspace path")
    target = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(target):
        raise ValueError(f"Not a directory: {target}")
    global _workspace
    _workspace = target
    return target


def _same_dir(a: str, b: str) -> bool:
    """Compare directory paths the way the filesystem does.

    Windows is case-insensitive and accepts both separators, so `C:\\Proj` and `c:/proj` are one
    directory; comparing the strings made the sidebar look empty after typing it the other way.
    """
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _known_workspaces() -> list[str]:
    """Directories that already have transcripts, newest first, the current one leading.

    Without this, switching away leaves the previous path nowhere in the UI and you have to
    retype it from memory.
    """
    with _sessions_lock:
        sessions_info = [s.info() for s in _sessions.values()]
    seen: dict[str, float] = {}
    for entry in sessions_info + list(_disk_meta.values()):
        cwd = entry.get("cwd")
        if cwd:
            seen[cwd] = max(seen.get(cwd, 0.0), float(entry.get("created") or 0.0))
    seen.setdefault(_workspace, 0.0)
    rest = sorted((cwd for cwd in seen if not _same_dir(cwd, _workspace)), key=lambda cwd: seen[cwd], reverse=True)
    return [_workspace, *rest]


def _state_payload() -> dict:
    with _sessions_lock:
        info = [s.info() for s in _sessions.values()]
    live = {entry["id"] for entry in info}
    info += [meta for sid, meta in _disk_meta.items() if sid not in live]
    # the sidebar is the workspace's chats, not every chat ever recorded
    info = [entry for entry in info if _same_dir(entry["cwd"], _workspace)]
    info.sort(key=lambda entry: entry["created"], reverse=True)
    config = _settings()
    return {
        "sessions": info,
        "cwd": _workspace,
        "workspaces": _known_workspaces(),
        "model": config["model"],
        "askShell": bool(config["ask_shell"]),
        "permissionMode": config["permission_mode"],
        "tools": [name for name in TOOL_NAMES if name in (config["tools"] or [])],
        "hasKey": bool(config.get("api_key")),
    }


if __name__ == "__main__":
    # Compat shim: `python3 -m mini_agent.web` / `python3 mini_agent/web.py` still work.
    from .web_server import main

    raise SystemExit(main())
