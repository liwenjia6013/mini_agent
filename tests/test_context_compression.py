"""多级上下文压缩（token 估算 + L0/L1/L2 + 触发事件 + settings）用例。

无 API key 也能跑：确定性折叠路径不需要网络。有 key 的摘要路径用 mock 掉 llm.chat_once。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_context_compression.py
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(TESTS))
sys.path.insert(0, TESTS)

from mini_agent import Agent, estimate_messages_tokens, estimate_tokens  # noqa: E402
from mini_agent import web, web_server  # noqa: E402
from mini_agent.core import (  # noqa: E402
    L1_HEAD_TOKENS,
    L1_TAIL_TOKENS,
    L1_TRIGGER_TOKENS,
    WINDOW_DEFAULT,
    WINDOW_MAX,
    WINDOW_MIN,
    truncate_head,
    truncate_tail,
)
from test_mini_agent import FakeLLM, _delta  # noqa: E402


def _agent(window=8192, api_key="k", summarize=False):
    a = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": api_key, "model": "m"})
    a.context_window = window
    a.summarize = summarize
    return a


def _fill_plain(agent, turns=20, size=1000):
    big = "x" * size
    for _ in range(turns):
        agent.messages.append({"role": "user", "content": big})
        agent.messages.append({"role": "assistant", "content": big})


# ---------------------------------------------------------------- token 估算
class EstimationTest(unittest.TestCase):
    def test_empty_string(self):
        self.assertEqual(estimate_tokens(""), 0)

    def test_cjk(self):
        self.assertEqual(estimate_tokens("中文"), 2)            # ceil(2/1.5)=2
        self.assertEqual(estimate_tokens("中文内容"), 3)         # ceil(4/1.5)=3
        self.assertEqual(estimate_tokens("あいう"), 2)          # 平假名也算 CJK

    def test_non_cjk(self):
        self.assertEqual(estimate_tokens("abcd"), 1)            # 4/4=1
        self.assertEqual(estimate_tokens("hello"), 2)           # ceil(5/4)=2

    def test_mixed(self):
        self.assertEqual(estimate_tokens("中a"), 1)             # ceil(1/1.5 + 1/4)=1
        self.assertEqual(estimate_tokens("a中文b"), 2)          # ceil(2/1.5 + 2/4)=2

    def test_messages_use_ensure_ascii_false(self):
        """json.dumps 默认把 CJK 转义成 \\uXXXX 当 ASCII 高估；关掉后不膨胀。"""
        m = [{"role": "user", "content": "中文内容"}]
        as_false = estimate_tokens(json.dumps(m[0], ensure_ascii=False))
        as_true = estimate_tokens(json.dumps(m[0], ensure_ascii=True))
        self.assertEqual(estimate_messages_tokens(m), as_false)
        self.assertLess(as_false, as_true, "ensure_ascii=True 会膨胀 CJK")


class TruncateTest(unittest.TestCase):
    def test_truncate_head_and_tail(self):
        text = "0123456789" * 10  # 100 chars = 25 tokens
        self.assertEqual(truncate_head(text, 10), text[:40])   # 40 chars = 10 tokens
        self.assertEqual(truncate_tail(text, 10), text[-40:])
        self.assertEqual(truncate_head(text, 100), text)       # under budget → full
        self.assertEqual(truncate_tail(text, 100), text)
        self.assertEqual(truncate_head(text, 0), "")
        self.assertEqual(truncate_head("", 10), "")


# ---------------------------------------------------------------- 三级压缩
class CompressionTest(unittest.TestCase):
    def test_small_context_not_compressed(self):
        agent = _agent()
        agent.messages.append({"role": "user", "content": "hi"})
        agent.messages.append({"role": "assistant", "content": "hello"})
        before = list(agent.messages)
        self.assertIsNone(agent._compress_context())
        self.assertEqual(agent.messages, before)

    def test_compressed_event_fields_complete(self):
        agent = _agent()
        _fill_plain(agent)
        event = agent._compress_context()
        self.assertIsNotNone(event)
        self.assertEqual(event["type"], "context_compressed")
        for key in ("levels", "before_tokens", "after_tokens", "freed_tokens", "summarized", "at"):
            self.assertIn(key, event, key)
        self.assertIsInstance(event["levels"], list)
        self.assertIsInstance(event["before_tokens"], int)
        self.assertIsInstance(event["after_tokens"], int)
        self.assertIsInstance(event["freed_tokens"], int)
        self.assertIsInstance(event["summarized"], bool)
        self.assertIsInstance(event["at"], float)
        self.assertEqual(event["freed_tokens"], event["before_tokens"] - event["after_tokens"])
        json.dumps(event)  # 事件必须可序列化（跨平台）

    def test_system_prompt_and_newest_survive(self):
        agent = _agent()
        _fill_plain(agent)
        last = agent.history()[-1]["content"]
        agent._compress_context()
        self.assertEqual(agent.messages[0]["role"], "system")
        self.assertEqual(agent.history()[-1]["content"], last, "最新一条必须原样保留")

    def test_boundary_never_starts_with_tool(self):
        """分区边界对齐到 user：压缩后 messages[1] 是 user（折叠摘要或 L1 首条）。"""
        agent = _agent()
        big = "x" * 1000
        for i in range(10):
            agent.messages.append({"role": "user", "content": big})
            agent.messages.append({"role": "assistant", "content": None,
                                   "tool_calls": [{"id": f"c{i}", "type": "function",
                                                    "function": {"name": "read", "arguments": "{}"}}]})
            agent.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": big})
            agent.messages.append({"role": "assistant", "content": big})
        agent._compress_context()
        self.assertEqual(agent.messages[1]["role"], "user", "边界必须对齐到 user")
        # 无孤儿 tool：每个 tool 前必是其 assistant tool_calls 父消息
        for idx, m in enumerate(agent.messages[1:], start=1):
            if m.get("role") == "tool":
                self.assertEqual(agent.messages[idx - 1].get("role"), "assistant")
                self.assertIn("tool_calls", agent.messages[idx - 1])

    def test_l1_truncates_oversized_tool(self):
        agent = _agent()
        huge = "y" * 50000  # 12500 tokens，远超 2048 阈值
        big = "x" * 1000
        for i in range(3):
            agent.messages.append({"role": "user", "content": big})
            agent.messages.append({"role": "assistant", "content": None,
                                   "tool_calls": [{"id": f"c{i}", "type": "function",
                                                    "function": {"name": "read", "arguments": "{}"}}]})
            agent.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": huge})
            agent.messages.append({"role": "assistant", "content": big})
        event = agent._compress_context()
        self.assertIn(1, event["levels"])
        truncated = [m for m in agent.messages if m.get("role") == "tool" and "工具输出已截断" in (m.get("content") or "")]
        self.assertTrue(truncated, "超大 tool 结果应被 L1 截断")
        for m in truncated:
            self.assertIn("省略约", m["content"])

    def test_l1_small_tool_not_truncated(self):
        agent = _agent()
        msg = {"role": "tool", "tool_call_id": "c", "content": "small output"}
        out, changed = agent._l1_truncate(msg)
        self.assertFalse(changed)
        self.assertEqual(out, msg)

    def test_l1_direct_truncation_shape(self):
        """单条 tool > 2048 → 头 1024 + 标记 + 尾 1024；估算值明显下降。"""
        agent = _agent()
        content = "z" * 9000  # 2250 tokens
        out, changed = agent._l1_truncate({"role": "tool", "content": content})
        self.assertTrue(changed)
        self.assertIn("工具输出已截断", out["content"])
        self.assertIn("省略约", out["content"])
        self.assertLessEqual(estimate_tokens(truncate_head(content, L1_HEAD_TOKENS)), L1_HEAD_TOKENS)
        self.assertLess(estimate_tokens(out["content"]), estimate_tokens(content))

    def test_l2_deterministic_fold_without_key(self):
        agent = _agent(api_key="")  # 无 key → 确定性折叠
        _fill_plain(agent)
        event = agent._compress_context()
        self.assertFalse(event["summarized"])
        self.assertIn(2, event["levels"])
        self.assertEqual(agent.messages[1]["role"], "user")
        self.assertEqual(agent.messages[1]["content"], "[更早的对话已压缩]")

    def test_l2_fold_when_summarize_disabled_even_with_key(self):
        agent = _agent(api_key="k", summarize=False)
        _fill_plain(agent)
        event = agent._compress_context()
        self.assertFalse(event["summarized"])
        self.assertEqual(agent.messages[1]["content"], "[更早的对话已压缩]")

    def test_l2_llm_summary_with_key_and_summarize(self):
        agent = _agent(api_key="k", summarize=True)
        _fill_plain(agent)
        with mock.patch("mini_agent.llm.chat_once", return_value="这是滚动摘要") as m:
            event = agent._compress_context()
        self.assertTrue(m.called, "summarize=true 且有 key 必须走 chat_once")
        self.assertTrue(event["summarized"])
        self.assertIn(2, event["levels"])
        self.assertEqual(agent.messages[1]["role"], "user")
        self.assertIn("[更早对话摘要]", agent.messages[1]["content"])
        self.assertIn("这是滚动摘要", agent.messages[1]["content"])

    def test_l2_summary_failure_falls_back_to_fold(self):
        agent = _agent(api_key="k", summarize=True)
        _fill_plain(agent)
        with mock.patch("mini_agent.llm.chat_once", side_effect=RuntimeError("boom")):
            event = agent._compress_context()
        self.assertFalse(event["summarized"])
        self.assertEqual(agent.messages[1]["content"], "[更早的对话已压缩]")

    def test_huge_tool_gets_close_to_target(self):
        """有超大 tool 输出时压缩后应明显低于触发阈值（压回≈50% 目标）。"""
        agent = _agent(window=8192)
        huge = "y" * 50000
        big = "x" * 1000
        for i in range(3):
            agent.messages.append({"role": "user", "content": big})
            agent.messages.append({"role": "assistant", "content": None,
                                   "tool_calls": [{"id": f"c{i}", "type": "function",
                                                    "function": {"name": "read", "arguments": "{}"}}]})
            agent.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": huge})
            agent.messages.append({"role": "assistant", "content": big})
        event = agent._compress_context()
        self.assertGreater(event["freed_tokens"], 0)
        self.assertLess(event["after_tokens"], event["before_tokens"])
        self.assertLessEqual(event["after_tokens"], int(8192 * 0.8), "超大 tool 场景应压回触发阈值以内")


# ---------------------------------------------------------------- run() 事件接线
class RunEventsTest(unittest.TestCase):
    def test_run_emits_usage_and_compression(self):
        fake = FakeLLM([[_delta({"content": "ok"}), _delta({}, "stop")]])
        try:
            agent = Agent(model={"base_url": fake.base_url, "api_key": "test", "model": "fake"}, tools=[])
            agent.context_window = 8192
            _fill_plain(agent)  # 预置超长历史，run() 第一轮就触发压缩
            events = list(agent.run("hello"))
        finally:
            fake.close()
        kinds = [e["type"] for e in events]
        self.assertIn("context_compressed", kinds)
        self.assertIn("context_usage", kinds)
        usage = [e for e in events if e["type"] == "context_usage"]
        self.assertTrue(usage)
        for u in usage:
            self.assertIn("current_tokens", u)
            self.assertIn("window_tokens", u)
            self.assertEqual(u["window_tokens"], 8192)

    def test_usage_event_shape(self):
        agent = _agent()
        agent.messages.append({"role": "user", "content": "hi"})
        u = agent._usage_event()
        self.assertEqual(u["type"], "context_usage")
        self.assertIsInstance(u["current_tokens"], int)
        self.assertIsInstance(u["window_tokens"], int)


# ---------------------------------------------------------------- settings / web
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


class SettingsWebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings_path = os.path.join(self.tmp.name, "settings.json")
        self.sessions_dir = os.path.join(self.tmp.name, "sessions")
        web.SETTINGS_PATH = self.settings_path
        web.SESSIONS_DIR = self.sessions_dir
        web._disk_meta.clear()
        with web._sessions_lock:
            web._sessions.clear()
        self.port = _free_port()
        self.server = web_server.serve("127.0.0.1", self.port, self.tmp.name)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        with web._sessions_lock:
            web._sessions.clear()
        web._disk_meta.clear()
        web.SETTINGS_PATH = os.path.expanduser("~/.mini_agent/settings.json")
        web.SESSIONS_DIR = os.path.join(os.path.dirname(web.SETTINGS_PATH), "sessions")
        self.tmp.cleanup()

    def test_context_window_default_and_range(self):
        s = _get(self.port, "/api/settings")
        self.assertEqual(s["context_window"], WINDOW_DEFAULT)
        self.assertIs(s["summarize"], False)

        # 合法写入
        status, _ = _post(self.port, "/api/settings", {"context_window": 100000})
        self.assertEqual(status, 200)
        self.assertEqual(_get(self.port, "/api/settings")["context_window"], 100000)

        # 越界 → 400
        self.assertEqual(_post(self.port, "/api/settings", {"context_window": WINDOW_MIN - 1})[0], 400)
        self.assertEqual(_post(self.port, "/api/settings", {"context_window": WINDOW_MAX + 1})[0], 400)

    def test_summarize_bool_roundtrip(self):
        self.assertEqual(_post(self.port, "/api/settings", {"summarize": True})[0], 200)
        self.assertIs(_get(self.port, "/api/settings")["summarize"], True)
        self.assertEqual(_post(self.port, "/api/settings", {"summarize": False})[0], 200)
        self.assertIs(_get(self.port, "/api/settings")["summarize"], False)

    def test_session_info_has_nested_context(self):
        status, created = _post(self.port, "/api/sessions", {"cwd": self.tmp.name})
        self.assertEqual(status, 201)
        state = _get(self.port, "/api/state")
        sess = next(s for s in state["sessions"] if s["id"] == created["session"]["id"])
        self.assertIn("context", sess)
        self.assertIsInstance(sess["context"]["current_tokens"], int)
        self.assertEqual(sess["context"]["window_tokens"], WINDOW_DEFAULT)

    def test_settings_csrf_guard(self):
        self.assertEqual(_post(self.port, "/api/settings", {"context_window": 100000}, header=False)[0], 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)
