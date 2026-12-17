"""团队工作流①：群目标 / 任务板 / 待办（group_state.py + GroupSession 挂载）用例。

无 API key：状态机纯函数 + GroupSession 集成 + web 层挂载 + 前端静态。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_group_state.py
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from mini_agent import ToolContext, group_state as gs_mod, groups as groups_mod, web  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

INDEX_HTML = os.path.join(ROOT, "mini_agent", "web", "index.html")
APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")
APP_CSS = os.path.join(ROOT, "mini_agent", "web", "app.css")


def _ctx(cwd="/w"):
    return ToolContext(cwd=cwd, abort=threading.Event())


def _answer(text):
    return [_delta({"content": text}), _delta({}, "stop")]


def _tools():
    holder = {"state": gs_mod.default_state(), "calls": []}

    def get_state():
        return holder["state"]

    def set_state(new):
        holder["state"] = new
        holder["calls"].append(copy.deepcopy(new))

    tools = {t["name"]: t for t in gs_mod.build_group_state_tools(get_state, set_state)}
    return tools, holder


# ---------------------------------------------------------------- 状态机
class StateMachineTest(unittest.TestCase):
    def test_read_actions_do_not_broadcast(self):
        tools, holder = _tools()
        tools["group_goal"]["execute"]({"action": "show"}, None)
        tools["group_task"]["execute"]({"action": "show"}, None)
        tools["group_todo"]["execute"]({"action": "list"}, None)
        self.assertEqual(holder["calls"], [], "读动作不应广播 group_state 事件")

    def test_goal_start_pass_complete_status_flow(self):
        tools, holder = _tools()
        res = tools["group_goal"]["execute"](
            {"action": "start", "title": "T", "objective": "O", "acceptance": "A",
             "stages": [{"title": "s1", "tasks": [{"bot": "Alice", "task": "做 s1"}]}, {"title": "s2"}]}, None)
        self.assertNotIn("isError", res)
        goal = json.loads(res["content"])
        self.assertEqual([s["status"] for s in goal["stages"]], ["current", "pending"])
        self.assertEqual(goal["status"], "active")
        self.assertEqual(goal["stage"], 1)
        self.assertEqual(len(holder["calls"]), 1)

        # show 不广播
        tools["group_goal"]["execute"]({"action": "show"}, None)
        self.assertEqual(len(holder["calls"]), 1)

        # pass 需要 evidence
        res = tools["group_goal"]["execute"]({"action": "pass"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("evidence", res["content"])

        res = tools["group_goal"]["execute"]({"action": "pass", "evidence": "done1"}, None)
        goal = json.loads(res["content"])
        self.assertEqual([s["status"] for s in goal["stages"]], ["passed", "current"])

        res = tools["group_goal"]["execute"]({"action": "pass", "evidence": "done2"}, None)
        goal = json.loads(res["content"])
        self.assertEqual([s["status"] for s in goal["stages"]], ["passed", "passed"])

        # 全段通过才能 complete
        res = tools["group_goal"]["execute"]({"action": "complete", "summary": "done"}, None)
        goal = json.loads(res["content"])
        self.assertEqual(goal["status"], "completed")
        self.assertEqual([s["status"] for s in goal["stages"]], ["passed", "passed"])

    def test_complete_before_all_passed_is_error(self):
        tools, _ = _tools()
        tools["group_goal"]["execute"](
            {"action": "start", "title": "T", "objective": "O", "acceptance": "A",
             "stages": [{"title": "s1"}, {"title": "s2"}]}, None)
        res = tools["group_goal"]["execute"]({"action": "complete"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("通过", res["content"])

    def test_rework_requires_reason_and_keeps_current(self):
        tools, _ = _tools()
        tools["group_goal"]["execute"](
            {"action": "start", "title": "T", "objective": "O", "acceptance": "A",
             "stages": [{"title": "s1"}, {"title": "s2"}]}, None)
        res = tools["group_goal"]["execute"]({"action": "rework"}, None)
        self.assertTrue(res["isError"], "rework 需要 reason")
        res = tools["group_goal"]["execute"]({"action": "rework", "reason": "重做"}, None)
        goal = json.loads(res["content"])
        self.assertEqual(goal["stages"][0]["status"], "current", "当前段保持 current")
        self.assertIsNone(goal["stages"][0].get("evidence"))
        self.assertEqual(goal["rework_reason"], "重做")

    def test_stop_requires_reason_and_stops(self):
        tools, _ = _tools()
        tools["group_goal"]["execute"](
            {"action": "start", "title": "T", "objective": "O", "acceptance": "A"}, None)
        res = tools["group_goal"]["execute"]({"action": "stop"}, None)
        self.assertTrue(res["isError"])
        res = tools["group_goal"]["execute"]({"action": "stop", "reason": "不做了"}, None)
        self.assertEqual(json.loads(res["content"])["status"], "stopped")

    def test_unknown_goal_action_is_error(self):
        tools, _ = _tools()
        res = tools["group_goal"]["execute"]({"action": "bogus"}, None)
        self.assertTrue(res["isError"])

    def test_group_task_open_update_complete(self):
        tools, holder = _tools()
        res = tools["group_task"]["execute"]({"action": "open", "goal": "做 X"}, None)
        tid = json.loads(res["content"])["id"]
        res = tools["group_task"]["execute"]({"action": "update", "id": tid, "status": "working", "progress": "进行中"}, None)
        t = json.loads(res["content"])
        self.assertEqual(t["status"], "working")
        self.assertEqual(t["progress"], "进行中")
        res = tools["group_task"]["execute"]({"action": "complete", "id": tid, "result": "完成"}, None)
        self.assertEqual(json.loads(res["content"])["status"], "done")
        self.assertEqual(holder["calls"][-1]["tasks"][0]["status"], "done")

    def test_group_task_cancel_and_unknown(self):
        tools, _ = _tools()
        res = tools["group_task"]["execute"]({"action": "open", "goal": "X"}, None)
        tid = json.loads(res["content"])["id"]
        res = tools["group_task"]["execute"]({"action": "cancel", "id": tid, "reason": "算了"}, None)
        self.assertEqual(json.loads(res["content"])["status"], "cancelled")
        res = tools["group_task"]["execute"]({"action": "update", "id": "nope"}, None)
        self.assertTrue(res["isError"])

    def test_group_todo_add_check_remove_clear(self):
        tools, holder = _tools()
        res = tools["group_todo"]["execute"]({"action": "add", "text": "买牛奶"}, None)
        tid = json.loads(res["content"])["id"]
        res = tools["group_todo"]["execute"]({"action": "check", "id": tid, "done": True}, None)
        self.assertTrue(json.loads(res["content"])["done"])
        res = tools["group_todo"]["execute"]({"action": "list"}, None)
        self.assertEqual(len(json.loads(res["content"])), 1)
        # clear 移除已完成的
        res = tools["group_todo"]["execute"]({"action": "clear"}, None)
        self.assertEqual(json.loads(res["content"]), [])
        # remove 不存在的 → isError
        res = tools["group_todo"]["execute"]({"action": "remove", "id": "nope"}, None)
        self.assertTrue(res["isError"])


# ---------------------------------------------------------------- GroupSession 集成
class GroupSessionStateTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _gs(self):
        return groups_mod.GroupSession(self.base, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)

    def test_default_state_and_info_fields(self):
        gs = self._gs()
        self.assertIsNone(gs.goal)
        self.assertEqual(gs.tasks, [])
        self.assertEqual(gs.todos, [])
        info = gs.info()
        for k in ("goal", "tasks", "todos"):
            self.assertIn(k, info)

    def test_set_state_records_group_state_event_shape(self):
        gs = self._gs()
        gs._set_state({"goal": {"title": "T"}, "tasks": [{"id": "1"}], "todos": [{"id": "2"}]})
        ev = gs.events[-1]
        self.assertEqual(ev["type"], "group_state")
        self.assertEqual(set(ev.keys()), {"type", "goal", "tasks", "todos"})
        self.assertEqual(gs.goal, {"title": "T"})
        self.assertEqual(gs.tasks, [{"id": "1"}])
        self.assertEqual(gs.todos, [{"id": "2"}])

    def test_load_group_restores_state(self):
        gs = self._gs()
        gs._set_state({"goal": {"title": "T"}, "tasks": [{"id": "1"}], "todos": [{"id": "2"}]})
        g2 = groups_mod.load_group(self.base, gs.id)
        self.assertEqual(g2.goal, {"title": "T"})
        self.assertEqual(g2.tasks, [{"id": "1"}])
        self.assertEqual(g2.todos, [{"id": "2"}])

    def test_old_group_without_state_event(self):
        gs = self._gs()
        gs.record({"type": "user", "actor": "user", "text": "hi"})  # 无 group_state 事件
        self.assertIsNone(gs.goal)
        self.assertEqual(gs.tasks, [])
        self.assertEqual(gs.todos, [])

    def test_delete_group_clears_state_file(self):
        gs = self._gs()
        gs._set_state({"goal": {"title": "T"}, "tasks": [], "todos": []})
        path = os.path.join(self.base, "groups", f"{gs.id}.jsonl")
        self.assertTrue(os.path.exists(path))
        self.assertTrue(groups_mod.delete_group(self.base, gs.id))
        self.assertFalse(os.path.exists(path))


# ---------------------------------------------------------------- 挂载 / 权限
class ToolMountingTest(unittest.TestCase):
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

    def test_run_bot_mounts_group_state_tools(self):
        gs = groups_mod.GroupSession(self.tmp, "g_12345678", "g", "/w", ["b_aaaaaaaa"], created=1.0)
        bot = {"id": "b_aaaaaaaa", "name": "Alice", "role": "", "system_prompt": "", "skills": []}
        fake = FakeLLM([_answer("ok")])
        run_context = {
            "model": {"base_url": fake.base_url, "api_key": "k", "model": "m"},
            "tools": [{"name": "read", "description": "", "parameters": {}, "execute": lambda a, c: {}}],
            "max_turns": 5, "context_window": 65536, "summarize": False,
        }
        try:
            gs._run_bot(bot, {"b_aaaaaaaa": "Alice"}, [], "hi", run_context)
            names = [t["name"] for t in gs._current_agent.tools]
        finally:
            fake.close()
        for n in ("group_goal", "group_task", "group_todo"):
            self.assertIn(n, names)

    def test_main_session_has_no_group_state_tools(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        for n in ("group_goal", "group_task", "group_todo"):
            self.assertNotIn(n, names)

    def test_group_run_context_has_no_group_state_tools(self):
        rc = web._group_run_context()
        names = [t["name"] for t in rc["tools"]]
        for n in ("group_goal", "group_task", "group_todo"):
            self.assertNotIn(n, names, "挂载在 _run_bot，不在 _group_run_context")

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        for n in ("group_goal", "group_task", "group_todo"):
            self.assertNotIn(n, TOOL_NAMES)


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_index_html_collab_ids(self):
        src = open(INDEX_HTML, encoding="utf-8").read()
        for i in ("id=\"groupCollab\"", "id=\"collabHead\"", "id=\"collabBody\""):
            self.assertIn(i, src)

    def test_app_js_collab_wiring(self):
        src = open(APP_JS, encoding="utf-8").read()
        for kw in ('"group_state"', "STAGE_STATUS_LABEL", "function wireCollab",
                   "wireCollab()", "data.group.goal", "data.group.tasks", "data.group.todos"):
            self.assertIn(kw, src, kw)
        # stage status 中文映射
        for label in ("待办", "进行中", "已通过"):
            self.assertIn(label, src)

    def test_group_turn_rendering(self):
        src = open(APP_JS, encoding="utf-8").read()
        # handleGroupEvent 有 turn_start case → 每个 turn 新建 TurnNode（分段渲染）
        self.assertIn('case "turn_start": groupView.turnStart(); break;', src)
        # GroupView.speakerStart 只记 speaker（不再 new TurnNode）
        self.assertIn("this.speaker = { name, color: botColor(b.color), live: true };", src)
        # turnStart() 用当前 speaker 建 TurnNode，且只让该 speaker 首段带 live
        self.assertIn(
            "new TurnNode(this.list, false, { name: sp.name, color: sp.color, live: sp.live })", src)
        self.assertIn("if (sp) sp.live = false;", src)
        # current() 懒建 turn → thinking/text/tools/context_usage 都落在最新 turn
        self.assertIn("if (!this.turn) this.turnStart();", src)
        self.assertIn("groupView.current()?.setUsage(", src)
        # TurnNode 的 speaker live「正在回答…」条件渲染
        self.assertIn("speaker.live ? '<span class=\"speaker-live\">", src)
        # speakerEnd / reset 清 speaker
        self.assertIn("reset() { this.turn = null; this.speaker = null; }", src)

    def test_css_collab_styles(self):
        src = open(APP_CSS, encoding="utf-8").read()
        self.assertIn(".collab", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
