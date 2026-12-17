"""走查修复轮（docs/code-review.md 的 CR 项）回归测试。

覆盖：CR-01/02/05/06/08/10/11/13/15/16/17/18/26/27。无 API key（fake-SSE / mock）。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_fixes.py
"""
from __future__ import annotations

import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
sys.path.insert(0, TESTS)

from mini_agent import cli, groups as groups_mod, llm, skills as skills_mod, web, web_server  # noqa: E402
from mini_agent.config import model_config  # noqa: E402
from mini_agent import Agent  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402


# ---------------------------------------------------------------- CR-02 / 06 / 05
class LLMFixTest(unittest.TestCase):
    def test_tool_call_name_not_duplicated_across_chunks(self):
        """CR-02：网关在每个 chunk 重发 name，重组出的 name 应仍是 read 不是 readread。"""
        fake = FakeLLM([[
            _delta({"tool_calls": [{"index": 0, "id": "call_a",
                                    "function": {"name": "read", "arguments": '{"path":"x"}'}}]}),
            _delta({"tool_calls": [{"index": 0, "function": {"name": "read", "arguments": '{"path":"x"}'}}]}),
            _delta({}, "tool_calls"),
        ]])
        try:
            calls = [ev["tool_call"] for ev in llm.stream_chat(
                {"base_url": fake.base_url, "api_key": "k", "model": "m"},
                [{"role": "user", "content": "hi"}], None, threading.Event()) if ev["type"] == "tool_call"]
        finally:
            fake.close()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["function"]["name"], "read")

    def test_fallback_tool_call_id_is_uuid_hex_and_unique(self):
        """CR-06：无 id 的 tool_call 兜底 id 形如 call_<8hex>，两次不同。"""
        scripts = []
        for _ in range(2):
            scripts.append([
                _delta({"tool_calls": [{"index": 0, "function": {"name": "read", "arguments": "{}"}}]}),
                _delta({}, "tool_calls"),
            ])
        fake = FakeLLM(scripts)
        ids: list[str] = []
        try:
            for _ in range(2):
                calls = [ev["tool_call"] for ev in llm.stream_chat(
                    {"base_url": fake.base_url, "api_key": "k", "model": "m"},
                    [{"role": "user", "content": "x"}], None, threading.Event()) if ev["type"] == "tool_call"]
                self.assertEqual(len(calls), 1)
                ids.append(calls[0]["id"])
        finally:
            fake.close()
        for i in ids:
            self.assertRegex(i, r"^call_[0-9a-f]{8}$")
        self.assertNotEqual(ids[0], ids[1])

    def test_default_request_timeout(self):
        """CR-05：DEFAULT_REQUEST_TIMEOUT == 300，stream_chat 用它。"""
        self.assertEqual(llm.DEFAULT_REQUEST_TIMEOUT, 300)
        captured: dict = {}

        class Resp:
            def __iter__(self):
                return iter([b"data: [DONE]\n\n"])

            def close(self):
                pass

        original = llm.urllib.request.urlopen

        def fake_urlopen(req, timeout=None):
            captured["timeout"] = timeout
            return Resp()

        llm.urllib.request.urlopen = fake_urlopen
        try:
            list(llm.stream_chat({"base_url": "https://x.test/v1", "api_key": "k"},
                                 [{"role": "user", "content": "x"}], None, threading.Event()))
        finally:
            llm.urllib.request.urlopen = original
        self.assertEqual(captured["timeout"], 300)


# ---------------------------------------------------------------- CR-01 / 15 / 16
class EntryPointFixTest(unittest.TestCase):
    def test_non_loopback_host_refused(self):
        """CR-01：非回环 host 拒绝启动；回环放行。"""
        self.assertTrue(web_server._is_loopback("127.0.0.1"))
        self.assertTrue(web_server._is_loopback("localhost"))
        self.assertTrue(web_server._is_loopback("::1"))
        self.assertFalse(web_server._is_loopback("0.0.0.0"))
        self.assertFalse(web_server._is_loopback("192.168.1.5"))
        with self.assertRaises(SystemExit) as cm:
            web_server.serve("0.0.0.0")
        self.assertIn("refusing", str(cm.exception))

    def test_missing_arg_value_is_clean_exit(self):
        """CR-15：缺值参数 → SystemExit 友好消息，不是 IndexError。"""
        with self.assertRaises(SystemExit) as cm:
            cli.main(["--cwd"])
        self.assertIn("missing value", str(cm.exception))
        with self.assertRaises(SystemExit) as cm2:
            web_server.main(["--port"])
        self.assertIn("missing value", str(cm2.exception))

    def test_model_config_tolerates_bad_env(self):
        """CR-16：非法 LLM_TEMPERATURE / LLM_MAX_TOKENS 回退 None，不崩。"""
        with mock.patch.dict(os.environ, {"LLM_TEMPERATURE": "abc", "LLM_MAX_TOKENS": "xyz",
                                          "OPENAI_API_KEY": "k"}):
            cfg = model_config()
        self.assertIsNone(cfg["temperature"])
        self.assertIsNone(cfg["max_tokens"])
        self.assertEqual(cfg["api_key"], "k")

    def test_model_config_parses_valid_env(self):
        with mock.patch.dict(os.environ, {"LLM_TEMPERATURE": "0.7", "LLM_MAX_TOKENS": "512"}):
            cfg = model_config()
        self.assertEqual(cfg["temperature"], 0.7)
        self.assertEqual(cfg["max_tokens"], 512)


# ---------------------------------------------------------------- CR-11
class GroupStartFixTest(unittest.TestCase):
    def test_start_dedupes_mentions(self):
        """CR-11：start(mentions=[A,A]) 只跑一次 A。"""
        base = tempfile.mkdtemp()
        try:
            gs = groups_mod.GroupSession(base, "g_12345678", "g", "/tmp", ["b_aaaaaaaa"], created=1.0)
            seen: list[str] = []

            def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
                seen.append(bot["id"])
                return ""

            gs._run_bot = fake_run_bot  # type: ignore[method-assign]
            self.assertTrue(gs.start("hi", ["b_aaaaaaaa", "b_aaaaaaaa"], {},
                                     [{"id": "b_aaaaaaaa", "name": "A"}]))
            deadline = time.time() + 5
            while time.time() < deadline and gs.is_running():
                time.sleep(0.01)
            self.assertEqual(seen, ["b_aaaaaaaa"])
        finally:
            import shutil
            shutil.rmtree(base, ignore_errors=True)


# ---------------------------------------------------------------- CR-08
class CompressFixTest(unittest.TestCase):
    def test_fallback_truncate_levels_not_empty(self):
        """CR-08：单条超大消息走 _truncate_largest 兜底时 levels 不为空。"""
        a = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": "k", "model": "m"})
        a.context_window = 8192
        a.messages.append({"role": "user", "content": "hi"})
        a.messages.append({"role": "assistant", "content": "x" * 30000})  # ~7500 tokens，单条超窗
        ev = a._compress_context()
        self.assertIsNotNone(ev)
        self.assertNotEqual(ev["levels"], [], "兜底截断后 levels 不应为空")
        self.assertIn(1, ev["levels"])
        self.assertLess(ev["after_tokens"], ev["before_tokens"])


# ---------------------------------------------------------------- CR-10
class SkillExtractFixTest(unittest.TestCase):
    def test_safe_extract_counts_actual_bytes(self):
        """CR-10：解压按实际字节累计，超 MAX_FILE_SIZE 即拒（不只看头部声明）。"""
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("demo/f.txt", "y" * 200)
        zf = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
        dest = tempfile.mkdtemp()
        try:
            with mock.patch.object(skills_mod, "MAX_FILE_SIZE", 100):
                with self.assertRaises(skills_mod.SkillError) as cm:
                    skills_mod._safe_extract(zf, dest)
                self.assertEqual(cm.exception.code, "too_large")
        finally:
            import shutil
            shutil.rmtree(dest, ignore_errors=True)


# ---------------------------------------------------------------- CR-17 / 18 / 27
class PickerFixTest(unittest.TestCase):
    def test_missing_picker_script_is_runtimeerror(self):
        """CR-17：pick_folder.ps1 缺失 → RuntimeError（不是 OSError）。"""
        with mock.patch.object(web, "WEB_DIR", tempfile.mkdtemp()):
            with self.assertRaises(RuntimeError):
                web._windows_picker_script()

    def test_picker_timeout_treated_as_cancel(self):
        """CR-18：subprocess.TimeoutExpired → 返回 ""（释放 pick lock）。"""

        def fake_run(*a, **kw):
            raise subprocess.TimeoutExpired(a[0] if a else "x", kw.get("timeout", 0))

        with mock.patch("mini_agent.web.subprocess.run", fake_run), \
             mock.patch("mini_agent.web.sys.platform", "darwin"):
            self.assertEqual(web._pick_folder(), "")

    def test_linux_picker_fallback_no_chooser(self):
        """CR-27：Linux 分支无 zenity/kdialog → RuntimeError 提示。"""
        with mock.patch("mini_agent.web.sys.platform", "linux"), \
             mock.patch("mini_agent.web.os.name", "posix"), \
             mock.patch("mini_agent.web.shutil.which", return_value=None):
            with self.assertRaises(RuntimeError) as cm:
                web._pick_folder()
            self.assertIn("no folder chooser", str(cm.exception))

    def test_linux_picker_zenity_path(self):
        """CR-27：zenity 分支正常返回路径、取消返回空。"""
        done = subprocess.CompletedProcess(["zenity"], 0, "/picked/\n", "")
        with mock.patch("mini_agent.web.sys.platform", "linux"), \
             mock.patch("mini_agent.web.os.name", "posix"), \
             mock.patch("mini_agent.web.shutil.which", return_value="/usr/bin/zenity"), \
             mock.patch("mini_agent.web.subprocess.run", return_value=done):
            self.assertEqual(web._pick_folder(), "/picked/")


# ---------------------------------------------------------------- CR-13 (_body)
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _raw_post(port: int, content_length: str) -> str:
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    req = (f"POST /api/settings HTTP/1.1\r\n"
           f"Host: 127.0.0.1:{port}\r\n"
           f"X-Mini-Agent: 1\r\n"
           f"Content-Type: application/json\r\n"
           f"Content-Length: {content_length}\r\n"
           f"Connection: close\r\n\r\n")
    s.sendall(req.encode())
    data = b""
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        data += chunk
    s.close()
    return data.decode("utf-8", "replace")


class BodyValidationTest(unittest.TestCase):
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

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        with web._sessions_lock:
            web._sessions.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        self.tmp.cleanup()

    def test_non_numeric_content_length_is_400(self):
        """CR-13：非数字 Content-Length → 400 JSON。"""
        resp = _raw_post(self.port, "abc")
        self.assertIn("400", resp.split("\r\n")[0])
        self.assertIn("invalid Content-Length", resp)

    def test_oversized_content_length_is_413(self):
        """CR-13：Content-Length > 16MB → 413，不读 body。"""
        resp = _raw_post(self.port, str(web.MAX_BODY_BYTES + 1))
        self.assertIn("413", resp.split("\r\n")[0])
        self.assertIn("too large", resp)


if __name__ == "__main__":
    unittest.main(verbosity=2)
