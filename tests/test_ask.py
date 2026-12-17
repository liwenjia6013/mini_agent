"""卡片式交互 ask_user 用例。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_ask.py
"""
from __future__ import annotations

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)

from mini_agent import ask, groups as groups_mod, web, web_server  # noqa: E402
from mini_agent import ToolContext  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")
APP_CSS = os.path.join(ROOT, "mini_agent", "web", "app.css")


def _answer(text):
    return [_delta({"content": text}), _delta({}, "stop")]


class _FakeSession:
    def __init__(self):
        self.ask = None


def _run_ask(session, ctx, args):
    tool = ask.build_ask_tool(session)
    result = {}
    t = threading.Thread(target=lambda: result.update(tool["execute"](args, ctx)))
    t.start()
    return t, result


def _wait_until(fn, timeout=3):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------- 工具校验
class AskToolValidationTest(unittest.TestCase):
    def test_question_empty(self):
        tool = ask.build_ask_tool(_FakeSession())
        res = tool["execute"]({"question": "  "}, ToolContext(cwd=".", abort=threading.Event()))
        self.assertTrue(res["isError"])

    def test_options_invalid(self):
        tool = ask.build_ask_tool(_FakeSession())
        ctx = ToolContext(cwd=".", abort=threading.Event())
        res = tool["execute"]({"question": "q", "options": "not-a-list"}, ctx)
        self.assertTrue(res["isError"])
        res = tool["execute"]({"question": "q", "options": [1, 2]}, ctx)
        self.assertTrue(res["isError"])
        res = tool["execute"]({"question": "q", "options": ["x"] * 11}, ctx)
        self.assertTrue(res["isError"])
        self.assertIn("10", res["content"])

    def test_concurrent_ask(self):
        session = _FakeSession()
        session.ask = ask.Ask("r1", "q1", [])
        tool = ask.build_ask_tool(session)
        res = tool["execute"]({"question": "q2"}, ToolContext(cwd=".", abort=threading.Event()))
        self.assertTrue(res["isError"])
        self.assertIn("已有问题", res["content"])


# ---------------------------------------------------------------- 阻塞-回答
class AskBlockingTest(unittest.TestCase):
    def test_answer_wakes_blocking_ask(self):
        session = _FakeSession()
        ctx = ToolContext(cwd=".", abort=threading.Event())
        t, result = _run_ask(session, ctx, {"question": "选什么？", "options": ["红", "蓝"]})
        self.assertTrue(_wait_until(lambda: session.ask is not None))
        self.assertEqual(session.ask.question, "选什么？")
        self.assertEqual(session.ask.options, ["红", "蓝"])
        session.ask.answer = "红"
        session.ask.done.set()
        t.join(timeout=3)
        self.assertFalse(t.is_alive())
        self.assertEqual(result["content"], "用户回答：红")
        self.assertIsNone(session.ask, "回答后 pending 清空")

    def test_timeout(self):
        session = _FakeSession()
        ctx = ToolContext(cwd=".", abort=threading.Event())
        with mock.patch.object(ask, "ASK_TIMEOUT", 0.3):
            t, result = _run_ask(session, ctx, {"question": "q"})
            t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertTrue(result["isError"])
        self.assertIn("超时", result["content"])
        self.assertIsNone(session.ask)

    def test_abort(self):
        session = _FakeSession()
        evt = threading.Event()
        ctx = ToolContext(cwd=".", abort=evt)
        t, result = _run_ask(session, ctx, {"question": "q"})
        self.assertTrue(_wait_until(lambda: session.ask is not None))
        evt.set()
        t.join(timeout=3)
        self.assertFalse(t.is_alive())
        self.assertTrue(result["isError"])
        self.assertIn("已中止", result["content"])
        self.assertIsNone(session.ask)


# ---------------------------------------------------------------- HTTP
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(port, path, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=__import__("json").dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Mini-Agent": "1"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, __import__("json").loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, __import__("json").loads(err.read() or b"{}")


def _get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
            return resp.status, __import__("json").loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, __import__("json").loads(err.read() or b"{}")


class AskHttpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        web.SETTINGS_PATH = os.path.join(self.tmp.name, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp.name, "sessions")
        web._disk_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        self.port = _free_port()
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.session = web._new_session(self.tmp.name)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        self.tmp.cleanup()

    def test_get_ask_null_without_pending(self):
        status, body = _get(self.port, f"/api/ask?session={self.session.id}")
        self.assertEqual(status, 200)
        self.assertIsNone(body["ask"])

    def test_answer_flow(self):
        self.session.ask = ask.Ask("rid1", "选颜色", ["红", "蓝"])
        status, body = _get(self.port, f"/api/ask?session={self.session.id}")
        self.assertEqual(body["ask"]["rid"], "rid1")
        self.assertEqual(body["ask"]["question"], "选颜色")
        self.assertEqual(body["ask"]["options"], ["红", "蓝"])
        status, body = _post(self.port, "/api/ask/answer", {"session": self.session.id, "rid": "rid1", "answer": "红"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        # 回答后 GET null
        status, body = _get(self.port, f"/api/ask?session={self.session.id}")
        self.assertIsNone(body["ask"])

    def test_stale_rid_409(self):
        self.session.ask = ask.Ask("rid1", "q", [])
        status, body = _post(self.port, "/api/ask/answer", {"session": self.session.id, "rid": "wrong", "answer": "x"})
        self.assertEqual(status, 409)
        self.assertEqual(body["code"], "stale")

    def test_no_session_404(self):
        status, body = _post(self.port, "/api/ask/answer", {"session": "nonexistent", "rid": "r", "answer": "x"})
        self.assertEqual(status, 404)

    def test_empty_answer_400(self):
        self.session.ask = ask.Ask("rid1", "q", [])
        status, body = _post(self.port, "/api/ask/answer", {"session": self.session.id, "rid": "rid1", "answer": "  "})
        self.assertEqual(status, 400)


# ---------------------------------------------------------------- 挂载
class AskMountingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_settings = web.SETTINGS_PATH
        self._orig_sessions_dir = web.SESSIONS_DIR
        web.SETTINGS_PATH = os.path.join(self.tmp, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp, "sessions")
        web._disk_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()

    def tearDown(self):
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = self._orig_settings
        web.SESSIONS_DIR = self._orig_sessions_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_main_session_has_ask_user(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        self.assertIn("ask_user", names)
        self.assertEqual(names.count("ask_user"), 1)

    def test_group_run_bot_no_ask_user(self):
        gs = groups_mod.GroupSession(self.tmp, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)
        bot = {"id": "b_aaaaaaaa", "name": "甲", "role": "", "system_prompt": "", "skills": []}
        fake = FakeLLM([_answer("ok")])
        run_context = {
            "model": {"base_url": fake.base_url, "api_key": "k", "model": "m"},
            "tools": [{"name": "read", "description": "", "parameters": {}, "execute": lambda a, c: {}}],
            "max_turns": 5, "context_window": 65536, "summarize": False,
        }
        try:
            gs._run_bot(bot, {"b_aaaaaaaa": "甲"}, [], "hi", run_context, [])
            names = [t["name"] for t in gs._current_agent.tools]
        finally:
            fake.close()
        self.assertNotIn("ask_user", names)

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        self.assertNotIn("ask_user", TOOL_NAMES)


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_app_js_ask(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        for kw in ("checkAsk", "showAsk", "answerAsk", "askRid", "/api/ask"):
            self.assertIn(kw, src, kw)

    def test_css_ask(self):
        with open(APP_CSS, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(".ask-card", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
