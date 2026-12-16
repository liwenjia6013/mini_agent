"""每个 bot 选择自己的 skill（per-bot skills）用例。

覆盖：skills 存取/校验、skill_block_for 按名注入、create_skill_tool allowed 限制、
_run_bot 注入与工具过滤、manage_tools skills、web /api/bots 校验。无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_per_bot_skills.py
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
sys.path.insert(0, os.path.dirname(TESTS))
sys.path.insert(0, TESTS)

from mini_agent import ToolContext, groups as groups_mod, manage_tools, skills as skills_mod, web, web_server  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402


def _ctx(cwd="/w"):
    return ToolContext(cwd=cwd, abort=threading.Event())


def _install_skill(skills_dir: str, name: str, description: str = "demo desc"):
    root = os.path.join(skills_dir, name)
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "SKILL.md"), "w", encoding="utf-8") as fh:
        fh.write(f"---\nname: {name}\ndescription: {description}\n---\nbody\n")


def _answer(text: str) -> list[dict]:
    return [_delta({"content": text}), _delta({}, "stop")]


# ---------------------------------------------------------------- 存取与校验
class BotSkillsStorageTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_create_with_skills_deduped(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "Alice", "skills": ["pdf", "code", "pdf"]})
        self.assertEqual(bot["skills"], ["pdf", "code"])

    def test_create_default_skills_empty(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "Alice"})
        self.assertEqual(bot["skills"], [])

    def test_update_keeps_skills_without_field(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "Alice", "skills": ["pdf"]})
        bot2, _ = groups_mod.upsert_bot(self.base, {"id": bot["id"], "name": "Alicia"})
        self.assertEqual(bot2["skills"], ["pdf"], "更新不带 skills 应保留原值")

    def test_update_clears_skills_with_empty(self):
        bot, _ = groups_mod.upsert_bot(self.base, {"name": "Alice", "skills": ["pdf"]})
        bot2, _ = groups_mod.upsert_bot(self.base, {"id": bot["id"], "name": "Alicia", "skills": []})
        self.assertEqual(bot2["skills"], [], "带 [] 应清空")

    def test_old_bots_json_without_skills_field(self):
        with open(os.path.join(self.base, "bots.json"), "w", encoding="utf-8") as fh:
            json.dump({"bots": [{"id": "b_12345678", "name": "Old", "role": "", "color": "blue", "created": 1.0}]}, fh)
        bots = groups_mod.load_bots(self.base)
        self.assertEqual(bots[0].get("skills") or [], [], "旧 bots.json 无 skills 字段应视为空")


# ---------------------------------------------------------------- 注入与工具
class SkillBlockAndToolTest(unittest.TestCase):
    def setUp(self):
        self.skills_dir = tempfile.mkdtemp()
        self.state_path = os.path.join(os.path.dirname(self.skills_dir), "skills-state.json")

    def tearDown(self):
        shutil.rmtree(os.path.dirname(self.skills_dir), ignore_errors=True)

    def test_skill_block_for_only_named(self):
        _install_skill(self.skills_dir, "pdf", "PDF 工具")
        _install_skill(self.skills_dir, "code", "代码工具")
        block = skills_mod.skill_block_for(["pdf"], self.skills_dir, self.state_path)
        self.assertIn("## pdf", block)
        self.assertIn("PDF 工具", block)
        self.assertNotIn("## code", block)

    def test_skill_block_for_empty_or_unknown(self):
        _install_skill(self.skills_dir, "pdf")
        self.assertEqual(skills_mod.skill_block_for([], self.skills_dir, self.state_path), "")
        self.assertEqual(skills_mod.skill_block_for(["nope"], self.skills_dir, self.state_path), "")

    def test_skill_block_for_ignores_global_disabled(self):
        _install_skill(self.skills_dir, "pdf", "PDF 工具")
        skills_mod.set_enabled("pdf", False, self.skills_dir, self.state_path)  # 全局停用
        block = skills_mod.skill_block_for(["pdf"], self.skills_dir, self.state_path)
        self.assertIn("## pdf", block, "bot 选中的 skill 不受全局 enabled 影响")

    def test_create_skill_tool_allowed_restriction(self):
        _install_skill(self.skills_dir, "pdf")
        _install_skill(self.skills_dir, "code")
        tool = skills_mod.create_skill_tool(self.skills_dir, allowed=["pdf"])
        self.assertNotIn("isError", tool["execute"]({"name": "pdf"}, None))
        res = tool["execute"]({"name": "code"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("不在你的可用 skill 里", res["content"])

    def test_create_skill_tool_no_allowed_keeps_behavior(self):
        _install_skill(self.skills_dir, "code")
        tool = skills_mod.create_skill_tool(self.skills_dir)  # allowed=None
        self.assertNotIn("isError", tool["execute"]({"name": "code"}, None))


# ---------------------------------------------------------------- _run_bot 注入
class RunBotInjectionTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.skills_dir = os.path.join(self.base, "skills")
        _install_skill(self.skills_dir, "pdf", "PDF 工具")
        _install_skill(self.skills_dir, "code", "代码工具")

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _run(self, bot_skills, run_context_tools=None):
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)
        bot = {"id": "b_aaaaaaaa", "name": "Alice", "role": "", "system_prompt": "", "skills": bot_skills}
        fake = FakeLLM([_answer("ok")])
        if run_context_tools is None:
            run_context_tools = [{"name": "read", "description": "", "parameters": {}, "execute": lambda a, c: {}}]
        run_context = {
            "model": {"base_url": fake.base_url, "api_key": "k", "model": "m"},
            "tools": run_context_tools,
            "max_turns": 5, "context_window": 65536, "summarize": False,
        }
        try:
            gs._run_bot(bot, {"b_aaaaaaaa": "Alice"}, [], "hi", run_context)
            return gs._current_agent, run_context
        finally:
            fake.close()

    def test_bot_with_skills_injects_block_and_restricted_tool(self):
        agent, _ = self._run(["pdf"])
        self.assertIsNotNone(agent)
        sys_msg = agent.messages[0]["content"]
        self.assertIn("## pdf", sys_msg)
        self.assertIn("PDF 工具", sys_msg)
        self.assertNotIn("## code", sys_msg)
        skill_tools = [t for t in agent.tools if t["name"] == "skill"]
        self.assertEqual(len(skill_tools), 1)
        self.assertTrue(skill_tools[0]["execute"]({"name": "code"}, None)["isError"])
        self.assertNotIn("isError", skill_tools[0]["execute"]({"name": "pdf"}, None))

    def test_bot_without_skills_no_block_no_tool(self):
        agent, _ = self._run([])
        self.assertNotIn("Available skills", agent.messages[0]["content"])
        self.assertEqual([t for t in agent.tools if t["name"] == "skill"], [])

    def test_global_skill_tool_filtered_and_run_context_not_mutated(self):
        global_skill = skills_mod.create_skill_tool(self.skills_dir)  # 全局（不受限）
        tools = [{"name": "read", "description": "", "parameters": {}, "execute": lambda a, c: {}}, global_skill]
        agent, run_context = self._run(["pdf"], run_context_tools=tools)
        skill_tools = [t for t in agent.tools if t["name"] == "skill"]
        self.assertEqual(len(skill_tools), 1)
        self.assertIsNot(skill_tools[0], global_skill, "应替换成受限工具，而非复用全局工具")
        self.assertTrue(skill_tools[0]["execute"]({"name": "code"}, None)["isError"])
        # run_context["tools"] 原列表未被修改，全局工具仍在
        self.assertIn(global_skill, run_context["tools"])


# ---------------------------------------------------------------- manage_tools skills
class ManageToolsSkillsTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        _install_skill(os.path.join(self.base, "skills"), "pdf", "PDF 工具")

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _tools(self):
        return {t["name"]: t for t in manage_tools.build_manage_tools(self.base)}

    def test_create_bot_with_skills_and_list_bots_summary(self):
        tools = self._tools()
        res = tools["create_bot"]["execute"]({"name": "Alice", "skills": ["pdf"]}, _ctx())
        self.assertNotIn("isError", res)
        self.assertEqual(json.loads(res["content"])["skills"], ["pdf"])
        data = json.loads(tools["list_bots"]["execute"]({}, _ctx())["content"])
        self.assertEqual(data[0]["skills"], ["pdf"])

    def test_create_bot_unknown_skill_is_error(self):
        tools = self._tools()
        res = tools["create_bot"]["execute"]({"name": "Alice", "skills": ["nope"]}, _ctx())
        self.assertTrue(res["isError"])
        self.assertIn("未知 skill", res["content"])


# ---------------------------------------------------------------- web /api/bots 校验
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _post(port: int, path: str, payload: dict, header: bool = True) -> tuple[int, dict]:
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


def _get(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
        return json.loads(resp.read())


class BotSkillsWebTest(unittest.TestCase):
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

    def _install_skill(self, name):
        _install_skill(os.path.join(self.tmp.name, "skills"), name)

    def test_unknown_skill_400(self):
        status, body = _post(self.port, "/api/bots", {"name": "Alice", "skills": ["nope"]})
        self.assertEqual((status, body["code"]), (400, "bad_skills"))

    def test_non_array_400(self):
        status, body = _post(self.port, "/api/bots", {"name": "Alice", "skills": "x"})
        self.assertEqual((status, body["code"]), (400, "bad_skills"))

    def test_non_string_element_400(self):
        status, body = _post(self.port, "/api/bots", {"name": "Alice", "skills": [123]})
        self.assertEqual((status, body["code"]), (400, "bad_skills"))

    def test_valid_skills_roundtrip(self):
        self._install_skill("pdf")
        status, body = _post(self.port, "/api/bots", {"name": "Alice", "skills": ["pdf", "pdf"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["bot"]["skills"], ["pdf"], "应去重保序")
        bots = _get(self.port, "/api/bots")
        self.assertEqual(bots["bots"][0]["skills"], ["pdf"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
