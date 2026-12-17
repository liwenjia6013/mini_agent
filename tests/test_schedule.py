"""定时任务（schedule）用例。

覆盖：parse_when/next_run、ScheduleStore CRUD/tick、工具、web fire、挂载、HTTP、前端静态。
无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_schedule.py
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
from datetime import datetime

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from mini_agent import groups as groups_mod, schedule, web, web_server  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402

INDEX_HTML = os.path.join(ROOT, "mini_agent", "web", "index.html")
APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")
APP_CSS = os.path.join(ROOT, "mini_agent", "web", "app.css")


def _answer(text):
    return [_delta({"content": text}), _delta({}, "stop")]


# ---------------------------------------------------------------- parse_when / next_run
class ParseWhenTest(unittest.TestCase):
    def test_once_future_and_past(self):
        when, err = schedule.parse_when({"at": "2099-01-01 00:00"}, 0)
        self.assertIsNone(err)
        self.assertEqual(when, {"type": "once", "at": "2099-01-01 00:00"})
        _, err = schedule.parse_when({"at": "2000-01-01 00:00"}, time.time())
        self.assertIsNotNone(err)
        self.assertIn("过去", err)

    def test_daily_and_minutes(self):
        when, err = schedule.parse_when({"daily": "10:00"}, 0)
        self.assertEqual(when, {"type": "daily", "at": "10:00"})
        when, err = schedule.parse_when({"every_minutes": 5}, 0)
        self.assertEqual(when, {"type": "minutes", "every": 5})

    def test_parse_errors(self):
        # 非法 at 格式
        _, err = schedule.parse_when({"at": "not a date"}, 0)
        self.assertIsNotNone(err)
        # 两个条件同时给
        _, err = schedule.parse_when({"at": "2099-01-01 00:00", "daily": "10:00"}, 0)
        self.assertIsNotNone(err)
        # every < 1
        _, err = schedule.parse_when({"every_minutes": 0}, 0)
        self.assertIsNotNone(err)
        # 一个都没给
        _, err = schedule.parse_when({}, 0)
        self.assertIsNotNone(err)


class NextRunTest(unittest.TestCase):
    def test_once(self):
        after = datetime(2026, 1, 1, 0, 0).timestamp()
        nxt = schedule.next_run({"type": "once", "at": "2026-02-01 00:00"}, after)
        self.assertEqual(datetime.fromtimestamp(nxt), datetime(2026, 2, 1, 0, 0))

    def test_daily_tomorrow_or_today(self):
        after = datetime(2026, 1, 1, 10, 30).timestamp()
        nxt = schedule.next_run({"type": "daily", "at": "10:00"}, after)
        self.assertEqual(datetime.fromtimestamp(nxt), datetime(2026, 1, 2, 10, 0))
        after2 = datetime(2026, 1, 1, 9, 0).timestamp()
        nxt2 = schedule.next_run({"type": "daily", "at": "10:00"}, after2)
        self.assertEqual(datetime.fromtimestamp(nxt2), datetime(2026, 1, 1, 10, 0))

    def test_minutes(self):
        after = datetime(2026, 1, 1, 0, 0).timestamp()
        self.assertEqual(schedule.next_run({"type": "minutes", "every": 5}, after), after + 300)


# ---------------------------------------------------------------- ScheduleStore
class ScheduleStoreTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def test_create_list_get(self):
        store = schedule.ScheduleStore(self.base)
        t = store.create("t", "p", "sess", {"type": "minutes", "every": 5}, 100)
        self.assertTrue(t["id"].startswith("s_"))
        self.assertIsNotNone(t["next_run"])
        self.assertEqual(len(store.list()), 1)
        self.assertEqual(store.get(t["id"])["title"], "t")

    def test_toggle_edit_delete(self):
        store = schedule.ScheduleStore(self.base)
        t = store.create("t", "p", "sess", {"type": "minutes", "every": 5}, 100)
        store.toggle(t["id"], False)
        self.assertFalse(store.get(t["id"])["enabled"])
        store.edit(t["id"], {"title": "改"})
        self.assertEqual(store.get(t["id"])["title"], "改")
        self.assertTrue(store.delete(t["id"]))
        self.assertIsNone(store.get(t["id"]))
        self.assertFalse(store.delete(t["id"]))

    def test_persistence_and_corruption(self):
        schedule.ScheduleStore(self.base).create("t", "p", "sess", {"type": "minutes", "every": 5}, 100)
        self.assertEqual(len(schedule.ScheduleStore(self.base).list()), 1)
        # 坏 JSON 容错
        store = schedule.ScheduleStore(self.base)
        with open(store.path, "w", encoding="utf-8") as fh:
            fh.write("{bad json")
        self.assertEqual(store.list(), [])

    def test_tick_once_fire_disable(self):
        store = schedule.ScheduleStore(self.base)
        t = store.create("o", "p", "x", {"type": "once", "at": "2099-01-01 00:00"}, 100)
        store.edit(t["id"], {"next_run": 90})  # 让它 due
        fired = []
        store.tick(100, lambda x: fired.append(x["id"]) or True)
        self.assertEqual(fired, [t["id"]])
        cur = store.get(t["id"])
        self.assertFalse(cur["enabled"])
        self.assertIsNone(cur["next_run"])
        self.assertEqual(cur["last_run"], 100)
        fired2 = []
        store.tick(200, lambda x: fired2.append(x["id"]) or True)
        self.assertEqual(fired2, [], "once 完成后不再 fire")

    def test_tick_recurring_advances(self):
        store = schedule.ScheduleStore(self.base)
        t = store.create("r", "p", "x", {"type": "minutes", "every": 5}, 100)
        store.edit(t["id"], {"next_run": 100})
        fired = []
        store.tick(100, lambda x: fired.append(x["id"]) or True)
        cur = store.get(t["id"])
        self.assertEqual(cur["next_run"], 100 + 300)
        self.assertEqual(cur["last_run"], 100)
        self.assertTrue(cur["enabled"])

    def test_tick_busy_once_retries(self):
        store = schedule.ScheduleStore(self.base)
        t = store.create("o", "p", "x", {"type": "once", "at": "2099-01-01 00:00"}, 100)
        store.edit(t["id"], {"next_run": 90})
        fired = []
        store.tick(100, lambda x: fired.append(x["id"]) or False)  # busy
        self.assertEqual(fired, [t["id"]])
        cur = store.get(t["id"])
        self.assertTrue(cur["enabled"], "once 忙时保持 enabled 重试")
        self.assertEqual(cur["next_run"], 90, "next_run 未前进")
        # 下次 tick 可 fire
        fired2 = []
        store.tick(200, lambda x: fired2.append(x["id"]) or True)
        self.assertEqual(fired2, [t["id"]])

    def test_tick_recurring_busy_advances(self):
        store = schedule.ScheduleStore(self.base)
        t = store.create("r", "p", "x", {"type": "minutes", "every": 5}, 100)
        store.edit(t["id"], {"next_run": 100})
        fired = []
        store.tick(100, lambda x: fired.append(x["id"]) or False)  # busy
        cur = store.get(t["id"])
        self.assertEqual(cur["next_run"], 100 + 300, "recurring 忙时跳过本次、next_run 前进")
        self.assertTrue(cur["enabled"])

    def test_tick_missing_session_recurring_stays_disabled(self):
        """刚修的 bug：fire 里 toggle(false) 的副作用不能被 recurring 分支覆盖回 True。"""
        store = schedule.ScheduleStore(self.base)
        t = store.create("r", "p", "gone", {"type": "minutes", "every": 1}, 100)
        store.edit(t["id"], {"next_run": 90})
        fired = []

        def fire(task):
            fired.append(task["id"])
            store.toggle(task["id"], False)  # 模拟 missing session 的副作用
            return False

        store.tick(100, fire)
        self.assertEqual(store.get(t["id"])["enabled"], False, "missing 后 recurring 保持 disabled")
        fired2 = []
        store.tick(200, lambda x: fired2.append(x["id"]) or True)
        self.assertEqual(fired2, [], "disabled 后不再 fire")


# ---------------------------------------------------------------- 工具
class ScheduleToolsTest(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp()
        self.store = schedule.ScheduleStore(self.base)

    def tearDown(self):
        shutil.rmtree(self.base, ignore_errors=True)

    def _tools(self, session_id="sess1"):
        return {t["name"]: t for t in schedule.build_schedule_tools(self.store, session_id)}

    def test_create_validation_and_default_target(self):
        tools = self._tools("sess1")
        res = tools["schedule_create"]["execute"]({"title": "", "prompt": "p", "every_minutes": 5}, None)
        self.assertTrue(res["isError"])
        res = tools["schedule_create"]["execute"]({"title": "t", "prompt": "", "every_minutes": 5}, None)
        self.assertTrue(res["isError"])
        res = tools["schedule_create"]["execute"]({"title": "t", "prompt": "p"}, None)  # 没给时间
        self.assertTrue(res["isError"])
        res = tools["schedule_create"]["execute"]({"title": "t", "prompt": "p", "every_minutes": 0}, None)
        self.assertTrue(res["isError"])
        res = tools["schedule_create"]["execute"]({"title": "t", "prompt": "p", "every_minutes": 5}, None)
        self.assertNotIn("isError", res)
        task = json.loads(res["content"])
        self.assertEqual(task["target"], "sess1")
        self.assertTrue(task["id"].startswith("s_"))

    def test_list_and_view(self):
        tools = self._tools()
        tools["schedule_create"]["execute"]({"title": "t", "prompt": "p", "every_minutes": 5}, None)
        data = json.loads(tools["schedule_list"]["execute"]({}, None)["content"])
        self.assertEqual(len(data), 1)
        sid = data[0]["id"]
        res = tools["schedule_view"]["execute"]({"id": sid}, None)
        self.assertEqual(json.loads(res["content"])["id"], sid)
        res = tools["schedule_view"]["execute"]({"id": "nope"}, None)
        self.assertTrue(res["isError"])

    def test_edit_actions(self):
        tools = self._tools()
        tools["schedule_create"]["execute"]({"title": "t", "prompt": "p", "every_minutes": 5}, None)
        sid = json.loads(tools["schedule_list"]["execute"]({}, None)["content"])[0]["id"]
        # pause / resume
        res = tools["schedule_edit"]["execute"]({"id": sid, "action": "pause"}, None)
        self.assertFalse(json.loads(res["content"])["enabled"])
        res = tools["schedule_edit"]["execute"]({"id": sid, "action": "resume"}, None)
        self.assertTrue(json.loads(res["content"])["enabled"])
        # update 空 title/prompt → isError
        res = tools["schedule_edit"]["execute"]({"id": sid, "action": "update", "title": ""}, None)
        self.assertTrue(res["isError"])
        res = tools["schedule_edit"]["execute"]({"id": sid, "action": "update", "prompt": "  "}, None)
        self.assertTrue(res["isError"])
        # update 合法
        res = tools["schedule_edit"]["execute"]({"id": sid, "action": "update", "title": "新"}, None)
        self.assertEqual(json.loads(res["content"])["title"], "新")
        # delete
        res = tools["schedule_edit"]["execute"]({"id": sid, "action": "delete"}, None)
        self.assertNotIn("isError", res)
        self.assertIsNone(self.store.get(sid))


# ---------------------------------------------------------------- web fire / 挂载
class WebScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig_settings = web.SETTINGS_PATH
        self._orig_sessions_dir = web.SESSIONS_DIR
        web.SETTINGS_PATH = os.path.join(self.tmp, "settings.json")
        web.SESSIONS_DIR = os.path.join(self.tmp, "sessions")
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
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_fire_scheduled_delivers_prompt(self):
        session = web._new_session(self.tmp)
        session.agent.run = lambda prompt: iter([])
        ok = web._fire_scheduled({"id": "s_x", "target": session.id, "prompt": "hi",
                                  "when": {"type": "once"}, "enabled": True})
        self.assertTrue(ok)
        self.assertEqual(session.events[-1]["type"], "user")
        self.assertEqual(session.events[-1]["text"], "hi")
        deadline = time.time() + 5
        while time.time() < deadline and session.is_running():
            time.sleep(0.01)

    def test_tick_missing_session_disables_and_no_refire(self):
        store = web._schedules()
        t = store.create("r", "p", "nonexistent", {"type": "minutes", "every": 1}, time.time())
        store.edit(t["id"], {"next_run": time.time() - 1})
        store.tick(time.time(), web._fire_scheduled)
        self.assertFalse(store.get(t["id"])["enabled"], "missing session 后应禁用")
        fired2 = store.tick(time.time() + 100, web._fire_scheduled)
        self.assertEqual(fired2, [], "禁用后不再反复 fire")

    def test_main_session_has_schedule_tools_unique(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        for n in ("schedule_create", "schedule_list", "schedule_view", "schedule_edit"):
            self.assertIn(n, names)
        self.assertEqual(len(names), len(set(names)))

    def test_group_run_bot_no_schedule_tools(self):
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
        for n in ("schedule_create", "schedule_list", "schedule_view", "schedule_edit"):
            self.assertNotIn(n, names)

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        for n in ("schedule_create", "schedule_list", "schedule_view", "schedule_edit"):
            self.assertNotIn(n, TOOL_NAMES)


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


def _get(port, path):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


class ScheduleHttpTest(unittest.TestCase):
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

    def test_schedules_endpoints(self):
        status, body = _get(self.port, "/api/schedules")
        self.assertEqual(status, 200)
        self.assertEqual(body["schedules"], [])
        # 建一个远未来任务
        t = web._schedules().create("t", "p", "sess", {"type": "once", "at": "2099-01-01 00:00"}, time.time())
        status, body = _get(self.port, "/api/schedules")
        self.assertEqual(len(body["schedules"]), 1)
        # toggle off
        status, body = _post(self.port, "/api/schedules/toggle", {"id": t["id"], "enabled": False})
        self.assertEqual(status, 200)
        self.assertFalse(body["schedule"]["enabled"])
        # 缺 id → 404
        status, body = _post(self.port, "/api/schedules/toggle", {"id": "nope", "enabled": True})
        self.assertEqual(status, 404)
        # delete
        status, body = _post(self.port, "/api/schedules/delete", {"id": t["id"]})
        self.assertEqual(status, 200)
        status, body = _post(self.port, "/api/schedules/delete", {"id": t["id"]})
        self.assertEqual(status, 404)


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_index_html_sched(self):
        with open(INDEX_HTML, encoding="utf-8") as fh:
            src = fh.read()
        for i in ('id="schedList"', 'id="schedNote"'):
            self.assertIn(i, src)

    def test_app_js_sched(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        for kw in ("loadSchedules", "renderSchedules", "toggleSchedule", "deleteSchedule"):
            self.assertIn(kw, src, kw)

    def test_css_sched(self):
        with open(APP_CSS, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn(".sched", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
