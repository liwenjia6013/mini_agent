"""Secrets 密钥库用例（存储 / HTTP / bash 注入 / list_secrets 工具 / 前端静态）。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_secrets.py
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

from mini_agent import jobs, secrets, tools, web, web_server  # noqa: E402
from mini_agent import ToolContext  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

INDEX_HTML = os.path.join(ROOT, "mini_agent", "web", "index.html")
APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")


def _answer(text):
    return [_delta({"content": text}), _delta({}, "stop")]


# ---------------------------------------------------------------- SecretsStore
class SecretsStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_set_list_meta_get_env(self):
        store = secrets.SecretsStore(self.tmp)
        store.set("FOO", "bar123", "说明")
        meta = store.list_meta()
        self.assertEqual(len(meta), 1)
        self.assertEqual(meta[0]["name"], "FOO")
        self.assertEqual(meta[0]["description"], "说明")
        self.assertTrue(meta[0]["hasValue"])
        self.assertNotIn("value", meta[0], "list_meta 不得含 value")
        self.assertEqual(store.get_env(), {"MINI_AGENT_SECRET_FOO": "bar123"})

    def test_empty_value_keeps_old_and_new_requires_value(self):
        store = secrets.SecretsStore(self.tmp)
        store.set("FOO", "bar")
        entry, err = store.set("FOO", "", "改说明")  # 空 value 保留旧值
        self.assertIsNone(err)
        self.assertEqual(store.get_env()["MINI_AGENT_SECRET_FOO"], "bar")
        # 新 name 缺 value
        entry, err = store.set("BAR", "")
        self.assertIsNone(entry)
        self.assertIsNotNone(err)

    def test_delete(self):
        store = secrets.SecretsStore(self.tmp)
        store.set("FOO", "bar")
        self.assertTrue(store.delete("FOO"))
        self.assertFalse(store.delete("FOO"))

    def test_bad_json_tolerant(self):
        store = secrets.SecretsStore(self.tmp)
        os.makedirs(os.path.dirname(store.path), exist_ok=True)
        with open(store.path, "w") as fh:
            fh.write("{bad")
        self.assertEqual(store.list_meta(), [])
        self.assertEqual(store.get_env(), {})

    def test_validate_name(self):
        self.assertTrue(secrets.validate_name("FOO"))
        self.assertTrue(secrets.validate_name("FOO_BAR2"))
        self.assertFalse(secrets.validate_name("foo"))       # 小写
        self.assertFalse(secrets.validate_name("1FOO"))      # 数字开头
        self.assertFalse(secrets.validate_name("FOO BAR"))   # 空格
        self.assertFalse(secrets.validate_name(""))
        self.assertFalse(secrets.validate_name("A" * 65))    # 超 64

    @unittest.skipIf(os.name == "nt", "Windows 无 mode 位")
    def test_file_0600(self):
        store = secrets.SecretsStore(self.tmp)
        store.set("FOO", "bar")
        self.assertEqual(os.stat(store.path).st_mode & 0o777, 0o600)

    def test_persistence_across_instances(self):
        secrets.SecretsStore(self.tmp).set("FOO", "bar")
        self.assertEqual(secrets.SecretsStore(self.tmp).get_env(), {"MINI_AGENT_SECRET_FOO": "bar"})


# ---------------------------------------------------------------- bash 注入
class BashInjectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        secrets.set_base_dir(self.tmp)

    def tearDown(self):
        secrets.set_base_dir(os.path.expanduser("~/.mini_agent"))
        for j in jobs.list_jobs():
            if j["status"] == "running":
                jobs.kill_job(j["id"])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_bash_foreground_injects_secret(self):
        secrets.current_store().set("FOO", "bar123")
        ctx = ToolContext(cwd=self.tmp, abort=threading.Event())
        res = tools._bash({"command": "echo $MINI_AGENT_SECRET_FOO"}, ctx)
        self.assertFalse(res.get("isError"))
        self.assertIn("bar123", res["content"])

    def test_background_bash_injects_secret(self):
        secrets.current_store().set("FOO", "bar123")
        ctx = ToolContext(cwd=self.tmp, abort=threading.Event())
        res = tools._bash({"command": "echo $MINI_AGENT_SECRET_FOO; sleep 1", "background": True}, ctx)
        self.assertNotIn("isError", res)
        jid = res["details"]["jobId"]
        out = jobs.job_output(jid, wait=5)
        self.assertIn("bar123", out["output"])


# ---------------------------------------------------------------- list_secrets 工具
class ListSecretsToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = secrets._base_dir
        secrets.set_base_dir(self.tmp)

    def tearDown(self):
        secrets.set_base_dir(self._orig)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_list_secrets_no_value(self):
        store = secrets.SecretsStore(self.tmp)
        store.set("FOO", "supersecret123", "说明")
        tool = secrets.build_secret_tools(store)[0]
        self.assertEqual(tool["name"], "list_secrets")
        res = tool["execute"]({}, None)
        self.assertNotIn("isError", res)
        self.assertNotIn("supersecret123", res["content"], "不得泄漏 value")
        data = json.loads(res["content"])
        self.assertEqual(data, [{"name": "FOO", "description": "说明"}])

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        self.assertNotIn("list_secrets", TOOL_NAMES)


# ---------------------------------------------------------------- HTTP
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


def _get_raw(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
        return resp.status, resp.read().decode()


class SecretsHttpTest(unittest.TestCase):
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

    def test_get_no_value_and_post(self):
        # 保存
        status, body = _post(self.port, "/api/secrets", {"name": "FOO", "value": "supersecret123", "description": "说明"})
        self.assertEqual(status, 200, body)
        self.assertNotIn("supersecret123", json.dumps(body))  # 响应不含 value
        # GET 响应文本里没有值
        status, raw = _get_raw(self.port, "/api/secrets")
        self.assertEqual(status, 200)
        self.assertNotIn("supersecret123", raw)
        self.assertIn("FOO", raw)

    def test_post_validation(self):
        status, body = _post(self.port, "/api/secrets", {"name": "foo", "value": "x"})  # 小写坏名字
        self.assertEqual(status, 400)
        status, body = _post(self.port, "/api/secrets", {"name": "FOO", "value": ""})  # 新 name 缺 value
        self.assertEqual(status, 400)

    def test_delete_and_404(self):
        _post(self.port, "/api/secrets", {"name": "FOO", "value": "x"})
        status, body = _post(self.port, "/api/secrets/delete", {"name": "FOO"})
        self.assertEqual(status, 200)
        status, body = _post(self.port, "/api/secrets/delete", {"name": "FOO"})
        self.assertEqual(status, 404)


# ---------------------------------------------------------------- 挂载
class SecretsMountingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_settings = web.SETTINGS_PATH
        self._orig_sessions_dir = web.SESSIONS_DIR
        self._orig_base = secrets._base_dir
        web.SETTINGS_PATH = os.path.join(self.tmp, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp, "sessions")
        secrets.set_base_dir(self.tmp)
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
        secrets.set_base_dir(self._orig_base)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_main_session_has_list_secrets(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        self.assertIn("list_secrets", names)
        self.assertEqual(len(names), len(set(names)))

    def test_group_run_bot_has_list_secrets(self):
        from mini_agent import groups as groups_mod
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
        self.assertIn("list_secrets", names)


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_index_html_secret_fields(self):
        with open(INDEX_HTML, encoding="utf-8") as fh:
            src = fh.read()
        for i in ('id="secretList"', 'id="secretName"', 'id="secretValue"', 'id="secretDesc"',
                  'id="secretSave"', 'id="secretNote"'):
            self.assertIn(i, src)
        self.assertIn('type="password"', src)

    def test_app_js_secret_functions(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        for kw in ("loadSecrets", "saveSecret", "deleteSecret", "renderSecrets"):
            self.assertIn(kw, src, kw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
