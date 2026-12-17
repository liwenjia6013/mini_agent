"""每 bot 的 model / effort / work_dir 用例。

覆盖：存取/校验、_run_bot 覆盖与留空回退、llm reasoning_effort、manage_tools、前端静态。
无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_bot_config.py
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from mini_agent import ToolContext, groups as groups_mod, llm, manage_tools, web, web_server  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

INDEX_HTML = os.path.join(ROOT, "mini_agent", "web", "index.html")
APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")


def _ctx(cwd="/w"):
    return ToolContext(cwd=cwd, abort=threading.Event())


def _answer(text):
    return [_delta({"content": text}), _delta({}, "stop")]


# ---------------------------------------------------------------- 存取
class BotConfigStorageTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_create_with_config(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "甲", "model": "gpt-x", "effort": "high", "work_dir": "/w"})
        self.assertEqual(bot["model"], "gpt-x")
        self.assertEqual(bot["effort"], "high")
        self.assertEqual(bot["work_dir"], "/w")

    def test_create_default_empty(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "甲"})
        self.assertEqual(bot["model"], "")
        self.assertEqual(bot["effort"], "")
        self.assertEqual(bot["work_dir"], "")

    def test_old_bot_without_fields(self):
        with open(os.path.join(self.base, "bots.json"), "w", encoding="utf-8") as fh:
            json.dump({"bots": [{"id": "b_12345678", "name": "Old", "role": "", "color": "blue", "created": 1.0}]}, fh)
        bots = groups_mod.load_bots(self.base)
        self.assertEqual(bots[0].get("model") or "", "")
        self.assertEqual(bots[0].get("effort") or "", "")
        self.assertEqual(bots[0].get("work_dir") or "", "")

    def test_update_keeps_without_key_and_clears_with_empty(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "甲", "model": "gpt-x", "effort": "high", "work_dir": "/w"})
        # 不带 key → 保留
        bot2, _ = groups_mod.upsert_bot(self.base, {"id": bot["id"], "name": "甲改"})
        self.assertEqual(bot2["model"], "gpt-x")
        self.assertEqual(bot2["effort"], "high")
        self.assertEqual(bot2["work_dir"], "/w")
        # 带 "" → 回默认
        bot3, _ = groups_mod.upsert_bot(self.base, {"id": bot["id"], "name": "甲", "model": "", "effort": "", "work_dir": ""})
        self.assertEqual(bot3["model"], "")
        self.assertEqual(bot3["effort"], "")
        self.assertEqual(bot3["work_dir"], "")


# ---------------------------------------------------------------- 校验（web + manage_tools）
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(port, path, payload, header=True):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **({"X-Mini-Agent": "1"} if header else {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


class BotConfigWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        web.SETTINGS_PATH = os.path.join(self.tmp.name, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp.name, "sessions")
        web._disk_meta.clear()
        web._groups_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        self.port = _free_port()
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        web._disk_meta.clear()
        web._groups_meta.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        self.tmp.cleanup()

    def test_invalid_effort_400(self):
        status, body = _post(self.port, "/api/bots", {"name": "甲", "effort": "ultra"})
        self.assertEqual((status, body["code"]), (400, "bad_effort"))

    def test_effort_whitelist_ok(self):
        for e in ("", "low", "medium", "high"):
            status, body = _post(self.port, "/api/bots", {"name": f"甲{e or 'x'}", "effort": e})
            self.assertEqual(status, 200, e)

    def test_work_dir_not_dir_400(self):
        status, body = _post(self.port, "/api/bots", {"name": "甲", "work_dir": "/nonexistent-dir"})
        self.assertEqual((status, body["code"]), (400, "bad_work_dir"))

    def test_work_dir_valid_ok(self):
        wd = os.path.join(self.tmp.name, "wdir")
        os.makedirs(wd)
        status, body = _post(self.port, "/api/bots", {"name": "甲", "work_dir": wd})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bot"]["work_dir"], wd)


class ManageToolsConfigTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _tools(self):
        return {t["name"]: t for t in manage_tools.build_manage_tools(self.base)}

    def test_create_bot_with_config_and_list_summary(self):
        wd = tempfile.mkdtemp()
        tools = self._tools()
        res = tools["create_bot"]["execute"]({"name": "甲", "model": "gpt-x", "effort": "high", "work_dir": wd}, _ctx())
        self.assertNotIn("isError", res)
        bot = json.loads(res["content"])
        self.assertEqual(bot["model"], "gpt-x")
        self.assertEqual(bot["effort"], "high")
        self.assertEqual(bot["work_dir"], wd)
        data = json.loads(tools["list_bots"]["execute"]({}, _ctx())["content"])
        self.assertEqual(data[0]["model"], "gpt-x")
        self.assertEqual(data[0]["effort"], "high")
        self.assertEqual(data[0]["work_dir"], wd)

    def test_create_bot_invalid_effort_and_work_dir(self):
        tools = self._tools()
        res = tools["create_bot"]["execute"]({"name": "甲", "effort": "ultra"}, _ctx())
        self.assertTrue(res["isError"])
        self.assertIn("effort", res["content"])
        res = tools["create_bot"]["execute"]({"name": "甲", "work_dir": "/nonexistent"}, _ctx())
        self.assertTrue(res["isError"])
        self.assertIn("work_dir", res["content"])


# ---------------------------------------------------------------- _run_bot 覆盖
class RunBotOverrideTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_run_bot_uses_bot_overrides(self):
        wd = tempfile.mkdtemp()
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)
        bot = {"id": "b_aaaaaaaa", "name": "甲", "role": "", "system_prompt": "",
               "model": "gpt-x", "effort": "high", "work_dir": wd, "skills": []}
        fake = FakeLLM([_answer("ok")])
        run_context = {
            "model": {"base_url": fake.base_url, "api_key": "k", "model": "default-model"},
            "tools": [{"name": "read", "description": "", "parameters": {}, "execute": lambda a, c: {}}],
            "max_turns": 5, "context_window": 65536, "summarize": False,
        }
        try:
            gs._run_bot(bot, {"b_aaaaaaaa": "甲"}, [], "hi", run_context, [])
            agent = gs._current_agent
            self.assertEqual(agent.cwd, wd)
            body = fake.requests[0]["body"]
            self.assertEqual(body["model"], "gpt-x")
            self.assertEqual(body["reasoning_effort"], "high")
            # 共享 model dict 未被改
            self.assertEqual(run_context["model"]["model"], "default-model")
            self.assertNotIn("reasoning_effort", run_context["model"])
        finally:
            fake.close()

    def test_run_bot_empty_fields_unchanged(self):
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)
        bot = {"id": "b_aaaaaaaa", "name": "甲", "role": "", "system_prompt": "",
               "model": "", "effort": "", "work_dir": "", "skills": []}
        fake = FakeLLM([_answer("ok")])
        run_context = {
            "model": {"base_url": fake.base_url, "api_key": "k", "model": "default-model"},
            "tools": [{"name": "read", "description": "", "parameters": {}, "execute": lambda a, c: {}}],
            "max_turns": 5, "context_window": 65536, "summarize": False,
        }
        try:
            gs._run_bot(bot, {"b_aaaaaaaa": "甲"}, [], "hi", run_context, [])
            agent = gs._current_agent
            self.assertEqual(agent.cwd, "/w", "留空用 self.cwd")
            body = fake.requests[0]["body"]
            self.assertEqual(body["model"], "default-model", "留空用全局 model")
            self.assertNotIn("reasoning_effort", body, "留空不带 reasoning_effort")
        finally:
            fake.close()


# ---------------------------------------------------------------- llm body
class LlmReasoningEffortTest(unittest.TestCase):
    def _capture(self, config):
        captured = {}

        class Resp:
            def __iter__(self):
                return iter([b"data: [DONE]\n\n"])

            def close(self):
                pass

        original = llm.urllib.request.urlopen

        def fake_urlopen(req, timeout=None):
            captured["body"] = json.loads(req.data.decode())
            return Resp()

        llm.urllib.request.urlopen = fake_urlopen
        try:
            list(llm.stream_chat(config, [{"role": "user", "content": "x"}], None, threading.Event()))
        finally:
            llm.urllib.request.urlopen = original
        return captured["body"]

    def test_reasoning_effort_present_when_set(self):
        body = self._capture({"base_url": "https://x.test/v1", "api_key": "k", "reasoning_effort": "high"})
        self.assertEqual(body["reasoning_effort"], "high")

    def test_reasoning_effort_absent_when_not_set(self):
        body = self._capture({"base_url": "https://x.test/v1", "api_key": "k"})
        self.assertNotIn("reasoning_effort", body)


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_index_html_bot_config_fields(self):
        with open(INDEX_HTML, encoding="utf-8") as fh:
            src = fh.read()
        for i in ('id="botModel"', 'id="botEffort"', 'id="botWorkDir"'):
            self.assertIn(i, src)

    def test_app_js_echo_and_save(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        for kw in ("bot.model", "bot.effort", "bot.work_dir", '"botModel"', '"botEffort"', '"botWorkDir"'):
            self.assertIn(kw, src, kw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
