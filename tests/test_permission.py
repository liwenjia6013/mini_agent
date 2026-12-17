"""权限控制：四档 permission_mode（full / workspace / ask / deny）用例。

覆盖：permission.decide 决策表、in_workspace / resolve_path 边界、Agent 门禁（_execute_tool）、
群聊审批 payload、settings 下发/校验/实时生效、前端静态（下拉 / 无 askShell 残留）。

无 API key：门禁走纯函数 + Agent._execute_tool 直接调用；settings 走本地 HTTP loopback。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_permission.py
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
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)
sys.path.insert(0, TESTS)

from mini_agent import groups as groups_mod  # noqa: E402
from mini_agent import permission as perm_mod  # noqa: E402
from mini_agent import web, web_server  # noqa: E402
from mini_agent.core import Agent  # noqa: E402
from mini_agent.permission import MODES, decide, in_workspace, resolve_path  # noqa: E402

APP_JS = os.path.join(ROOT, "mini_agent", "web", "app.js")
INDEX_HTML = os.path.join(ROOT, "mini_agent", "web", "index.html")


def _post(port: int, path: str, payload: dict, header: bool = True) -> tuple[int, dict]:
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **({"X-Mini-Agent": "1"} if header else {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read() or b"{}")


def _get(port: int, path: str) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
        return json.loads(resp.read())


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------------------------------------------------------------- 决策表纯函数
class PermissionDecideTest(unittest.TestCase):
    def test_full_mode_allows_gated(self):
        for name in ("write", "edit", "bash"):
            self.assertEqual(decide("full", name, {}, "/w"), "allow", name)

    def test_deny_mode_denies_gated(self):
        for name in ("write", "edit", "bash"):
            self.assertEqual(decide("deny", name, {}, "/w"), "deny", name)

    def test_ask_mode_asks_gated(self):
        for name in ("write", "edit", "bash"):
            self.assertEqual(decide("ask", name, {}, "/w"), "ask", name)

    def test_workspace_write_edit_inside_outside(self):
        # 区内 write/edit → allow
        self.assertEqual(decide("workspace", "write", {"path": "a.txt"}, "/w"), "allow")
        self.assertEqual(decide("workspace", "edit", {"path": "sub/a.txt"}, "/w"), "allow")
        # 区外（../ 或绝对路径）→ ask
        self.assertEqual(decide("workspace", "write", {"path": "../a.txt"}, "/w"), "ask")
        self.assertEqual(decide("workspace", "write", {"path": "/tmp/x.txt"}, "/w"), "ask")
        # bash 永远 ask（无法可靠判路径）
        self.assertEqual(decide("workspace", "bash", {"command": "ls"}, "/w"), "ask")

    def test_non_gated_tools_always_allow(self):
        for name in ("read", "grep", "find", "ls", "webfetch", "delegate_work"):
            for mode in MODES:
                self.assertEqual(decide(mode, name, {}, "/w"), "allow", (mode, name))

    def test_unknown_or_empty_mode_allows(self):
        self.assertEqual(decide("", "write", {"path": "a"}, "/w"), "allow")
        self.assertEqual(decide("bogus", "bash", {"command": "x"}, "/w"), "allow")
        self.assertEqual(decide(None, "write", {"path": "a"}, "/w"), "allow")

    def test_resolve_path(self):
        self.assertEqual(resolve_path("/w", "a.txt"), os.path.abspath("/w/a.txt"))
        self.assertEqual(resolve_path("/w", "sub/a.txt"), os.path.abspath("/w/sub/a.txt"))
        self.assertEqual(resolve_path("/w", "/abs/x.txt"), os.path.abspath("/abs/x.txt"))
        self.assertEqual(resolve_path("/w", "../x.txt"), os.path.abspath("/x.txt"))
        self.assertEqual(resolve_path("/w", ""), os.path.abspath("/w"))
        self.assertEqual(resolve_path("/w", "~/x.txt"), os.path.expanduser("~/x.txt"))

    def test_in_workspace_boundaries(self):
        self.assertTrue(in_workspace("/w/a.txt", "/w"))
        self.assertTrue(in_workspace("/w/sub/a.txt", "/w"))
        self.assertFalse(in_workspace("/w2/a.txt", "/w"))          # 邻居前缀 /w2 不在 /w 内
        self.assertFalse(in_workspace("/tmp/ws-x/a.txt", "/tmp/ws"))  # 前缀 /tmp/ws-x 不等于 /tmp/ws
        self.assertFalse(in_workspace("/a.txt", "/w"))
        self.assertFalse(in_workspace("/w/../a.txt", "/w"))        # 解析后落在 /a.txt

    def test_in_workspace_cross_drive(self):
        # Windows 跨盘符 commonpath 抛 ValueError → 视为区外（macOS 上用 patch 触发该分支）
        with mock.patch("os.path.commonpath", side_effect=ValueError("different drive")):
            self.assertFalse(in_workspace("C:\\x\\a.txt", "D:\\x"))


# ---------------------------------------------------------------- Agent 门禁
class AgentGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        with open(os.path.join(self.tmp, "readme.txt"), "w", encoding="utf-8") as fh:
            fh.write("hello read\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _agent(self, mode="", approve=None):
        return Agent(
            model={"api_key": "", "base_url": "", "model": "x"},
            cwd=self.tmp,
            permission_mode=mode,
            approve=approve,
        )

    def _run(self, agent, name, raw_args):
        return agent._execute_tool(name, raw_args, threading.Event())

    def test_deny_refuses_write_edit_bash(self):
        a = self._agent("deny")
        for name, raw in (("write", '{"path":"a.txt","content":"x"}'),
                          ("edit", '{"path":"readme.txt","oldText":"hello","newText":"bye"}'),
                          ("bash", '{"command":"echo hi"}')):
            r = self._run(a, name, raw)
            self.assertTrue(r["isError"], name)
            self.assertIn("全禁止", r["content"], name)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "a.txt")))

    def test_deny_reads_normally(self):
        a = self._agent("deny")
        r = self._run(a, "read", '{"path":"readme.txt"}')
        self.assertFalse(r.get("isError"), r)
        self.assertIn("hello read", r["content"])

    def test_ask_write_declined_is_error(self):
        calls = []
        a = self._agent("ask", approve=lambda n, args: (calls.append(n), False)[1])
        r = self._run(a, "write", '{"path":"x.txt","content":"x"}')
        self.assertTrue(r["isError"])
        self.assertIn("declined", r["content"])
        self.assertEqual(calls, ["write"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "x.txt")))

    def test_ask_write_approved_executes(self):
        calls = []
        a = self._agent("ask", approve=lambda n, args: (calls.append(n), True)[1])
        r = self._run(a, "write", '{"path":"y.txt","content":"hi"}')
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(calls, ["write"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "y.txt")))

    def test_ask_bash_prompts_once(self):
        calls = []
        a = self._agent("ask", approve=lambda n, args: (calls.append((n, args)), True)[1])
        r = self._run(a, "bash", '{"command":"echo hi"}')
        self.assertFalse(r.get("isError"), r)
        self.assertEqual([c[0] for c in calls], ["bash"], "bash 只该被问一次，别双弹")

    def test_workspace_inside_writes_without_approve(self):
        calls = []
        a = self._agent("workspace", approve=lambda n, args: (calls.append(n), True)[1])
        r = self._run(a, "write", '{"path":"in.txt","content":"hi"}')
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(calls, [], "工作区内 write 不该弹审批")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "in.txt")))

    def test_workspace_outside_asks(self):
        calls = []
        a = self._agent("workspace", approve=lambda n, args: (calls.append(n), False)[1])
        outside = os.path.join(os.path.dirname(self.tmp), "out.txt")
        r = self._run(a, "write", json.dumps({"path": outside, "content": "hi"}))
        self.assertTrue(r["isError"])
        self.assertEqual(calls, ["write"])
        self.assertFalse(os.path.exists(outside))

    def test_full_never_approves(self):
        calls = []
        a = self._agent("full", approve=lambda n, args: (calls.append(n), False)[1])
        r = self._run(a, "write", '{"path":"f.txt","content":"hi"}')
        self.assertFalse(r.get("isError"), r)
        r2 = self._run(a, "bash", '{"command":"echo hi"}')
        self.assertFalse(r2.get("isError"), r2)
        self.assertEqual(calls, [], "full 模式任何工具都不该弹审批")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "f.txt")))

    def test_empty_mode_unchanged(self):
        calls = []
        a = self._agent("", approve=lambda n, args: (calls.append(n), True)[1])
        r = self._run(a, "write", '{"path":"e.txt","content":"hi"}')
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(calls, [], "permission_mode 为空 → 无门禁，write 直接执行")
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "e.txt")))


# ---------------------------------------------------------------- 群聊审批 payload
class GroupApproveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_group_approve_sets_tool_and_path(self):
        g = groups_mod.GroupSession(self.tmp, "g_12345678", "g", self.tmp, ["b_00000000"])
        g.approve_shell = True
        done = {}

        def run():
            done["ok"] = g._approve("write", {"path": "sub/out.txt"})

        t = threading.Thread(target=run, daemon=True)
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline and g.approval is None:
            time.sleep(0.01)
        self.assertIsNotNone(g.approval, "群聊 write 没产生审批请求")
        self.assertEqual(g.approval.tool, "write")
        self.assertIn("sub/out.txt", g.approval.command)
        g.approval.allow = True
        g.approval.done.set()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertTrue(done["ok"])


# ---------------------------------------------------------------- settings 集成
class SettingsWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        self.sessions_dir = os.path.join(self.tmp.name, "sessions")
        web.SETTINGS_PATH = self.settings_path
        web.SESSIONS_DIR = self.sessions_dir
        web._disk_meta.clear()

        model = {"base_url": "", "api_key": "", "model": "x"}
        self.original_model_config = web._model_config
        web._model_config = lambda: model
        self.explicit = web._new_session(self.tmp.name, dict(model))

        self.port = _free_port()
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        web._model_config = self.original_model_config
        self.server.shutdown()
        self.server.server_close()
        with web._sessions_lock:
            web._sessions.clear()
        self.tmp.cleanup()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        web._disk_meta.clear()

    def test_settings_get_default_is_ask(self):
        shown = _get(self.port, "/api/settings")
        self.assertEqual(shown["permission_mode"], "ask")

    def test_settings_post_roundtrip_all_modes(self):
        for mode in MODES:
            status, _ = _post(self.port, "/api/settings", {"permission_mode": mode})
            self.assertEqual(status, 200, mode)
            self.assertEqual(_get(self.port, "/api/settings")["permission_mode"], mode)
            # _apply_settings 后 live session 的 agent 跟着变
            self.assertEqual(self.explicit.agent.permission_mode, mode)
            self.assertEqual(_get(self.port, "/api/state")["permissionMode"], mode)

    def test_settings_post_invalid_mode_400(self):
        self.assertEqual(_post(self.port, "/api/settings", {"permission_mode": "super"})[0], 400)
        self.assertEqual(_post(self.port, "/api/settings", {"permission_mode": "FULL"})[0], 400)

    def test_old_settings_without_permission_mode_reads_ask(self):
        with open(self.settings_path, "w", encoding="utf-8") as fh:
            json.dump({"model": "m9"}, fh)
        self.assertEqual(web._settings()["permission_mode"], "ask")

    def test_approval_payload_has_tool_and_path(self):
        self.explicit.agent.permission_mode = "ask"
        self.explicit.approve_shell = True

        def run():
            self.explicit.agent._execute_tool(
                "write", json.dumps({"path": "out.txt", "content": "x"}), threading.Event())

        t = threading.Thread(target=run, daemon=True)
        t.start()
        deadline = time.time() + 5
        while time.time() < deadline and self.explicit.approval is None:
            time.sleep(0.01)
        self.assertIsNotNone(self.explicit.approval, "write 没产生审批请求")
        self.assertEqual(self.explicit.approval.tool, "write")
        self.assertIn("out.txt", self.explicit.approval.command)
        # /api/approval 下发 tool 字段
        data = _get(self.port, f"/api/approval?session={self.explicit.id}")
        self.assertEqual(data["approval"]["tool"], "write")
        self.assertIn("out.txt", data["approval"]["command"])

        self.explicit.approval.allow = False
        self.explicit.approval.done.set()
        t.join(timeout=5)
        self.assertFalse(t.is_alive())

    def test_approve_shell_false_auto_approves(self):
        self.explicit.agent.permission_mode = "ask"
        self.explicit.approve_shell = False
        r = self.explicit.agent._execute_tool(
            "write", json.dumps({"path": "c.txt", "content": "x"}), threading.Event())
        self.assertFalse(r.get("isError"), r)
        self.assertIsNone(self.explicit.approval, "approve_shell=False 时不该挂审批")
        self.assertTrue(os.path.exists(os.path.join(self.tmp.name, "c.txt")))


# ---------------------------------------------------------------- 前端静态
class FrontendStaticTest(unittest.TestCase):
    def test_index_html_permission_mode_select(self):
        with open(INDEX_HTML, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn('id="setPermissionMode"', src)
        for value in ("ask", "workspace", "full", "deny"):
            self.assertIn(f'<option value="{value}"', src, value)
        # 旧 checkbox 已移除
        self.assertNotIn("setAskShell", src)
        self.assertNotIn("askShell", src)

    def test_app_js_approval_question_and_no_residue(self):
        with open(APP_JS, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("function approvalQuestion(tool, group)", src)
        self.assertIn('tool === "write" || tool === "edit"', src)
        self.assertIn("The agent wants to modify a file", src)
        self.assertIn('$("setPermissionMode").value = s.permission_mode || "ask"', src)
        self.assertIn("body.permission_mode = $(\"setPermissionMode\").value", src)
        # 旧 askShell 路径无残留
        self.assertNotIn("setAskShell", src)
        self.assertNotIn("syncAskShell", src)
        self.assertNotIn("askShell", src)
        self.assertNotIn("approveShell", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
