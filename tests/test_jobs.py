"""后台 bash 任务（jobs：job_list / job_output / job_kill）用例。

覆盖：background bash 立刻返回、实时输出、list/output/kill、wait float+clamp、截断、
approval、挂载。无 API key。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_jobs.py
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

from mini_agent import jobs, tools, web  # noqa: E402
from mini_agent import ToolContext  # noqa: E402
from mini_agent.tools import _kill_tree  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402
from test_mini_agent import FakeLLM, _delta  # noqa: E402


def _ctx(approve=None):
    kw = {} if approve is None else {"approve": lambda name, args: approve}
    return ToolContext(cwd=tempfile.mkdtemp(), abort=threading.Event(), **kw)


# ---------------------------------------------------------------- background bash
class BackgroundBashTest(unittest.TestCase):
    def setUp(self):
        with jobs._jobs_lock:
            jobs._jobs.clear()

    def tearDown(self):
        # 清掉本测试可能遗留的 job 进程
        for j in jobs.list_jobs():
            if j["status"] == "running":
                jobs.kill_job(j["id"])

    def test_background_bash_returns_jobid_immediately(self):
        ctx = _ctx()
        t0 = time.time()
        res = tools._bash({"command": "echo hi; sleep 2", "background": True}, ctx)
        elapsed = time.time() - t0
        self.assertNotIn("isError", res)
        self.assertIn("started background job", res["content"])
        self.assertRegex(res["details"]["jobId"], r"^j_[0-9a-f]{6}$")
        self.assertTrue(res["details"]["background"])
        self.assertLess(elapsed, 1.0, "background 应立刻返回")
        jobs.job_output(res["details"]["jobId"], wait=5)  # 等结束清理

    def test_foreground_bash_unchanged(self):
        ctx = _ctx()
        res = tools._bash({"command": "echo hi"}, ctx)
        self.assertFalse(res.get("isError"))
        self.assertIn("hi", res["content"])
        self.assertEqual(res["details"]["exitCode"], 0)

    def test_background_approval_declined(self):
        ctx = _ctx(approve=False)
        res = tools._bash({"command": "echo hi", "background": True}, ctx)
        self.assertTrue(res["isError"])
        self.assertIn("declined", res["content"])
        self.assertEqual(jobs.list_jobs(), [], "decline 不应产生 job")


# ---------------------------------------------------------------- jobs 注册表
class JobsRegistryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        with jobs._jobs_lock:
            jobs._jobs.clear()

    def tearDown(self):
        for j in jobs.list_jobs():
            if j["status"] == "running":
                jobs.kill_job(j["id"])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_live_output_via_read1(self):
        argv = [sys.executable, "-c", "import time; print('hi', flush=True); time.sleep(3)"]
        job = jobs.start("python -c ...", self.tmp, argv, _kill_tree)
        time.sleep(0.5)  # 短等：read1 实时把 hi 读进 buffer
        out = jobs.job_output(job["id"])
        self.assertEqual(out["status"], "running")
        self.assertIn("hi", out["output"])
        out = jobs.job_output(job["id"], wait=5)
        self.assertEqual(out["status"], "done")
        self.assertEqual(out["exit_code"], 0)

    def test_list_summary(self):
        argv = [sys.executable, "-c", "print('x')"]
        job = jobs.start("python -c ...", self.tmp, argv, _kill_tree)
        jobs.job_output(job["id"], wait=5)
        lst = jobs.list_jobs()
        self.assertEqual(len(lst), 1)
        for k in ("id", "status", "command", "exit_code", "started"):
            self.assertIn(k, lst[0])

    def test_output_nonexistent_id(self):
        self.assertIsNone(jobs.job_output("j_nope"))
        self.assertIsNone(jobs.get_job("j_nope"))

    def test_kill_job(self):
        argv = [sys.executable, "-c", "import time; time.sleep(30)"]
        job = jobs.start("python sleep", self.tmp, argv, _kill_tree)
        time.sleep(0.2)
        out = jobs.kill_job(job["id"])
        self.assertEqual(out["status"], "killed")
        res = jobs.job_output(job["id"], wait=3)
        self.assertEqual(res["status"], "killed")

    def test_output_truncated(self):
        with mock.patch.object(jobs, "MAX_JOB_OUTPUT", 100):
            argv = [sys.executable, "-c", "print('x' * 1000)"]
            job = jobs.start("python -c ...", self.tmp, argv, _kill_tree)
            out = jobs.job_output(job["id"], wait=5)
        self.assertTrue(out["truncated"])


# ---------------------------------------------------------------- job 工具
class JobToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        with jobs._jobs_lock:
            jobs._jobs.clear()

    def tearDown(self):
        for j in jobs.list_jobs():
            if j["status"] == "running":
                jobs.kill_job(j["id"])
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _tools(self):
        return {t["name"]: t for t in jobs.build_job_tools()}

    def test_wait_float_and_clamp(self):
        captured = {}

        def fake_job_output(jid, wait=0):
            captured["wait"] = wait
            return {"id": jid, "status": "running", "exit_code": None, "command": "", "output": "", "truncated": False}

        tools_dict = self._tools()
        with mock.patch.object(jobs, "job_output", fake_job_output):
            tools_dict["job_output"]["execute"]({"id": "j_x", "wait": "0.5"}, None)
            self.assertEqual(captured["wait"], 0.5)
            tools_dict["job_output"]["execute"]({"id": "j_x", "wait": 99999}, None)
            self.assertEqual(captured["wait"], 60.0)
            tools_dict["job_output"]["execute"]({"id": "j_x", "wait": "abc"}, None)
            self.assertEqual(captured["wait"], 0.0)

    def test_job_output_validation(self):
        tools_dict = self._tools()
        res = tools_dict["job_output"]["execute"]({"id": ""}, None)
        self.assertTrue(res["isError"])
        res = tools_dict["job_output"]["execute"]({"id": "j_nope"}, None)
        self.assertTrue(res["isError"])
        self.assertIn("找不到", res["content"])

    def test_job_kill_validation_and_ended(self):
        tools_dict = self._tools()
        res = tools_dict["job_kill"]["execute"]({"id": ""}, None)
        self.assertTrue(res["isError"])
        res = tools_dict["job_kill"]["execute"]({"id": "j_nope"}, None)
        self.assertTrue(res["isError"])
        # 已结束的任务 → isError
        argv = [sys.executable, "-c", "print('x')"]
        job = jobs.start("python -c ...", self.tmp, argv, _kill_tree)
        jobs.job_output(job["id"], wait=5)
        res = tools_dict["job_kill"]["execute"]({"id": job["id"]}, None)
        self.assertTrue(res["isError"])
        self.assertIn("已结束", res["content"])


# ---------------------------------------------------------------- 挂载
class JobMountingTest(unittest.TestCase):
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

    def test_main_session_has_job_tools_unique(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        for n in ("job_list", "job_output", "job_kill"):
            self.assertIn(n, names)
        self.assertEqual(len(names), len(set(names)))

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        for n in ("job_list", "job_output", "job_kill"):
            self.assertNotIn(n, TOOL_NAMES)


if __name__ == "__main__":
    unittest.main(verbosity=2)
