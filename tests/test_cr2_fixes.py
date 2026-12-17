"""第二轮走查修复（CR2-01..22）的回归测试 + 原 CR2-15..18 盲点补测。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_cr2_fixes.py
"""
from __future__ import annotations

import json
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

from mini_agent import ask, encoding, group_state as gs_mod, jobs, mcp, schedule, web, web_server, webtools  # noqa: E402
from mini_agent import ToolContext  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")

SERVER = r'''
import sys, json
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    msg = json.loads(line)
    if "id" not in msg or not isinstance(msg.get("id"), int): continue
    rid = msg["id"]
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":"2024-11-05","capabilities":{},"serverInfo":{}}}), flush=True)
    elif m == "tools/list":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"tools":[{"name":"add","description":"d","inputSchema":{"type":"object","properties":{"a":{"type":"number"},"b":{"type":"number"}}}}]}}), flush=True)
    elif m == "tools/call":
        p = msg.get("params", {})
        a = int(p.get("arguments", {}).get("a", 0)); b = int(p.get("arguments", {}).get("b", 0))
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"content":[{"type":"text","text":str(a+b)}]}}), flush=True)
'''

SLOW_SERVER = r'''
import sys
for line in sys.stdin:
    pass  # 读但不回
'''


def _write_server(tmp, body):
    p = os.path.join(tmp, "server.py")
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(body)
    return p


def _write_mcp(tmp, script):
    with open(os.path.join(tmp, "mcp.json"), "w", encoding="utf-8") as fh:
        json.dump({"servers": {"calc": {"command": sys.executable, "args": [script], "enabled": True}}}, fh)


def _close_mcp():
    with mcp._clients_lock:
        entries = list(mcp._clients.values())
        mcp._clients.clear()
    for e in entries:
        e["client"].close()


class _FakeResp:
    def __init__(self, body, content_type="text/html; charset=utf-8", status=200):
        self._body = body
        self.headers = {"Content-Type": content_type}
        self.status = status
        self.read_calls = 0

    def read(self, n=-1):
        self.read_calls += 1
        if n == -1:
            d, self._body = self._body, b""
            return d
        d, self._body = self._body[:n], self._body[n:]
        return d

    def getcode(self):
        return self.status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


# ---------------------------------------------------------------- MCP（CR2-01 / CR2-15）
class McpFixTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        _close_mcp()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_timeout(self):
        """CR2-15：server 读 stdin 不回包 → 超时 McpError，pending 清空。"""
        script = _write_server(self.tmp, SLOW_SERVER)
        client = mcp._Client("slow", sys.executable, [script], {}, "key-slow")
        try:
            with mock.patch.object(mcp, "_REQUEST_TIMEOUT", 0.5):
                with self.assertRaises(mcp.McpError) as cm:
                    client.handshake()
                self.assertIn("超时", str(cm.exception))
            self.assertEqual(client._pending, {}, "超时后 pending 应被 pop")
        finally:
            client.close()

    def test_death_evicts(self):
        """CR2-01：server 死了 → 调用报错 → _clients 被 evict。"""
        script = _write_server(self.tmp, SERVER)
        _write_mcp(self.tmp, script)
        tools = mcp.build_mcp_tools(self.tmp)
        with mcp._clients_lock:
            key = next(iter(mcp._clients))
            proc = mcp._clients[key]["client"].proc
        proc.terminate()
        proc.wait(timeout=5)
        add = next(t for t in tools if t["name"] == "mcp__calc__add")
        res = add["execute"]({"a": 1, "b": 2}, None)
        self.assertTrue(res["isError"])
        with mcp._clients_lock:
            self.assertNotIn(key, mcp._clients, "死 client 应被 evict")


# ---------------------------------------------------------------- schedule（CR2-04）
class ScheduleResumeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_resume_completed_once_rejected(self):
        store = schedule.ScheduleStore(self.tmp)
        past = "2000-01-01 00:00"
        t = store.create("o", "p", "sess", {"type": "once", "at": past}, time.time())
        store.tick(time.time(), lambda x: True)  # 触发（at 已过）→ disabled, next_run=None
        self.assertFalse(store.get(t["id"])["enabled"])
        self.assertIsNone(store.get(t["id"])["next_run"])
        t2 = store.toggle(t["id"], True)  # at 已过 → 拒绝 resume
        self.assertFalse(t2["enabled"], "已完成的 once 不可 resume")

    def test_resume_once_recomputes_when_at_future(self):
        store = schedule.ScheduleStore(self.tmp)
        future = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 3600))
        t = store.create("o", "p", "sess", {"type": "once", "at": future}, time.time())
        store.edit(t["id"], {"next_run": None, "enabled": False})  # 模拟异常态
        t2 = store.toggle(t["id"], True)
        self.assertTrue(t2["enabled"])
        self.assertIsNotNone(t2["next_run"])


# ---------------------------------------------------------------- group_state（CR2-05）
class EmptyStagesCompleteTest(unittest.TestCase):
    def test_complete_empty_stages_succeeds(self):
        holder = {"state": gs_mod.default_state()}
        tools = {t["name"]: t for t in gs_mod.build_group_state_tools(
            lambda: holder["state"], lambda s: holder.__setitem__("state", s))}
        tools["group_goal"]["execute"]({"action": "start", "title": "T", "objective": "O", "acceptance": "A"}, None)
        res = tools["group_goal"]["execute"]({"action": "complete", "summary": "s"}, None)
        self.assertNotIn("isError", res, "空 stages 的 goal 应能 complete")
        self.assertEqual(json.loads(res["content"])["status"], "completed")


# ---------------------------------------------------------------- webtools（CR2-06/07/16）
class WebtoolsFixTest(unittest.TestCase):
    def test_read_limited_exactly_limit_not_over(self):
        """CR2-06：恰好等于 limit 不算 truncated，多 1 字节才算。"""
        body, over = webtools._read_limited(_FakeResp(b"x" * 100), 100)
        self.assertEqual(len(body), 100)
        self.assertFalse(over)
        body2, over2 = webtools._read_limited(_FakeResp(b"x" * 101), 100)
        self.assertEqual(len(body2), 100)
        self.assertTrue(over2)

    def test_fetch_status_400_does_not_read_body(self):
        """CR2-07：4xx 不再读 body。"""
        resp = _FakeResp(b"", status=404)
        with mock.patch.object(webtools.urllib.request, "urlopen", return_value=resp):
            res = webtools.fetch("http://x")
        self.assertTrue(res["isError"])
        self.assertEqual(resp.read_calls, 0, "4xx 不应读 body")

    def test_fetch_over_max_bytes_truncated(self):
        """CR2-16：MAX_FETCH_BYTES 超限 → details.truncated True。"""
        with mock.patch.object(webtools, "MAX_FETCH_BYTES", 10):
            with mock.patch.object(webtools.urllib.request, "urlopen",
                                   return_value=_FakeResp(b"x" * 100, content_type="text/plain")):
                res = webtools.fetch("http://x", max_chars=1000)
        self.assertTrue(res["details"]["truncated"])
        self.assertIn("[…truncated]", res["content"])


# ---------------------------------------------------------------- encoding（CR2-19）
class EncodingTest(unittest.TestCase):
    def test_decode_output(self):
        self.assertEqual(encoding.decode_output(b"hello"), "hello")  # ascii
        self.assertEqual(encoding.decode_output("中文".encode("utf-8")), "中文")  # utf-8
        self.assertEqual(encoding.decode_output(b"\xff\xfe bad", prefer_oem=True).__class__, str)  # 容错

    def test_tools_reuses_encoding(self):
        from mini_agent import tools
        self.assertIs(tools._decode_output, encoding.decode_output, "tools 应复用 encoding.decode_output")


# ---------------------------------------------------------------- ask stale（CR2-17）
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(port, path, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-Mini-Agent": "1"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


class AskStaleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        web.SETTINGS_PATH = os.path.join(self.tmp.name, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp.name, "sessions")
        web._disk_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        self.port = _free_port()
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.session = web._new_session(self.tmp.name)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        with web._sessions_lock:
            web._sessions.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        self.tmp.cleanup()

    def test_answer_then_answer_stale(self):
        self.session.ask = ask.Ask("rid1", "q", [])
        self.assertEqual(_post(self.port, "/api/ask/answer", {"session": self.session.id, "rid": "rid1", "answer": "a"})[0], 200)
        status, body = _post(self.port, "/api/ask/answer", {"session": self.session.id, "rid": "rid1", "answer": "b"})
        self.assertEqual(status, 409)

    def test_answer_after_timeout_stale(self):
        self.session.ask = ask.Ask("rid1", "q", [])
        # 模拟已超时/已清：session.ask 置 None（等价于 finally 清空）
        self.session.ask = None
        status, body = _post(self.port, "/api/ask/answer", {"session": self.session.id, "rid": "rid1", "answer": "x"})
        self.assertEqual(status, 409)


# ---------------------------------------------------------------- jobs kill 时序（CR2-18）
class JobKillTimingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        with jobs._jobs_lock:
            jobs._jobs.clear()

    def tearDown(self):
        for j in jobs.list_jobs():
            if j["status"] == "running":
                jobs.kill_job(j["id"])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_kill_status_stable(self):
        argv = [sys.executable, "-c", "import time; [print(i, flush=True) for i in range(1000)]; time.sleep(5)"]
        job = jobs.start("python -c ...", self.tmp, argv, __import__("mini_agent").tools._kill_tree)
        time.sleep(0.3)  # 让它开始产出
        jobs.kill_job(job["id"])
        # 等 reader 收尾
        deadline = time.time() + 5
        while time.time() < deadline and job["status"] == "running":
            time.sleep(0.05)
        self.assertEqual(job["status"], "killed", "kill 后 status 应稳定为 killed")


# ---------------------------------------------------------------- 前端静态
class FrontendFixStaticTest(unittest.TestCase):
    def test_frontend_fixes(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        # CR2-10/11 fmtNextRun
        self.assertIn("return esc(ts)", src)
        self.assertIn("if (!ts) return", src)
        # CR2-12 answerAsk 失败不删卡（catch 里恢复按钮 + note + return）
        self.assertIn("回答失败", src)
        # CR2-13 inFlight
        self.assertIn("approvalInFlight", src)
        self.assertIn("askInFlight", src)
        # CR2-14 a11y（ask-card 动态建在 app.js；collabBody 的 aria-live 在 index.html）
        self.assertIn('setAttribute("role", "region")', src)
        self.assertIn('setAttribute("aria-label", "agent 提问")', src)
        # CR2-20/21/22
        self.assertNotIn("let schedulesList", src)
        self.assertIn("function setListNote", src)
        self.assertIn("function listDelBtn", src)

    def test_frontend_a11y_index_html(self):
        idx = os.path.join(ROOT, "mini_agent", "web", "index.html")
        with open(idx, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('aria-live="polite"', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
