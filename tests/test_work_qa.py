"""团队工作流③：ask_back / answer_work 工单问答用例。

覆盖：工具校验、事件与状态、works 恢复、调度（委派→问→答→继续→完成→回报）、多轮、
fallback、cancel-in-waiting、上限、前端静态。无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_work_qa.py
"""
from __future__ import annotations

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

from mini_agent import groups as groups_mod  # noqa: E402

APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")
APP_CSS = os.path.join(ROOT, "mini_agent", "web", "app.css")


def _gs(base, members=("b_a", "b_b")):
    return groups_mod.GroupSession(base, "g_12345678", "g", "/w", list(members), created=1.0)


def _run_until_idle(gs, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline and gs.is_running():
        time.sleep(0.01)


# ---------------------------------------------------------------- 工具校验
class WorkQAToolsTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_ask_back_not_in_work_turn(self):
        gs = _gs(self.base)
        bot = {"id": "b_b", "name": "乙"}
        names = {"b_a": "甲", "b_b": "乙"}
        tools = {t["name"]: t for t in gs._build_work_tools(bot, names, [], work_id=None)}
        res = tools["ask_back"]["execute"]({"question": "x"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("没有在执行工单", res["content"])
        # 空 question
        tools2 = {t["name"]: t for t in gs._build_work_tools(bot, names, [], work_id="W1")}
        res = tools2["ask_back"]["execute"]({"question": ""}, None)
        self.assertTrue(res["isError"])

    def test_ask_back_success_records_work_question(self):
        gs = _gs(self.base)
        gs._create_work("b_a", "甲", "b_b", "乙", "写报告")
        bot = {"id": "b_b", "name": "乙"}
        names = {"b_a": "甲", "b_b": "乙"}
        tools = {t["name"]: t for t in gs._build_work_tools(bot, names, [], work_id="W1")}
        res = tools["ask_back"]["execute"]({"question": "用什么格式"}, None)
        self.assertNotIn("isError", res)
        self.assertEqual(gs.works["W1"]["status"], "waiting")
        self.assertEqual(gs.works["W1"]["question"], "用什么格式")
        ev = gs.events[-1]
        self.assertEqual(ev["type"], "work_question")
        for k in ("id", "from", "from_name", "to", "to_name", "question"):
            self.assertIn(k, ev)
        self.assertEqual(ev["id"], "W1")
        self.assertEqual(ev["from"], "b_b")
        self.assertEqual(ev["to"], "b_a")

    def test_answer_work_validation_and_success(self):
        gs = _gs(self.base)
        gs._create_work("b_a", "甲", "b_b", "乙", "写报告")
        bot_a = {"id": "b_a", "name": "甲"}
        names = {"b_a": "甲", "b_b": "乙"}
        tools_a = {t["name"]: t for t in gs._build_work_tools(bot_a, names, [], work_id=None)}
        # 缺 work_id/answer
        res = tools_a["answer_work"]["execute"]({"work_id": "", "answer": "x"}, None)
        self.assertTrue(res["isError"])
        res = tools_a["answer_work"]["execute"]({"work_id": "W1", "answer": ""}, None)
        self.assertTrue(res["isError"])
        # 不存在 id
        res = tools_a["answer_work"]["execute"]({"work_id": "W9", "answer": "x"}, None)
        self.assertTrue(res["isError"])
        # 非 waiting
        res = tools_a["answer_work"]["execute"]({"work_id": "W1", "answer": "x"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("不在等待", res["content"])
        # 置 waiting，非发起者（乙）回答 → isError
        gs._ask_work("W1", "b_b", "乙", "问题")
        bot_b = {"id": "b_b", "name": "乙"}
        tools_b = {t["name"]: t for t in gs._build_work_tools(bot_b, names, [], work_id=None)}
        res = tools_b["answer_work"]["execute"]({"work_id": "W1", "answer": "x"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("只有发起者", res["content"])
        # 发起者回答成功
        res = tools_a["answer_work"]["execute"]({"work_id": "W1", "answer": "答案"}, None)
        self.assertNotIn("isError", res)
        self.assertEqual(gs.works["W1"]["status"], "open")
        self.assertEqual(gs.works["W1"]["answer"], "答案")
        ev = gs.events[-1]
        self.assertEqual(ev["type"], "work_answer")
        self.assertEqual(ev["id"], "W1")
        self.assertEqual(ev["from"], "b_a")
        self.assertEqual(ev["answer"], "答案")


# ---------------------------------------------------------------- 恢复
class WorkQARestoreTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_works_restore_waiting_and_answer(self):
        events = [
            {"type": "work_start", "id": "W1", "from": "b_a", "from_name": "甲", "to": "b_b", "to_name": "乙", "goal": "g"},
            {"type": "work_question", "id": "W1", "from": "b_b", "from_name": "乙", "to": "b_a", "to_name": "甲", "question": "问题"},
            {"type": "work_answer", "id": "W1", "from": "b_a", "from_name": "甲", "answer": "答案"},
        ]
        gs = groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_a", "b_b"], created=1.0, events=events)
        self.assertEqual(gs.works["W1"]["status"], "open")
        self.assertEqual(gs.works["W1"]["answer"], "答案")
        # 只到 question（未回答）→ waiting + question
        events2 = events[:2]
        gs2 = groups_mod.GroupSession(self.base, "g_99999999", "g", "/w", ["b_a", "b_b"], created=1.0, events=events2)
        self.assertEqual(gs2.works["W1"]["status"], "waiting")
        self.assertEqual(gs2.works["W1"]["question"], "问题")


# ---------------------------------------------------------------- 调度
class WorkQASchedulingTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_full_qa_flow(self):
        gs = _gs(self.base)
        bots = [{"id": "b_a", "name": "甲"}, {"id": "b_b", "name": "乙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append((bot["id"], work_id))
            name = bot["name"]
            if name == "甲":
                if "的问题" in prompt:
                    gs._answer_work("W1", "b_a", "甲", "用 markdown")
                    return "用 markdown"
                if "的回报" in prompt:
                    return "收到"
                w = gs._create_work("b_a", "甲", "b_b", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_b", "from_name": "甲", "goal": "写报告"})
                return "委派了"
            if name == "乙":
                if "的回答" in prompt:
                    return "报告写好了"
                gs._ask_work("W1", "b_b", "乙", "用什么格式")
                return "有个问题"
            return ""

        gs._run_bot = fake_run_bot
        gs.start("开始", ["b_a"], {}, bots)
        _run_until_idle(gs)

        self.assertEqual([c[0] for c in calls], ["b_a", "b_b", "b_a", "b_b", "b_a"])
        self.assertEqual(gs.works["W1"]["status"], "done")
        self.assertEqual(gs.works["W1"]["result"], "报告写好了")
        types = [e["type"] for e in gs.events]
        self.assertIn("work_question", types)
        self.assertIn("work_answer", types)

    def test_fallback_reply_as_answer(self):
        gs = _gs(self.base)
        bots = [{"id": "b_a", "name": "甲"}, {"id": "b_b", "name": "乙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append(bot["id"])
            name = bot["name"]
            if name == "甲":
                if "的问题" in prompt:
                    return "用 markdown"  # 不调 answer_work，直接回复
                if "的回报" in prompt:
                    return "收到"
                w = gs._create_work("b_a", "甲", "b_b", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_b", "from_name": "甲", "goal": "写报告"})
                return "委派了"
            if name == "乙":
                if "的回答" in prompt:
                    return "报告写好了"
                gs._ask_work("W1", "b_b", "乙", "用什么格式")
                return "有个问题"
            return ""

        gs._run_bot = fake_run_bot
        gs.start("开始", ["b_a"], {}, bots)
        _run_until_idle(gs)

        self.assertEqual([c for c in calls], ["b_a", "b_b", "b_a", "b_b", "b_a"])
        self.assertEqual(gs.works["W1"]["status"], "done")
        # fallback：甲的 reply 被当作答案
        self.assertEqual(gs.works["W1"]["answer"], "用 markdown")

    def test_multi_round_qa(self):
        gs = _gs(self.base)
        bots = [{"id": "b_a", "name": "甲"}, {"id": "b_b", "name": "乙"}]
        calls = []
        b_rounds = [0]

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append(bot["id"])
            name = bot["name"]
            if name == "甲":
                if "的问题" in prompt:
                    if "问题2" in prompt:
                        gs._answer_work("W1", "b_a", "甲", "答案2")
                        return "答案2"
                    gs._answer_work("W1", "b_a", "甲", "答案1")
                    return "答案1"
                if "的回报" in prompt:
                    return "收到"
                w = gs._create_work("b_a", "甲", "b_b", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_b", "from_name": "甲", "goal": "写报告"})
                return "委派了"
            if name == "乙":
                b_rounds[0] += 1
                if b_rounds[0] == 1:
                    gs._ask_work("W1", "b_b", "乙", "问题1")
                    return "有问题1"
                if b_rounds[0] == 2:
                    gs._ask_work("W1", "b_b", "乙", "问题2")
                    return "有问题2"
                return "报告写好了"
            return ""

        gs._run_bot = fake_run_bot
        gs.start("开始", ["b_a"], {}, bots)
        _run_until_idle(gs)

        self.assertEqual([c for c in calls], ["b_a", "b_b", "b_a", "b_b", "b_a", "b_b", "b_a"])
        self.assertEqual(gs.works["W1"]["status"], "done")
        qs = [e for e in gs.events if e["type"] == "work_question"]
        self.assertEqual(len(qs), 2)

    def test_cancel_in_waiting(self):
        gs = _gs(self.base)
        bots = [{"id": "b_a", "name": "甲"}, {"id": "b_b", "name": "乙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append(bot["id"])
            name = bot["name"]
            if name == "甲":
                if "的问题" in prompt:
                    gs._finish_work("W1", "cancelled", "", "b_a", "甲")  # 发起者取消
                    return "取消了"
                w = gs._create_work("b_a", "甲", "b_b", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_b", "from_name": "甲", "goal": "写报告"})
                return "委派了"
            if name == "乙":
                gs._ask_work("W1", "b_b", "乙", "问题")
                return "有问题"
            return ""

        gs._run_bot = fake_run_bot
        gs.start("开始", ["b_a"], {}, bots)
        _run_until_idle(gs)

        self.assertEqual([c for c in calls], ["b_a", "b_b", "b_a"], "waiting 中取消后乙不继续")
        self.assertEqual(gs.works["W1"]["status"], "cancelled")

    def test_max_chain_turns_counts_qa(self):
        gs = _gs(self.base)
        bots = [{"id": "b_a", "name": "甲"}, {"id": "b_b", "name": "乙"}]
        calls = []

        def fake_run_bot(bot, member_names, history, prompt, run_context, outbox=None, work_id=None):
            calls.append(bot["id"])
            name = bot["name"]
            if name == "甲":
                if "的问题" in prompt:
                    gs._answer_work("W1", "b_a", "甲", "答案")
                    return "答案"
                w = gs._create_work("b_a", "甲", "b_b", "乙", "写报告")
                outbox.append({"id": w["id"], "to_id": "b_b", "from_name": "甲", "goal": "写报告"})
                return "委派了"
            if name == "乙":
                if "的回答" in prompt:
                    return "报告写好了"
                gs._ask_work("W1", "b_b", "乙", "问题")
                return "有问题"
            return ""

        gs._run_bot = fake_run_bot
        with mock.patch.object(groups_mod, "MAX_CHAIN_TURNS", 3):
            gs.start("开始", ["b_a"], {}, bots)
            _run_until_idle(gs)
        # A→B→A 后截断（上限 3）
        self.assertEqual([c for c in calls], ["b_a", "b_b", "b_a"])
        self.assertTrue(any(e["type"] == "group_notice" for e in gs.events))


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_app_js_work_qa_rendering(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        for kw in ('"work_question"', '"work_answer"', "workQuestionNote", "workAnswerNote"):
            self.assertIn(kw, src, kw)

    def test_css_work_qa_styles(self):
        with open(APP_CSS, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(".work-qa", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
