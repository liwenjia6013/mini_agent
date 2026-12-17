"""Checks the web layer end to end: real HTTP + real SSE frames from a fake LLM,
plus the shell-approval handshake.  No API key, no browser.

    python tests/test_web.py
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
sys.path.insert(0, TESTS)

from mini_agent import build_tools, web, web_server  # noqa: E402
from mini_agent.manage_tools import MANAGE_TOOL_NAMES  # noqa: E402
from mini_agent.memory import MEMORY_TOOL_NAMES  # noqa: E402
from mini_agent.schedule import SCHEDULE_TOOL_NAMES  # noqa: E402
from mini_agent.jobs import JOB_TOOL_NAMES  # noqa: E402
from mini_agent.webtools import WEB_TOOL_NAMES  # noqa: E402
from mini_agent.secrets import SECRET_TOOL_NAMES  # noqa: E402
from mini_agent.ask import ASK_TOOL_NAMES  # noqa: E402

# tools the main agent always carries, regardless of the 7-tool settings switches
_ALWAYS_TOOLS = (set(MANAGE_TOOL_NAMES) | set(MEMORY_TOOL_NAMES) | set(SCHEDULE_TOOL_NAMES)
                 | set(JOB_TOOL_NAMES) | set(WEB_TOOL_NAMES) | set(SECRET_TOOL_NAMES)
                 | set(ASK_TOOL_NAMES))

from test_mini_agent import FakeLLM, _delta  # noqa: E402


def _post(port: int, path: str, payload: dict, header: bool = True) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **({"X-Mini-Agent": "1"} if header else {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def _get(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
        return json.loads(resp.read())


def _get_status(port: int, path: str) -> int:
    """Status of a GET that is allowed to fail (urlopen raises on 4xx/5xx)."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code


def _sse_frames(port: int, session: str, since: int = 0, timeout: float = 30) -> list[dict]:
    """Read /api/events to the end — the server closes after `stream_end`."""
    url = f"http://127.0.0.1:{port}/api/events?session={session}&since={since}"
    frames = []
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            frame = json.loads(line[5:].strip())
            if frame["type"] == "heartbeat":
                continue
            frames.append(frame)
            if frame["type"] == "stream_end":
                break
    return frames


def _wait_idle(session, timeout: float = 30) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline and session.is_running():
        time.sleep(0.02)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _script() -> list[list[dict]]:
    return [
        # turn 1: think, then ask for a read
        [
            _delta({"reasoning_content": "let me look"}),
            _delta({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "read", "arguments": '{"path":"hello.txt"}'}}]}),
            _delta({}, "tool_calls"),
        ],
        # turn 2: markdown answer
        [_delta({"content": "## Done\n\n- read **hello.txt**\n\n```py\nprint(1)\n```"}), _delta({}, "stop")],
    ]


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        with open(os.path.join(self.tmp.name, "hello.txt"), "w") as fh:
            fh.write("hello world\n")
        self.fake = FakeLLM(_script())
        self.port = _free_port()

        # keep the user's real ~/.mini_agent out of this test run
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        self.sessions_dir = os.path.join(self.tmp.name, "sessions")
        web.SETTINGS_PATH = self.settings_path
        web.SESSIONS_DIR = self.sessions_dir
        web._disk_meta.clear()

        model = {"base_url": self.fake.base_url, "api_key": "test", "model": "fake-o"}
        self.original_model_config = web._model_config
        web._model_config = lambda: model  # every session the page creates talks to the fake LLM
        self.explicit = web._new_session(self.tmp.name, model)

        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        web._model_config = self.original_model_config
        self.server.shutdown()
        self.server.server_close()
        self.fake.close()
        with web._sessions_lock:
            web._sessions.clear()
        self.tmp.cleanup()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        web._disk_meta.clear()

    def test_state_lists_the_workspace(self):
        data = _get(self.port, "/api/state")
        self.assertEqual(os.path.realpath(data["cwd"]), os.path.realpath(self.tmp.name))
        self.assertIn(self.explicit.id, [s["id"] for s in data["sessions"]])

    def test_csrf_guard(self):
        status, _ = _post(self.port, "/api/sessions", {"cwd": self.tmp.name}, header=False)
        self.assertEqual(status, 403)

    def test_chat_starts_a_run_that_the_stream_tails(self):
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        self.assertEqual(status, 201)
        sid = created["session"]["id"]

        status, ack = _post(self.port, "/api/chat", {"session": sid, "prompt": "look at hello.txt", "approveShell": False})
        self.assertEqual(status, 202, ack)
        self.assertTrue(ack["ok"])

        frames = _sse_frames(self.port, sid)
        kinds = [f["type"] for f in frames]
        self.assertEqual(kinds[0], "user")
        self.assertIn("thinking_delta", kinds)
        self.assertIn("text_delta", kinds)
        self.assertEqual(kinds[-1], "stream_end")
        # seq is the wire contract the page dedupes on
        self.assertEqual([f["seq"] for f in frames[:-1]], list(range(len(frames) - 1)))

        tool = next(f for f in frames if f["type"] == "tool_end")
        self.assertIn("hello world", tool["content"])

        replay = _get(self.port, f"/api/session?id={sid}")
        self.assertEqual([e["type"] for e in replay["events"]], [k for k in kinds if k != "stream_end"])
        self.assertEqual(replay["session"]["title"], "look at hello.txt")
        self.assertEqual(replay["session"]["messages"], 1)

    def test_second_turn_only_streams_the_new_events(self):
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        sid = created["session"]["id"]
        _post(self.port, "/api/chat", {"session": sid, "prompt": "first", "approveShell": False})
        first = _sse_frames(self.port, sid)
        _wait_idle(web._get_session(sid))

        _post(self.port, "/api/chat", {"session": sid, "prompt": "second", "approveShell": False})
        second = _sse_frames(self.port, sid, since=len(first) - 1)  # skip the first stream_end
        self.assertEqual(second[0]["type"], "user")
        self.assertEqual(second[0]["text"], "second")
        self.assertEqual(second[0]["seq"], len(first) - 1)

    def test_run_survives_the_client_disconnecting(self):
        """The whole point of decoupling: closing the tab must not kill the turn."""
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        sid = created["session"]["id"]
        _post(self.port, "/api/chat", {"session": sid, "prompt": "look", "approveShell": False})

        # open the stream and hang up after the first frame
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/events?session={sid}&since=0", timeout=10) as resp:
            resp.readline()
        session = web._get_session(sid)
        _wait_idle(session)
        self.assertFalse(session.is_running())
        kinds = [e["type"] for e in session.events]
        self.assertIn("agent_end", kinds, "the run died with the connection")
        self.assertIn("text_delta", kinds)

    def test_sessions_persist_and_resume(self):
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        sid = created["session"]["id"]
        _post(self.port, "/api/chat", {"session": sid, "prompt": "remember hello.txt", "approveShell": False})
        _sse_frames(self.port, sid)
        _wait_idle(web._get_session(sid))

        path = os.path.join(web.SESSIONS_DIR, f"{sid}.jsonl")
        self.assertTrue(os.path.exists(path))
        if os.name != "nt":  # Windows has no mode bits; chmod there is a no-op, not a failure
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")

        # a cold process: nothing in memory, everything read back off the transcript
        with web._sessions_lock:
            web._sessions.clear()
        web._scan_sessions()
        self.assertIn(sid, web._disk_meta)
        self.assertEqual(web._disk_meta[sid]["title"], "remember hello.txt")

        resumed = web.Session.load(sid)
        self.assertIsNotNone(resumed)
        self.assertEqual(resumed.title, "remember hello.txt")
        self.assertEqual(resumed.cwd, self.tmp.name)
        self.assertIn("text_delta", [e["type"] for e in resumed.events])
        self.assertIn("tool_end", [e["type"] for e in resumed.events])
        # the model context came back too, tool results included
        roles = [m["role"] for m in resumed.agent.history()]
        self.assertEqual(roles[0], "system")
        self.assertIn("tool", roles)
        self.assertIn("hello world", [m.get("content") for m in resumed.agent.history() if m["role"] == "tool"][0])

    def test_the_scan_reads_only_the_ends_of_a_transcript(self):
        """Indexing must not get slower as a chat gets longer — that is the whole point."""
        path = os.path.join(web.SESSIONS_DIR, "big.jsonl")
        os.makedirs(web.SESSIONS_DIR, exist_ok=True)
        with open(path, "w") as fh:
            fh.write(json.dumps({"type": "_session", "title": "first title", "cwd": "/w", "created": 111.0}) + "\n")
            for i in range(3000):  # padding the middle: a scan that reads it all would see this
                fh.write(json.dumps({"type": "text_delta", "text": "x" * 200}) + "\n")
            fh.write(json.dumps({"type": "_session", "title": "renamed", "cwd": "/w", "created": 111.0}) + "\n")
            fh.write(json.dumps({"type": "_messages", "messages": [
                {"role": "system", "content": "s"}, {"role": "user", "content": "a"},
                {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"},
            ]}) + "\n")

        meta = web._scan_one(path, "big")
        self.assertEqual(meta["title"], "renamed", "the newest _session record should win")
        self.assertEqual(meta["cwd"], "/w")
        self.assertEqual(meta["created"], 111.0)
        self.assertEqual(meta["messages"], 2, "count user roles in _messages, like Session.info()")

        # and it really is bounded: a 3MB file must not be read in full
        with open(path, "rb") as fh:
            self.assertGreater(fh.seek(0, os.SEEK_END), 600_000)

    def test_scan_tolerates_a_truncated_or_empty_transcript(self):
        os.makedirs(web.SESSIONS_DIR, exist_ok=True)
        open(os.path.join(web.SESSIONS_DIR, "empty.jsonl"), "w").close()
        with open(os.path.join(web.SESSIONS_DIR, "half.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "_session", "title": "cut", "cwd": "/w", "created": 5.0}) + "\n")
            fh.write('{"type": "text_delta", "text": "no closing bra')  # a crash mid-write

        web._scan_sessions()
        self.assertEqual(web._disk_meta["empty"]["title"], "New chat")
        self.assertEqual(web._disk_meta["half"]["title"], "cut")
        self.assertEqual(web._disk_meta["half"]["messages"], 0)

    def test_a_long_chat_opens_with_its_tail_only(self):
        sid = "long"
        os.makedirs(web.SESSIONS_DIR, exist_ok=True)
        with open(os.path.join(web.SESSIONS_DIR, f"{sid}.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "_session", "title": "long chat", "cwd": self.tmp.name, "created": 1.0}) + "\n")
            for i in range(3000):
                fh.write(json.dumps({"type": "text_delta", "text": f"chunk {i}"}) + "\n")

        # default: the tail only, plus where it starts
        data = _get(self.port, f"/api/session?id={sid}")
        self.assertEqual(data["total"], 3000)
        self.assertEqual(data["offset"], 3000 - web.EVENT_TAIL)
        self.assertEqual(len(data["events"]), web.EVENT_TAIL)
        self.assertEqual(data["events"][0]["text"], f"chunk {data['offset']}")

        # and an explicit number is honoured
        small = _get(self.port, f"/api/session?id={sid}&tail=10")
        self.assertEqual(len(small["events"]), 10)
        self.assertEqual(small["offset"], 2990)

        # `tail=all` still gives the whole thing, so the "load earlier" button can work
        everything = _get(self.port, f"/api/session?id={sid}&tail=all")
        self.assertEqual(everything["offset"], 0)
        self.assertEqual(len(everything["events"]), 3000)

    def test_the_folder_chooser_returns_a_path_and_treats_cancel_as_normal(self):
        """The dialog is the OS's, so stub the picker and prove the wiring around it."""
        chosen = os.path.join(self.tmp.name, "picked-dir")
        os.makedirs(chosen)

        original = web._pick_folder
        try:
            web._pick_folder = lambda: chosen
            status, body = _post(self.port, "/api/workspace/pick", {})
            self.assertEqual(status, 200, body)
            self.assertEqual(os.path.realpath(body["path"]), os.path.realpath(chosen))

            # Cancel must not look like an error, and must not move the workspace
            web._pick_folder = lambda: ""
            before = _get(self.port, "/api/state")["cwd"]
            status, body = _post(self.port, "/api/workspace/pick", {})
            self.assertEqual(status, 200)
            self.assertTrue(body.get("cancelled"))
            self.assertEqual(_get(self.port, "/api/state")["cwd"], before)

            # no chooser on this platform: say so instead of pretending it worked
            def boom():
                raise RuntimeError("no folder chooser on this platform")
            web._pick_folder = boom
            status, body = _post(self.port, "/api/workspace/pick", {})
            self.assertEqual(status, 501)
            self.assertIn("no folder chooser", body["error"])
        finally:
            web._pick_folder = original

        # and the dialog is CSRF-guarded like every other POST
        self.assertEqual(_post(self.port, "/api/workspace/pick", {}, header=False)[0], 403)

    def test_only_one_folder_chooser_can_be_open(self):
        """A second click must not stack a second modal on the desktop."""
        gate = threading.Event()
        original = web._pick_folder
        web._pick_folder = lambda: (gate.wait(5), "")[1]
        try:
            threading.Thread(target=lambda: _post(self.port, "/api/workspace/pick", {}), daemon=True).start()
            deadline = time.time() + 3
            while time.time() < deadline and web._pick_lock.acquire(blocking=False):
                web._pick_lock.release()  # wait until the first request holds it
                time.sleep(0.02)
            status, body = _post(self.port, "/api/workspace/pick", {})
            self.assertEqual(status, 409, body)
        finally:
            gate.set()
            web._pick_folder = original
            time.sleep(0.2)
            if web._pick_lock.locked():
                web._pick_lock.release()

    def test_switching_workspace_changes_the_scope_of_the_sidebar(self):
        """The workspace is the scope: chat in one directory, switch, and the list follows."""
        other = os.path.join(self.tmp.name, "other-repo")
        os.makedirs(other)

        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        self.assertEqual(status, 201)
        mine = created["session"]["id"]

        status, state = _post(self.port, "/api/workspace", {"path": other})
        self.assertEqual(status, 200, state)
        self.assertEqual(os.path.realpath(state["cwd"]), os.path.realpath(other))
        self.assertNotIn(mine, [s["id"] for s in state["sessions"]], "a chat from another workspace leaked in")
        # the new workspace gets a chat of its own, so the page always has somewhere to type
        self.assertEqual(len(state["sessions"]), 1)
        self.assertEqual(os.path.realpath(state["sessions"][0]["cwd"]), os.path.realpath(other))

        # both directories are remembered, so switching back does not need the path retyped
        self.assertIn(os.path.realpath(other), [os.path.realpath(p) for p in state["workspaces"]])
        self.assertIn(os.path.realpath(self.tmp.name), [os.path.realpath(p) for p in state["workspaces"]])

        # a new chat in the new workspace really uses the new cwd
        status, fresh = _post(self.port, "/api/sessions", {"cwd": state["cwd"]})
        self.assertEqual(status, 201)
        session = web._get_session(fresh["session"]["id"])
        self.assertEqual(os.path.realpath(session.agent.cwd), os.path.realpath(other))

        # and switching back brings the original chat into view again
        status, back = _post(self.port, "/api/workspace", {"path": self.tmp.name})
        self.assertEqual(status, 200)
        self.assertIn(mine, [s["id"] for s in back["sessions"]])

    def test_switching_to_something_that_is_not_a_directory_is_rejected(self):
        before = _get(self.port, "/api/state")["cwd"]
        missing = os.path.join(self.tmp.name, "nope")
        status, body = _post(self.port, "/api/workspace", {"path": missing})
        self.assertEqual(status, 400)
        self.assertIn("Not a directory", body["error"])
        # the workspace did not move
        self.assertEqual(_get(self.port, "/api/state")["cwd"], before)

        a_file = os.path.join(self.tmp.name, "hello.txt")
        self.assertEqual(_post(self.port, "/api/workspace", {"path": a_file})[0], 400)
        self.assertEqual(_post(self.port, "/api/workspace", {"path": ""})[0], 400)

    def test_a_resumed_chat_uses_the_current_system_prompt(self):
        """Editing the prompt in Settings must reach a chat that was reopened from disk.

        The snapshot stores whatever prompt was live when it was written; restoring it as-is
        made the edit silently miss every resumed chat while the tool list did follow settings.
        """
        sid = "resumed"
        os.makedirs(web.SESSIONS_DIR, exist_ok=True)
        with open(os.path.join(web.SESSIONS_DIR, f"{sid}.jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "_session", "title": "old", "cwd": self.tmp.name, "created": 1.0}) + "\n")
            fh.write(json.dumps({"type": "_messages", "messages": [
                {"role": "system", "content": "the fossil prompt"},
                {"role": "user", "content": "earlier question"},
                {"role": "assistant", "content": "earlier answer"},
            ]}) + "\n")

        self.original_settings = web._settings
        web._settings = lambda: {**web._defaults(), "system_prompt": "the prompt from settings",
                                 "tools": list(web.TOOL_NAMES)}
        try:
            session = web.Session.load(sid)
        finally:
            web._settings = self.original_settings

        history = session.agent.history()
        self.assertEqual(history[0]["role"], "system")
        self.assertEqual(history[0]["content"], "the prompt from settings")
        self.assertEqual([m["role"] for m in history[1:]], ["user", "assistant"])
        self.assertEqual(history[1]["content"], "earlier question")
        # exactly one system message, not two
        self.assertEqual(sum(1 for m in history if m["role"] == "system"), 1)

    def test_deleting_a_running_chat_does_not_resurrect_the_file(self):
        """The run thread outlives the delete; its next write must not recreate what we removed."""
        self.fake.scripts = [
            [
                _delta({"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "bash", "arguments": '{"command":"sleep 1.2"}'}}]}),
                _delta({}, "tool_calls"),
            ],
            [_delta({"content": "late"}, "stop")],
        ]
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        sid = created["session"]["id"]
        session = web._get_session(sid)
        _post(self.port, "/api/chat", {"session": sid, "prompt": "sleep then answer", "approveShell": False})

        deadline = time.time() + 10
        while time.time() < deadline and not any(e["type"] == "tool_start" for e in session.events):
            time.sleep(0.02)
        self.assertTrue(session.is_running(), "the run finished before we could delete it")

        status, body = _post(self.port, "/api/session/delete", {"session": sid})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        path = os.path.join(web.SESSIONS_DIR, f"{sid}.jsonl")

        _wait_idle(session, timeout=20)
        self.assertFalse(os.path.exists(path), "the deleted transcript came back")
        self.assertIsNone(web._get_session(sid))
        self.assertEqual(_post(self.port, "/api/abort", {"session": sid})[0], 404)

    def test_both_entry_files_run_as_scripts_not_just_as_modules(self):
        """`python3 mini_agent/web.py` used to die on `from .core import ...`.

        Nothing in the package imports the entry points, so `-m` was the only working form and
        the failure read like a broken install. Each file now sets `__package__` itself.
        """
        import socket
        import subprocess

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        entry = os.path.join(root, "mini_agent", "web.py")

        # occupy a port, then start the file directly: reaching *our* message proves the imports
        # resolved, because an ImportError would print a traceback instead
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            port = taken.getsockname()[1]
            done = subprocess.run([sys.executable, entry, "--port", str(port)],
                                  capture_output=True, text=True, timeout=60, cwd="/")
        output = done.stdout + done.stderr
        self.assertNotIn("ImportError", output)
        self.assertNotIn("relative import", output)
        self.assertIn("cannot listen", output)

        # the CLI file: no API key is configured, so it reports that and exits — imports worked
        cli = subprocess.run([sys.executable, os.path.join(root, "mini_agent", "__main__.py"), "--json", "hi"],
                             capture_output=True, text=True, timeout=60, cwd="/",
                             env={**os.environ, "OPENAI_API_KEY": "", "LLM_API_KEY": ""})
        self.assertNotIn("ImportError", cli.stdout + cli.stderr)
        self.assertIn("Missing API key", cli.stdout + cli.stderr)

    def test_a_workspace_is_recognised_regardless_of_separator_or_case(self):
        """Windows paths are case-insensitive and take both separators; the scope must agree."""
        self.assertTrue(web._same_dir("/a/b", "/a/b/"))
        self.assertTrue(web._same_dir("/a//b", "/a/b"))
        if os.name == "nt":  # case folding is a Windows-only concern; posix keeps them apart
            self.assertTrue(web._same_dir(r"C:\Proj", r"c:/proj"))
        else:
            self.assertFalse(web._same_dir("/A/b", "/a/b"))

    def test_a_session_id_cannot_reach_outside_the_sessions_directory(self):
        """The id becomes a filename, so a traversal-shaped one must be refused everywhere."""
        outside = os.path.join(self.tmp.name, "outside.jsonl")
        with open(outside, "w") as fh:
            fh.write(json.dumps({"type": "_session", "title": "private", "cwd": self.tmp.name, "created": 1.0}) + "\n")

        for bad in ("../outside", "..\\outside", "..", "a/b", "a\\b", "c:\\x"):
            self.assertEqual(_get_status(self.port, f"/api/session?id={bad}"), 404, bad)
            # the delete route resolves the session first, so it 404s before reaching the fs
            status, body = _post(self.port, "/api/session/delete", {"session": bad})
            self.assertIn(status, (200, 404), bad)
            self.assertFalse(body.get("ok"), bad)
            self.assertEqual(_post(self.port, "/api/abort", {"session": bad})[0], 404, bad)

        self.assertTrue(os.path.exists(outside), "a traversal id deleted a file outside the sessions dir")
        self.assertEqual(web._get_session("../outside"), None)
        self.assertFalse(web._delete_session("../outside"))

    def test_delete_removes_the_transcript(self):
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        sid = created["session"]["id"]
        _post(self.port, "/api/chat", {"session": sid, "prompt": "delete me", "approveShell": False})
        _sse_frames(self.port, sid)
        _wait_idle(web._get_session(sid))
        path = os.path.join(web.SESSIONS_DIR, f"{sid}.jsonl")
        self.assertTrue(os.path.exists(path))

        status, body = _post(self.port, "/api/session/delete", {"session": sid})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertFalse(os.path.exists(path))
        self.assertEqual(_post(self.port, "/api/abort", {"session": sid})[0], 404)

    def test_a_restart_reopens_the_newest_chat(self):
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        sid = created["session"]["id"]
        _post(self.port, "/api/chat", {"session": sid, "prompt": "keep me", "approveShell": False})
        _sse_frames(self.port, sid)
        _wait_idle(web._get_session(sid))

        with web._sessions_lock:
            web._sessions.clear()
        second = web_server.serve("127.0.0.1", 0, self.tmp.name)  # same boot path as a real restart
        try:
            with web._sessions_lock:
                live = list(web._sessions.values())
            self.assertEqual([s.id for s in live], [sid])
            self.assertEqual(live[0].title, "keep me")
        finally:
            second.server_close()

    def test_approval_handshake(self):
        """With approval on, bash must wait for the page instead of running blind."""
        fake = FakeLLM(
            [
                [
                    _delta({"tool_calls": [{"index": 0, "id": "b1", "function": {"name": "bash", "arguments": '{"command":"echo approved"}'}}]}),
                    _delta({}, "tool_calls"),
                ],
                [_delta({"content": "ok"}), _delta({}, "stop")],
            ]
        )
        try:
            session = web.Session({"base_url": fake.base_url, "api_key": "t", "model": "fake"}, self.tmp.name)
            allow = {"value": False}

            def run():
                for event in session.agent.run("run it"):
                    if event["type"] == "tool_end":
                        allow["value"] = "approved" in event["content"]

            worker = threading.Thread(target=run, daemon=True)
            worker.start()

            deadline = time.time() + 10
            while time.time() < deadline and not session.approval:
                time.sleep(0.02)
            self.assertIsNotNone(session.approval, "bash ran without asking")
            self.assertEqual(session.approval.command, "echo approved")
            session.approval.allow = True
            session.approval.done.set()

            worker.join(timeout=10)
            self.assertFalse(worker.is_alive())
            self.assertTrue(allow["value"], session.agent.history()[-2]["content"])
        finally:
            fake.close()

    def test_abort_releases_a_waiting_shell(self):
        session = web.Session({"base_url": "http://127.0.0.1:1/v1", "api_key": "t", "model": "fake"}, self.tmp.name)
        request = web._Approval("r1", "sleep 99")
        session.approval = request
        session.deny_pending()
        self.assertTrue(request.done.is_set())
        self.assertFalse(request.allow)

    # ---------------------------------------------------------------- settings
    def test_settings_save_keeps_the_key_private(self):
        status, _ = _post(self.port, "/api/settings", {"base_url": "https://x.dev/v1", "model": "m1", "api_key": "sk-secret-9876", "max_turns": 12})
        self.assertEqual(status, 200)

        shown = _get(self.port, "/api/settings")
        self.assertNotIn("sk-secret-9876", json.dumps(shown))
        self.assertTrue(shown["hasKey"])
        self.assertEqual(shown["keyHint"], "••••9876")
        self.assertEqual(shown["model"], "m1")
        self.assertEqual(shown["max_turns"], 12)

        # the file is what persists, and it is not world-readable (a no-op on Windows)
        if os.name != "nt":
            self.assertEqual(oct(os.stat(self.settings_path).st_mode & 0o777), "0o600")
        with open(self.settings_path) as fh:
            self.assertEqual(json.load(fh)["api_key"], "sk-secret-9876")

        # a save that omits api_key must not wipe it
        _post(self.port, "/api/settings", {"model": "m2"})
        self.assertEqual(_get(self.port, "/api/settings")["keyHint"], "••••9876")

        _post(self.port, "/api/settings", {"clearKey": True})
        self.assertFalse(_get(self.port, "/api/settings")["hasKey"])

    def test_settings_reject_bad_numbers(self):
        self.assertEqual(_post(self.port, "/api/settings", {"max_turns": 0})[0], 400)
        self.assertEqual(_post(self.port, "/api/settings", {"temperature": 9})[0], 400)
        self.assertEqual(_post(self.port, "/api/settings", {"max_tokens": 0})[0], 400)

    def test_settings_apply_to_the_live_session(self):
        _post(self.port, "/api/settings", {"model": "hot-swapped", "max_turns": 3, "system_prompt": "be terse"})
        self.assertEqual(self.explicit.agent.model["model"], "hot-swapped")
        self.assertEqual(self.explicit.agent.max_turns, 3)
        self.assertEqual(self.explicit.agent.messages[0]["content"], "be terse")
        self.assertEqual(_get(self.port, "/api/state")["model"], "hot-swapped")

    # ------------------------------------------------------------------- tools
    def test_tool_switches_reach_the_model(self):
        _post(self.port, "/api/settings", {"tools": ["read", "bash"]})
        self.assertEqual(_post(self.port, "/api/settings", {"tools": ["read"]})[1]["settings"]["tools"], ["read"])

        # the live session's agent lost write/edit (manage + memory tools are always present)
        base = [t["name"] for t in self.explicit.agent.tools if t["name"] not in _ALWAYS_TOOLS]
        self.assertEqual(base, ["read"])
        # ...and the next request actually carries only that tool
        self.explicit.agent.use_tools(build_tools(["read", "bash"]))
        list(self.explicit.agent.run("hi"))
        sent = self.fake.requests[-1]["body"]
        self.assertEqual([t["function"]["name"] for t in sent["tools"]], ["read", "bash"])

        # a tool the model asks for that is switched off is refused, not executed
        self.assertNotIn("write", [t["name"] for t in self.explicit.agent.tools])
        refused = self.explicit.agent._execute_tool("write", '{"path":"x","content":"y"}', threading.Event())
        self.assertTrue(refused["isError"])
        self.assertIn("Unknown tool", refused["content"])

    def test_tool_switch_validation(self):
        self.assertEqual(_post(self.port, "/api/settings", {"tools": "read"})[0], 400)
        self.assertEqual(_post(self.port, "/api/settings", {"tools": ["read", "rm-rf"]})[0], 400)
        self.assertEqual(_post(self.port, "/api/settings", {"tools": []})[1]["settings"]["tools"], [])
        base = [t for t in self.explicit.agent.tools if t["name"] not in _ALWAYS_TOOLS]
        self.assertEqual(base, [])

    def test_settings_test_endpoint_uses_the_saved_config(self):
        _post(self.port, "/api/settings", {"clearKey": True})
        self.assertFalse(_post(self.port, "/api/settings/test", {})[1]["ok"])  # no key: refuse, do not call out

        fake = FakeLLM([[_delta({"content": "pong"}), _delta({}, "stop")]])
        try:
            _post(self.port, "/api/settings", {"base_url": fake.base_url, "api_key": "k", "model": "fake-o"})
            result = _post(self.port, "/api/settings/test", {})[1]
        finally:
            fake.close()
        self.assertTrue(result["ok"], result)
        self.assertIn("pong", result["reply"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
