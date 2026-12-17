"""MCP stdio 客户端用例（用 fake MCP server 真子进程）。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_mcp.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)

from mini_agent import mcp, web  # noqa: E402
from mini_agent.tools import TOOL_NAMES  # noqa: E402

# 读 stdin 行 → 回 initialize / tools/list / tools/call；可选 argv[1] 写 PID（测缓存）
SERVER = r'''
import sys, json, os
pid_file = sys.argv[1] if len(sys.argv) > 1 else ""
if pid_file:
    with open(pid_file, "a") as fh:
        fh.write(str(os.getpid()) + "\n")
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    if "id" not in msg or not isinstance(msg.get("id"), int):
        continue
    rid = msg["id"]
    method = msg.get("method")
    if method == "initialize":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":"2024-11-05","capabilities":{"tools":{}},"serverInfo":{"name":"calc","version":"1"}}}), flush=True)
    elif method == "tools/list":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"tools":[
            {"name":"add","description":"add numbers","inputSchema":{"type":"object","properties":{"a":{"type":"number"},"b":{"type":"number"}},"required":["a","b"]}},
            {"name":"upper","description":"uppercase","inputSchema":{"type":"object","properties":{"s":{"type":"string"}},"required":["s"]}}
        ]}}), flush=True)
    elif method == "tools/call":
        p = msg.get("params", {})
        name = p.get("name")
        args = p.get("arguments", {})
        if name == "add":
            text = str(int(args.get("a", 0)) + int(args.get("b", 0)))
        else:
            text = str(args.get("s", "")).upper()
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"content":[{"type":"text","text":text}]}}), flush=True)
'''

# 返回 isError 的 server（tools/call 对 add 返回 isError）
SERVER_ISERROR = r'''
import sys, json
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    msg = json.loads(line)
    if "id" not in msg or not isinstance(msg.get("id"), int): continue
    rid = msg["id"]
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":"2024-11-05","capabilities":{},"serverInfo":{}}}), flush=True)
    elif m == "tools/list":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"tools":[{"name":"boom","description":"d","inputSchema":{"type":"object","properties":{}}}]}}), flush=True)
    elif m == "tools/call":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"isError":True,"content":[{"type":"text","text":"boom failed"}]}}), flush=True)
'''

# 返回 JSON-RPC error 的 server
SERVER_RPCERR = r'''
import sys, json
for line in sys.stdin:
    line = line.strip()
    if not line: continue
    msg = json.loads(line)
    if "id" not in msg or not isinstance(msg.get("id"), int): continue
    rid = msg["id"]
    m = msg.get("method")
    if m == "initialize":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"protocolVersion":"2024-11-05","capabilities":{},"serverInfo":{}}}), flush=True)
    elif m == "tools/list":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"result":{"tools":[{"name":"x","description":"d","inputSchema":{"type":"object","properties":{}}}]}}), flush=True)
    elif m == "tools/call":
        print(json.dumps({"jsonrpc":"2.0","id":rid,"error":{"code":-1,"message":"bad call"}}), flush=True)
'''


def _write_server(tmp, body):
    path = os.path.join(tmp, "server.py")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    return path


def _write_mcp_json(tmp, name, command, args, enabled=True):
    cfg = {"servers": {name: {"command": command, "args": args, "enabled": enabled}}}
    with open(os.path.join(tmp, "mcp.json"), "w", encoding="utf-8") as fh:
        json.dump(cfg, fh)


def _close_all_clients():
    with mcp._clients_lock:
        entries = list(mcp._clients.values())
        mcp._clients.clear()
    for e in entries:
        e["client"].close()


# ---------------------------------------------------------------- load_servers / sanitize
class LoadServersTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_load_servers_normal(self):
        _write_mcp_json(self.tmp, "calc", "python", ["x.py"])
        servers = mcp.load_servers(self.tmp)
        self.assertEqual(servers["calc"]["command"], "python")

    def test_load_servers_missing_bad_non_dict(self):
        self.assertEqual(mcp.load_servers(self.tmp), {})  # 无文件
        with open(os.path.join(self.tmp, "mcp.json"), "w") as fh:
            fh.write("{bad json")
        self.assertEqual(mcp.load_servers(self.tmp), {})  # 坏 JSON
        with open(os.path.join(self.tmp, "mcp.json"), "w") as fh:
            json.dump({"servers": "not-a-dict"}, fh)
        self.assertEqual(mcp.load_servers(self.tmp), {})  # servers 非 dict

    def test_build_skips_disabled_and_missing_command(self):
        script = _write_server(self.tmp, SERVER)
        with open(os.path.join(self.tmp, "mcp.json"), "w", encoding="utf-8") as fh:
            json.dump({"servers": {
                "off": {"command": sys.executable, "args": [script], "enabled": False},
                "nocmd": {"args": [script]},  # 缺 command
            }}, fh)
        self.assertEqual(mcp.build_mcp_tools(self.tmp), [])

    def test_sanitize(self):
        self.assertEqual(mcp._sanitize("mcp__calc__add"), "mcp__calc__add")
        self.assertEqual(mcp._sanitize("a b-c.d"), "a_b-c_d")
        self.assertEqual(mcp._sanitize("123abc"), "t_123abc")
        self.assertEqual(len(mcp._sanitize("x" * 100)), 64)


# ---------------------------------------------------------------- fake server（真子进程）
class FakeServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        _close_all_clients()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_handshake_and_list_tools(self):
        script = _write_server(self.tmp, SERVER)
        _write_mcp_json(self.tmp, "calc", sys.executable, [script])
        tools = mcp.build_mcp_tools(self.tmp)
        names = {t["name"] for t in tools}
        self.assertEqual(names, {"mcp__calc__add", "mcp__calc__upper"})
        add = next(t for t in tools if t["name"] == "mcp__calc__add")
        self.assertEqual(add["description"], "add numbers")
        self.assertEqual(add["parameters"]["required"], ["a", "b"])

    def test_call_tool(self):
        script = _write_server(self.tmp, SERVER)
        _write_mcp_json(self.tmp, "calc", sys.executable, [script])
        tools = {t["name"]: t for t in mcp.build_mcp_tools(self.tmp)}
        res = tools["mcp__calc__add"]["execute"]({"a": 3, "b": 4}, None)
        self.assertNotIn("isError", res)
        self.assertEqual(res["content"], "7")
        res = tools["mcp__calc__upper"]["execute"]({"s": "hi"}, None)
        self.assertEqual(res["content"], "HI")

    def test_call_tool_iserror_passthrough(self):
        script = _write_server(self.tmp, SERVER_ISERROR)
        _write_mcp_json(self.tmp, "calc", sys.executable, [script])
        tools = {t["name"]: t for t in mcp.build_mcp_tools(self.tmp)}
        res = tools["mcp__calc__boom"]["execute"]({}, None)
        self.assertTrue(res["isError"])
        self.assertEqual(res["content"], "boom failed")

    def test_call_tool_jsonrpc_error(self):
        script = _write_server(self.tmp, SERVER_RPCERR)
        _write_mcp_json(self.tmp, "calc", sys.executable, [script])
        tools = {t["name"]: t for t in mcp.build_mcp_tools(self.tmp)}
        res = tools["mcp__calc__x"]["execute"]({}, None)
        self.assertTrue(res["isError"])
        self.assertIn("MCP 调用失败", res["content"])

    def test_dead_server_call_iserror(self):
        script = _write_server(self.tmp, SERVER)
        _write_mcp_json(self.tmp, "calc", sys.executable, [script])
        tools = mcp.build_mcp_tools(self.tmp)
        with mcp._clients_lock:
            entry = next(iter(mcp._clients.values()))
            proc = entry["client"].proc
        proc.terminate()
        proc.wait(timeout=5)
        add = next(t for t in tools if t["name"] == "mcp__calc__add")
        res = add["execute"]({"a": 1, "b": 2}, None)
        self.assertTrue(res["isError"])

    def test_cache_one_process(self):
        pid_file = os.path.join(self.tmp, "pids.txt")
        script = _write_server(self.tmp, SERVER)
        _write_mcp_json(self.tmp, "calc", sys.executable, [script, pid_file])
        mcp.build_mcp_tools(self.tmp)
        mcp.build_mcp_tools(self.tmp)  # 第二次应复用缓存，不再 spawn
        with open(pid_file) as fh:
            pids = [l for l in fh.read().splitlines() if l]
        self.assertEqual(len(pids), 1, "同配置 build 两次只应起一个子进程")


# ---------------------------------------------------------------- 挂载
class McpMountingTest(unittest.TestCase):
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
        _close_all_clients()
        with web._sessions_lock:
            web._sessions.clear()
        with web._groups_lock:
            web._groups.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = self._orig_settings
        web.SESSIONS_DIR = self._orig_sessions_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_no_mcp_json_no_mcp_tools(self):
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        self.assertFalse(any(n.startswith("mcp__") for n in names))

    def test_with_mcp_json_main_session_has_tools(self):
        script = _write_server(self.tmp, SERVER)
        _write_mcp_json(self.tmp, "calc", sys.executable, [script])
        session = web._new_session(self.tmp)
        names = [t["name"] for t in session.agent.tools]
        self.assertIn("mcp__calc__add", names)
        self.assertIn("mcp__calc__upper", names)

    def test_tool_names_still_seven(self):
        self.assertEqual(len(TOOL_NAMES), 7)
        self.assertFalse(any(n.startswith("mcp__") for n in TOOL_NAMES))


if __name__ == "__main__":
    unittest.main(verbosity=2)
