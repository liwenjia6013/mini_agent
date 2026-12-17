"""记忆系统（bot_remember / bot_recall / bot_forget）用例。

覆盖：Memory 存储（scope 隔离/持久化/容错）、工具校验、挂载权限、always 注入、
Session.start 刷新。无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_memory.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from mini_agent import groups as groups_mod, memory as memory_mod, web  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402

Memory = memory_mod.Memory


# ---------------------------------------------------------------- Memory 存储
class MemoryStorageTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_remember_recall_forget(self):
        mem = Memory(self.base)
        mem.remember("own", "main", "用户喜欢蓝色", topic="偏好")
        mem.remember("own", "main", "用户在东京")
        # 子串 + 大小写不敏感
        self.assertEqual(len(mem.recall("蓝色", [("own", "main")])), 1)
        self.assertEqual(len(mem.recall("BLUE", [("own", "main")])), 0)  # 中文字符无大小写，验证无匹配
        self.assertEqual(len(mem.recall("东京", [("own", "main")])), 1)
        # topic 也参与匹配
        self.assertEqual(len(mem.recall("偏好", [("own", "main")])), 1)
        # 空 query 全量
        self.assertEqual(len(mem.recall("", [("own", "main")])), 2)
        # forget by id
        eid = mem.recall("蓝色", [("own", "main")])[0]["id"]
        self.assertTrue(mem.forget([("own", "main")], id=eid))
        self.assertEqual(len(mem.recall("", [("own", "main")])), 1)
        # forget by text 精确
        self.assertTrue(mem.forget([("own", "main")], text="用户在东京"))
        self.assertEqual(len(mem.recall("", [("own", "main")])), 0)
        # 删不到 → False
        self.assertFalse(mem.forget([("own", "main")], text="不存在"))

    def test_block_only_always(self):
        mem = Memory(self.base)
        mem.remember("own", "main", "总是记住", always=True)
        mem.remember("own", "main", "普通条目", always=False)
        block = mem.block([("own", "main"), ("team", "")])
        self.assertIn("# Memory", block)
        self.assertIn("总是记住", block)
        self.assertNotIn("普通条目", block)
        # 无 always → 空
        self.assertEqual(mem.block([("team", "")]), "")

    def test_scopes_and_isolation(self):
        mem = Memory(self.base)
        mem.remember("own", "b_aaaaaaaa", "甲的私有记忆")
        mem.remember("own", "b_bbbbbbbb", "乙的私有记忆")
        mem.remember("group", "g_12345678", "群共享记忆")
        mem.remember("team", "", "团队共享记忆")
        # own 隔离：A 的 pairs 看不到 B 的 own
        self.assertEqual(len(mem.recall("", [("own", "b_aaaaaaaa")])), 1)
        self.assertIn("甲", mem.recall("", [("own", "b_aaaaaaaa")])[0]["text"])
        # group 按 gid
        self.assertEqual(len(mem.recall("", [("group", "g_12345678")])), 1)
        # team key ""
        self.assertEqual(len(mem.recall("", [("team", "")])), 1)

    def test_entry_fields(self):
        mem = Memory(self.base)
        e = mem.remember("own", "main", "文本", topic="主题", always=True, by="main")
        for k in ("id", "scope", "key", "text", "topic", "always", "created", "by"):
            self.assertIn(k, e)

    def test_persistence_across_instances(self):
        Memory(self.base).remember("own", "main", "持久化")
        self.assertEqual(len(Memory(self.base).recall("", [("own", "main")])), 1)

    def test_corrupted_json_tolerant(self):
        mem = Memory(self.base)
        os.makedirs(os.path.dirname(mem.path), exist_ok=True)
        with open(mem.path, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        self.assertEqual(mem.recall(), [])
        # 非 dict / 非 list 也容错
        with open(mem.path, "w", encoding="utf-8") as fh:
            fh.write('"just a string"')
        self.assertEqual(mem.recall(), [])

    def test_concurrent_remember_no_loss(self):
        mem = Memory(self.base)
        threads = [threading.Thread(target=lambda i=i: mem.remember("own", "main", f"条目{i}")) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(mem.recall("条目", [("own", "main")])), 20)


# ---------------------------------------------------------------- 工具校验
class MemoryToolsTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _main_tools(self):
        mem = Memory(self.base)
        return {t["name"]: t for t in memory_mod.build_memory_tools(mem, "main", None, {"own", "team"})}

    def _bot_tools(self):
        mem = Memory(self.base)
        return {t["name"]: t for t in memory_mod.build_memory_tools(mem, "b_aaaaaaaa", "g_12345678", {"own", "group", "team"})}

    def test_remember_scope_validation(self):
        tools = self._main_tools()
        res = tools["bot_remember"]["execute"]({"text": ""}, None)
        self.assertTrue(res["isError"])
        res = tools["bot_remember"]["execute"]({"text": "x", "scope": "bogus"}, None)
        self.assertTrue(res["isError"])
        # 主 agent 用 group → isError
        res = tools["bot_remember"]["execute"]({"text": "x", "scope": "group"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("该作用域不可用", res["content"])
        # 主 agent 默认 own 成功
        res = tools["bot_remember"]["execute"]({"text": "x"}, None)
        self.assertNotIn("isError", res)
        # group bot 用 group 正常
        bot_tools = self._bot_tools()
        res = bot_tools["bot_remember"]["execute"]({"text": "x", "scope": "group"}, None)
        self.assertNotIn("isError", res)
        self.assertEqual(json.loads(res["content"])["scope"], "group")

    def test_remember_default_scope_and_always(self):
        tools = self._main_tools()
        res = tools["bot_remember"]["execute"]({"text": "x"}, None)
        self.assertEqual(json.loads(res["content"])["scope"], "own")
        res = tools["bot_remember"]["execute"]({"text": "y", "always": True}, None)
        self.assertTrue(json.loads(res["content"])["always"])

    def test_forget_permission_and_scope(self):
        tools = self._main_tools()
        res = tools["bot_remember"]["execute"]({"text": "我的记忆"}, None)
        eid = json.loads(res["content"])["id"]
        # 主 agent 只能删 own/team，不能删 group（无 group 权限）
        res = tools["bot_forget"]["execute"]({"text": "我的记忆"}, None)
        self.assertNotIn("isError", res)
        # 空 id/text
        res = tools["bot_forget"]["execute"]({}, None)
        self.assertTrue(res["isError"])
        # 删不存在的
        res = tools["bot_forget"]["execute"]({"text": "不存在"}, None)
        self.assertTrue(res["isError"])


# ---------------------------------------------------------------- 挂载 / 权限
class MemoryMountingTest(unittest.TestCase):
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

    def test_main_session_has_memory_tools_unique(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        for n in ("bot_remember", "bot_recall", "bot_forget"):
            self.assertIn(n, names)
        self.assertEqual(len(names), len(set(names)))

    def test_group_run_bot_mounts_memory_tools(self):
        from test_mini_agent import FakeLLM, _delta
        gs = groups_mod.GroupSession(self.tmp, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)
        bot = {"id": "b_aaaaaaaa", "name": "甲", "role": "", "system_prompt": "", "skills": []}
        fake = FakeLLM([[_delta({"content": "ok"}), _delta({}, "stop")]])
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
        for n in ("bot_remember", "bot_recall", "bot_forget", "read", "delegate_work", "group_goal"):
            self.assertIn(n, names)

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        for n in ("bot_remember", "bot_recall", "bot_forget"):
            self.assertNotIn(n, TOOL_NAMES)


# ---------------------------------------------------------------- always 注入
class AlwaysInjectionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_settings = web.SETTINGS_PATH
        web.SETTINGS_PATH = os.path.join(self.tmp, "settings.json")

    def tearDown(self):
        web.SETTINGS_PATH = self._orig_settings
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_effective_prompt_with_always_memory(self):
        Memory(self.tmp).remember("own", "main", "记住这个", always=True)
        prompt = web._effective_prompt("BASE")
        self.assertIn("# Memory", prompt)
        self.assertIn("记住这个", prompt)

    def test_effective_prompt_no_memory_unchanged(self):
        self.assertEqual(web._effective_prompt("BASE"), "BASE")

    def test_build_member_messages_memory_block(self):
        bot = {"id": "b_aaaaaaaa", "name": "甲", "role": "", "system_prompt": ""}
        names = {"b_aaaaaaaa": "甲"}
        msgs = groups_mod.build_member_messages(bot, names, [], memory_block_text="# Memory\n- x\n")
        self.assertIn("# Memory", msgs[0]["content"])
        # 无 block 时 system 只含 persona + 前言
        msgs2 = groups_mod.build_member_messages(bot, names, [])
        self.assertNotIn("# Memory", msgs2[0]["content"])

    def test_session_start_refreshes_prompt(self):
        Memory(self.tmp).remember("own", "main", "第一条", always=True)
        session = web._new_session(self.tmp)
        self.assertIn("第一条", session.agent.messages[0]["content"])
        # 新增 always 记忆
        Memory(self.tmp).remember("own", "main", "第二条", always=True)
        # mock run 为空迭代，避免真跑模型；start 同步刷新 prompt
        session.agent.run = lambda prompt: iter([])
        self.assertTrue(session.start("hi"))
        self.assertIn("第二条", session.agent.messages[0]["content"])
        deadline = time.time() + 5
        while time.time() < deadline and session.is_running():
            time.sleep(0.01)


if __name__ == "__main__":
    unittest.main(verbosity=2)
