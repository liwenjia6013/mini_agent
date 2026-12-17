"""团队工作流②：delegate_work 工单链用例。

覆盖：工具校验/挂载/权限、works 状态恢复、工单调度（委派→执行→回报）、取消跳过、上限、
前端静态。无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_work_tools.py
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
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from mini_agent import ToolContext, groups as groups_mod, web  # noqa: E402
from mini_agent import work_tools as work_tools_mod  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")
APP_CSS = os.path.join(ROOT, "mini_agent", "web", "app.css")


def _answer(text):
    return [_delta({"content": text}), _delta({}, "stop")]


def _ctx(cwd="/w"):
    return ToolContext(cwd=cwd, abort=threading.Event())


def _gs(base, members=("b_aaaaaaaa", "b_bbbbbbbb")):
    return groups_mod.GroupSession(base, "g_12345678", "g", "/w", list(members), created=1.0)


def _work_tools(gs, bot, member_names):
    outbox = []
    tools = {t["name"]: t for t in gs._build_work_tools(bot, member_names, outbox)}
    return tools, outbox


# ---------------------------------------------------------------- 校验 / 工具语义
class WorkToolsValidationTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_delegate_validation(self):
        gs = _gs(self.base)
        bot_a = {"id": "b_aaaaaaaa", "name": "甲"}
        names = {"b_aaaaaaaa": "甲", "b_bbbbbbbb": "乙"}
        tools, _ = _work_tools(gs, bot_a, names)
        # 空 to / 空 goal
        res = tools["delegate_work"]["execute"]({"to": "", "goal": "x"}, None)
        self.assertTrue(res["isError"])
        res = tools["delegate_work"]["execute"]({"to": "乙", "goal": ""}, None)
        self.assertTrue(res["isError"])
        # 非成员
        res = tools["delegate_work"]["execute"]({"to": "丙", "goal": "x"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("找不到成员", res["content"])
        # 自己给自己
        res = tools["delegate_work"]["execute"]({"to": "甲", "goal": "x"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("自己", res["content"])

    def test_delegate_success(self):
        gs = _gs(self.base)
        bot_a = {"id": "b_aaaaaaaa", "name": "甲"}
        names = {"b_aaaaaaaa": "甲", "b_bbbbbbbb": "乙"}
        tools, outbox = _work_tools(gs, bot_a, names)
        res = tools["delegate_work"]["execute"]({"to": "乙", "goal": "写报告"}, None)
        self.assertNotIn("isError", res)
        data = json.loads(res["content"])
        self.assertEqual(data["id"], "W1")
        self.assertEqual(data["to"], "乙")
        self.assertEqual(data["goal"], "写报告")
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["id"], "W1")
        self.assertEqual(gs.works["W1"]["status"], "open")
        self.assertEqual(gs.works["W1"]["from"], "b_aaaaaaaa")

    def test_cancel_validation(self):
        gs = _gs(self.base)
        bot_a = {"id": "b_aaaaaaaa", "name": "甲"}
        bot_b = {"id": "b_bbbbbbbb", "name": "乙"}
        names = {"b_aaaaaaaa": "甲", "b_bbbbbbbb": "乙"}
        tools_a, _ = _work_tools(gs, bot_a, names)
        tools_b, _ = _work_tools(gs, bot_b, names)
        tools_a["delegate_work"]["execute"]({"to": "乙", "goal": "x"}, None)  # W1 由甲发起

        # 未知 id
        res = tools_a["cancel_work"]["execute"]({"id": "W9"}, None)
        self.assertTrue(res["isError"])
        # 非发起者（乙取消甲的工单）
        res = tools_b["cancel_work"]["execute"]({"id": "W1"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("只有发起者", res["content"])
        # 发起者取消成功
        res = tools_a["cancel_work"]["execute"]({"id": "W1"}, None)
        self.assertNotIn("isError", res)
        self.assertEqual(gs.works["W1"]["status"], "cancelled")
        # 已结束再取消
        res = tools_a["cancel_work"]["execute"]({"id": "W1"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("已结束", res["content"])

    def test_note_validation_and_event(self):
        gs = _gs(self.base)
        bot_a = {"id": "b_aaaaaaaa", "name": "甲"}
        names = {"b_aaaaaaaa": "甲", "b_bbbbbbbb": "乙"}
        tools, outbox = _work_tools(gs, bot_a, names)
        # 空内容 / 非成员
        res = tools["note_bot"]["execute"]({"to": "乙", "note": ""}, None)
        self.assertTrue(res["isError"])
        res = tools["note_bot"]["execute"]({"to": "丙", "note": "x"}, None)
        self.assertTrue(res["isError"])
        # 成功
        before = len(gs.events)
        res = tools["note_bot"]["execute"]({"to": "乙", "note": "明天见"}, None)
        self.assertNotIn("isError", res)
        self.assertIn("已给 乙 留了便条", res["content"])
        self.assertEqual(gs.events[-1]["type"], "bot_note")
        self.assertEqual(len(gs.events), before + 1)
        # note 不入队（outbox 仍空）
        self.assertEqual(outbox, [])


# ---------------------------------------------------------------- 状态 / 恢复
class WorkStateTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_works_restore_from_events(self):
        events = [
            {"type": "work_start", "id": "W1", "from": "b_a", "from_name": "甲", "to": "b_b", "to_name": "乙", "goal": "g"},
            {"type": "work_end", "id": "W1", "status": "done", "result": "r", "by": "b_b", "by_name": "乙"},
        ]
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_a", "b_b"], created=1.0, events=events)
        self.assertEqual(gs.works["W1"]["status"], "done")
        self.assertEqual(gs.works["W1"]["result"], "r")
        self.assertEqual(gs.works["W1"]["from_name"], "甲")

    def test_old_group_without_work_events(self):
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_a"], created=1.0, events=[{"type": "user"}])
        self.assertEqual(gs.works, {})

    def test_next_work_id_continues(self):
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_a"], created=1.0,
                                     events=[
                                         {"type": "work_start", "id": "W1", "from": "b_a", "to": "b_b", "goal": "g"},
                                         {"type": "work_start", "id": "W3", "from": "b_a", "to": "b_b", "goal": "g"},
                                     ])
        self.assertEqual(gs._next_work_id(), "W4")

    def test_info_works_summary(self):
        gs = _gs(self.base)
        gs._create_work("b_aaaaaaaa", "甲", "b_bbbbbbbb", "乙", "写报告")
        info = gs.info()
        self.assertIn("works", info)
        self.assertEqual(len(info["works"]), 1)
        self.assertEqual(info["works"][0]["id"], "W1")


# ---------------------------------------------------------------- 挂载 / 权限
class WorkMountingTest(unittest.TestCase):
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

    def test_run_bot_mounts_work_tools(self):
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
        for n in ("delegate_work", "cancel_work", "note_bot", "read", "group_goal"):
            self.assertIn(n, names)

    def test_main_session_no_work_tools(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        for n in ("delegate_work", "cancel_work", "note_bot"):
            self.assertNotIn(n, names)

    def test_group_run_context_no_work_tools(self):
        rc = web._group_run_context()
        names = [t["name"] for t in rc["tools"]]
        for n in ("delegate_work", "cancel_work", "note_bot"):
            self.assertNotIn(n, names)

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        for n in ("delegate_work", "cancel_work", "note_bot"):
            self.assertNotIn(n, TOOL_NAMES)


# ---------------------------------------------------------------- 调度
class WorkSchedulingTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _run_until_idle(self, gs, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline and gs.is_running():
            time.sleep(0.01)

    def test_single_work_delegate_execute_report(self):
        gs = _gs(self.base)
        bots = [{"id": "b_aaaaaaaa", "name": "甲"}, {"id": "b_bbbbbbbb", "name": "乙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append((bot["id"], prompt))
            if bot["id"] == "b_aaaaaaaa" and "回报" not in prompt:
                w = gs._create_work("b_aaaaaaaa", "甲", "b_bbbbbbbb", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_bbbbbbbb", "from_name": "甲", "goal": "写报告"})
                return "已委派"
            if bot["id"] == "b_bbbbbbbb":
                return "报告写好了"
            return "收到"

        gs._run_bot = fake_run_bot
        gs.start("开始", ["b_aaaaaaaa"], {}, bots)
        self._run_until_idle(gs)

        self.assertEqual([c[0] for c in calls], ["b_aaaaaaaa", "b_bbbbbbbb", "b_aaaaaaaa"])
        # 乙的 prompt 带工单号与 goal
        self.assertIn("工单 W1", calls[1][1])
        self.assertIn("写报告", calls[1][1])
        # 甲的回报 prompt 带结果
        self.assertIn("回报", calls[2][1])
        self.assertIn("报告写好了", calls[2][1])
        self.assertEqual(gs.works["W1"]["status"], "done")
        self.assertEqual(gs.works["W1"]["result"], "报告写好了")

    def test_cancelled_work_is_skipped(self):
        gs = _gs(self.base)
        bots = [{"id": "b_aaaaaaaa", "name": "甲"}, {"id": "b_bbbbbbbb", "name": "乙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append(bot["id"])
            if bot["id"] == "b_aaaaaaaa":
                w = gs._create_work("b_aaaaaaaa", "甲", "b_bbbbbbbb", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_bbbbbbbb", "from_name": "甲", "goal": "写报告"})
                gs._finish_work(w["id"], "cancelled", "", "b_aaaaaaaa", "甲")  # 立即取消
                return "委派又取消"
            return "不应执行"

        gs._run_bot = fake_run_bot
        gs.start("开始", ["b_aaaaaaaa"], {}, bots)
        self._run_until_idle(gs)

        self.assertEqual(calls, ["b_aaaaaaaa"], "被取消的工单不应执行")
        self.assertEqual(gs.works["W1"]["status"], "cancelled")

    def test_max_chain_turns_counts_work_rounds(self):
        gs = _gs(self.base)
        bots = [{"id": "b_aaaaaaaa", "name": "甲"}, {"id": "b_bbbbbbbb", "name": "乙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append(bot["id"])
            if bot["id"] == "b_aaaaaaaa" and "回报" not in prompt:
                w = gs._create_work("b_aaaaaaaa", "甲", "b_bbbbbbbb", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_bbbbbbbb", "from_name": "甲", "goal": "写报告"})
                return "委派"
            return "完成"

        gs._run_bot = fake_run_bot
        with mock.patch.object(groups_mod, "MAX_CHAIN_TURNS", 2):
            gs.start("开始", ["b_aaaaaaaa"], {}, bots)
            self._run_until_idle(gs)
        self.assertEqual(calls, ["b_aaaaaaaa", "b_bbbbbbbb"], "上限处截断（回报轮没跑）")
        self.assertTrue(any(e["type"] == "group_notice" for e in gs.events))

    def test_two_works_both_report_back(self):
        """两个工单都该回报给发起者（每个工单各一次回报）。"""
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_a", "b_b", "b_c"], created=1.0)
        bots = [{"id": "b_a", "name": "甲"}, {"id": "b_b", "name": "乙"}, {"id": "b_c", "name": "丙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append((bot["id"], prompt))
            if bot["id"] == "b_a" and "回报" not in prompt:
                for to_id, name in (("b_b", "乙"), ("b_c", "丙")):
                    w = gs._create_work("b_a", "甲", to_id, name, f"{name} 的任务")
                    outbox.append({"id": w["id"], "to_id": to_id, "from_name": "甲", "goal": f"{name} 的任务"})
                return "委派了两个"
            if bot["id"] in ("b_b", "b_c"):
                return f"{bot['name']} 完成"
            return "收到回报"

        gs._run_bot = fake_run_bot
        gs.start("开始", ["b_a"], {}, bots)
        self._run_until_idle(gs)

        # 期望：发起者甲收到两条回报（W1、W2 各一次）
        report_prompts = [c[1] for c in calls if c[0] == "b_a" and "回报" in c[1]]
        self.assertEqual(len(report_prompts), 2, "两个工单应各有一次回报")
        self.assertEqual(gs.works["W1"]["status"], "done")
        self.assertEqual(gs.works["W2"]["status"], "done")


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_app_js_work_rendering(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        for kw in ('"work_start"', '"work_end"', '"bot_note"', "workStartNote", "workEndNote", "botNoteLine"):
            self.assertIn(kw, src, kw)

    def test_css_work_styles(self):
        with open(APP_CSS, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(".work-card", src)
        self.assertIn(".work-end", src)
        self.assertIn(".work-note", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
