"""主 agent 管理工具（list_bots / create_bot / list_groups / create_group）用例。

无 API key：直接调工具 execute 或检查 web 层工具面。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_manage_tools.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))

from mini_agent import ToolContext, groups as groups_mod, manage_tools, web  # noqa: E402

MANAGE = manage_tools.MANAGE_TOOL_NAMES


def _ctx(cwd="/w"):
    return ToolContext(cwd=cwd, abort=threading.Event())


def _tools(base_dir, group_synced=None):
    return {t["name"]: t for t in manage_tools.build_manage_tools(base_dir, group_synced)}


class ManageToolsUnitTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_four_tool_names_unique(self):
        names = [t["name"] for t in manage_tools.build_manage_tools(self.base)]
        self.assertEqual(names, ["list_bots", "create_bot", "list_groups", "create_group"])
        self.assertEqual(len(names), len(set(names)))

    def test_create_bot_writes_bots_json_and_fields(self):
        tools = _tools(self.base)
        res = tools["create_bot"]["execute"](
            {"name": "Alice", "role": "设计师", "system_prompt": "你是 Alice", "color": "blue"}, _ctx())
        self.assertNotIn("isError", res)
        bot = json.loads(res["content"])
        self.assertEqual(bot["name"], "Alice")
        self.assertEqual(bot["role"], "设计师")
        self.assertEqual(bot["color"], "blue")
        self.assertTrue(bot["id"].startswith("b_"))
        # 落盘 bots.json，system_prompt 生效
        saved = groups_mod.load_bots(self.base)
        self.assertEqual(saved[0]["name"], "Alice")
        self.assertEqual(saved[0]["system_prompt"], "你是 Alice")
        self.assertTrue(os.path.isfile(os.path.join(self.base, "bots.json")))

    def test_create_bot_duplicate_and_empty_name_is_error(self):
        tools = _tools(self.base)
        tools["create_bot"]["execute"]({"name": "Alice"}, _ctx())
        res = tools["create_bot"]["execute"]({"name": "Alice"}, _ctx())
        self.assertTrue(res["isError"])
        self.assertIn("已存在", res["content"])
        res = tools["create_bot"]["execute"]({"name": "  "}, _ctx())
        self.assertTrue(res["isError"])
        self.assertIn("失败", res["content"])
        # 不抛异常（返回 dict 而非 raise）
        res = tools["create_bot"]["execute"]({"name": "a b"}, _ctx())
        self.assertTrue(res["isError"])

    def test_list_bots_json(self):
        tools = _tools(self.base)
        tools["create_bot"]["execute"]({"name": "Alice"}, _ctx())
        data = json.loads(tools["list_bots"]["execute"]({}, _ctx())["content"])
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["name"], "Alice")
        self.assertIn("id", data[0])
        self.assertIn("color", data[0])

    def test_create_group_by_name_and_by_id(self):
        tools = _tools(self.base)
        tools["create_bot"]["execute"]({"name": "Alice"}, _ctx())
        tools["create_bot"]["execute"]({"name": "Bob"}, _ctx())
        bots = groups_mod.load_bots(self.base)
        by_name = {b["name"]: b["id"] for b in bots}

        # 用名字
        res = tools["create_group"]["execute"]({"name": "g1", "members": ["Alice", "Bob"]}, _ctx())
        self.assertNotIn("isError", res)
        g = json.loads(res["content"])
        self.assertEqual(g["name"], "g1")
        self.assertEqual([m["name"] for m in g["members"]], ["Alice", "Bob"])

        # 用 b_ id
        res = tools["create_group"]["execute"]({"name": "g2", "members": [by_name["Alice"]]}, _ctx())
        g2 = json.loads(res["content"])
        self.assertEqual([m["id"] for m in g2["members"]], [by_name["Alice"]])

    def test_create_group_cwd_and_synced_callback(self):
        synced = []
        tools = _tools(self.base, group_synced=lambda g: synced.append(g))
        tools["create_bot"]["execute"]({"name": "Alice"}, _ctx())
        res = tools["create_group"]["execute"]({"name": "g", "members": ["Alice"]}, _ctx(cwd="/my/workspace"))
        g = json.loads(res["content"])
        # 回调被调，且拿到的是同一个 group
        self.assertEqual(len(synced), 1)
        self.assertEqual(synced[0].id, g["id"])
        # cwd == ctx.cwd
        loaded = groups_mod.load_group(self.base, g["id"])
        self.assertEqual(loaded.cwd, "/my/workspace")

    def test_create_group_unknown_member_lists_available(self):
        tools = _tools(self.base)
        tools["create_bot"]["execute"]({"name": "Alice"}, _ctx())
        res = tools["create_group"]["execute"]({"name": "g", "members": ["Nobody"]}, _ctx())
        self.assertTrue(res["isError"])
        self.assertIn("找不到这些成员", res["content"])
        self.assertIn("Alice", res["content"], "应给出已有 bot 名单")

    def test_create_group_members_empty_or_non_array(self):
        tools = _tools(self.base)
        res = tools["create_group"]["execute"]({"name": "g", "members": []}, _ctx())
        self.assertTrue(res["isError"])
        res = tools["create_group"]["execute"]({"name": "g", "members": "Alice"}, _ctx())
        self.assertTrue(res["isError"])
        res = tools["create_group"]["execute"]({"name": "g"}, _ctx())
        self.assertTrue(res["isError"])

    def test_list_groups_json(self):
        tools = _tools(self.base)
        tools["create_bot"]["execute"]({"name": "Alice"}, _ctx())
        tools["create_group"]["execute"]({"name": "g1", "members": ["Alice"]}, _ctx())
        data = json.loads(tools["list_groups"]["execute"]({}, _ctx())["content"])
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["name"], "g1")
        self.assertEqual(data[0]["members"][0]["name"], "Alice")
        self.assertIn("created", data[0])


class SessionToolSurfaceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_settings = web.SETTINGS_PATH
        self._orig_sessions_dir = web.SESSIONS_DIR
        web.SETTINGS_PATH = os.path.join(self.tmp, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp, "sessions")
        web._disk_meta.clear()
        web._groups_meta.clear()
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
        web._groups_meta.clear()
        web.SETTINGS_PATH = self._orig_settings
        web.SESSIONS_DIR = self._orig_sessions_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_main_session_has_manage_tools_unique(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        for n in MANAGE:
            self.assertIn(n, names)
        self.assertEqual(len(names), len(set(names)), "工具名应唯一")

    def test_group_run_context_has_no_manage_tools(self):
        rc = web._group_run_context()
        names = [t["name"] for t in rc["tools"]]
        for n in MANAGE:
            self.assertNotIn(n, names, "群成员不应拿到管理工具")

    def test_rebuild_keeps_manage_tools_once(self):
        session = web._new_session(self.tmp)
        web._apply_settings()  # 走 _rebuild_agent_surface → _session_tools
        names = [t["name"] for t in session.agent.tools]
        for n in MANAGE:
            self.assertEqual(names.count(n), 1, n)
        web._apply_skills()  # 同样走 _rebuild_agent_surface
        names = [t["name"] for t in session.agent.tools]
        for n in MANAGE:
            self.assertEqual(names.count(n), 1, n)

    def test_create_group_tool_registers_live_group(self):
        """经 web 接线：create_group 成功后回调 _register_group，/api/groups 立即可见。"""
        tools = {t["name"]: t for t in web._manage_tools()}
        tools["create_bot"]["execute"]({"name": "Alice"}, _ctx(self.tmp))
        res = tools["create_group"]["execute"]({"name": "g", "members": ["Alice"]}, _ctx(self.tmp))
        self.assertNotIn("isError", res)
        gid = json.loads(res["content"])["id"]
        with web._groups_lock:
            self.assertIn(gid, web._groups)


if __name__ == "__main__":
    unittest.main(verbosity=2)
