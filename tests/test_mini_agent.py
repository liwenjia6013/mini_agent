"""End-to-end check: a fake OpenAI-compatible SSE server drives the real agent loop,
so SSE parsing, tool_call reassembly, tool execution and history bookkeeping are all
exercised without a network or an API key.  Run: python -m pytest -q  (or python tests/test_mini_agent.py)
"""
from __future__ import annotations

import json
import locale
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mini_agent import (  # noqa: E402
    Agent,
    ToolContext,
    create_bash_tool,
    create_edit_tool,
    create_read_tool,
    create_write_tool,
    normalize_base_url,
)
from mini_agent.core import MAX_CONTEXT_CHARS  # noqa: E402


def _sse(chunks: list[dict]) -> bytes:
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return body.encode()


def _delta(delta: dict, finish: str | None = None) -> dict:
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


class FakeLLM:
    """Serves scripted responses in order; records the request bodies it received."""

    def __init__(self, scripts: list[list[dict]]):
        self.scripts = list(scripts)
        self.requests: list[dict] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append({"path": self.path, "body": payload})
                body = _sse(fake.scripts.pop(0) if fake.scripts else [_delta({"content": ""}, "stop")])
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # silence stderr noise
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class LoopTest(unittest.TestCase):
    def test_a_context_that_outgrows_the_window_is_trimmed(self):
        """Sessions persist, so an over-long history must heal itself or the chat is bricked."""
        agent = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": "k", "model": "m"})
        big = "x" * 20_000
        for _ in range(40):  # ~800k chars, well past the budget
            agent.messages.append({"role": "user", "content": big})
            agent.messages.append({"role": "assistant", "content": big})

        dropped = agent._trim_context()
        self.assertGreater(dropped, 0)
        self.assertLessEqual(sum(len(json.dumps(m)) for m in agent.messages), MAX_CONTEXT_CHARS)
        self.assertEqual(agent.messages[0]["role"], "system", "the system prompt must survive")
        self.assertEqual(agent.history()[-1]["content"], big, "the newest message must survive")

    def test_trimming_never_leaves_an_orphaned_tool_result(self):
        """A kept suffix starting with a tool message is rejected by every OpenAI-style API."""
        agent = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": "k", "model": "m"})
        big = "x" * 20_000
        for i in range(20):
            agent.messages.append({"role": "user", "content": big})
            # an assistant tool_call immediately followed by its result — an inseparable pair
            agent.messages.append({"role": "assistant", "content": None,
                                   "tool_calls": [{"id": f"c{i}", "type": "function",
                                                   "function": {"name": "read", "arguments": "{}"}}]})
            agent.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": big})
            agent.messages.append({"role": "assistant", "content": big})

        agent._trim_context()
        self.assertNotEqual(agent.messages[1]["role"], "tool", "orphaned tool result at the boundary")

    def test_trimming_keeps_a_small_context_untouched(self):
        agent = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": "k", "model": "m"})
        agent.messages.append({"role": "user", "content": "hi"})
        agent.messages.append({"role": "assistant", "content": "hello"})
        before = list(agent.messages)
        self.assertEqual(agent._trim_context(), 0)
        self.assertEqual(agent.messages, before)

    def test_tool_call_round_trip(self):
        fake = FakeLLM(
            [
                # turn 1: split a tool call across chunks, index 0
                [
                    _delta({"content": "checking…"}),
                    _delta({"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "echo", "arguments": '{"text":'}}]}),
                    _delta({"tool_calls": [{"index": 0, "function": {"arguments": '"hi"}'}}]}),
                    _delta({}, "tool_calls"),
                ],
                # turn 2: plain answer
                [_delta({"reasoning_content": "think"}), _delta({"content": "all done"}), _delta({}, "stop")],
            ]
        )
        seen: list[dict] = []

        def echo(args, ctx):
            seen.append(args)
            return {"content": f"echo:{args['text']}"}

        try:
            agent = Agent(
                model={"base_url": fake.base_url, "api_key": "test", "model": "fake"},
                tools=[{"name": "echo", "description": "echo", "parameters": {"type": "object"}, "execute": echo}],
                cwd=tempfile.gettempdir(),
            )
            events = list(agent.run("say hi"))
        finally:
            fake.close()

        kinds = [e["type"] for e in events]
        self.assertEqual(kinds[0], "agent_start")
        self.assertEqual(kinds[-1], "agent_end")
        self.assertEqual(events[-1]["reason"], "finished")
        self.assertIn("text_delta", kinds)
        self.assertIn("thinking_delta", kinds)
        self.assertIn("tool_start", kinds)
        self.assertIn("tool_end", kinds)
        self.assertEqual(seen, [{"text": "hi"}])
        self.assertTrue(fake.requests[0]["path"].endswith("/v1/chat/completions"))
        self.assertEqual([m["role"] for m in agent.history()], ["system", "user", "assistant", "tool", "assistant"])
        self.assertEqual(agent.history()[3]["content"], "echo:hi")
        self.assertEqual(agent.history()[3]["tool_call_id"], "call_a")

    def test_abort_mid_run(self):
        fake = FakeLLM([[_delta({"content": "x"})] * 3])
        try:
            agent = Agent(model={"base_url": fake.base_url, "api_key": "test", "model": "fake"}, tools=[])
            agent.abort()  # pre-armed: run must stop before the first turn
            events = list(agent.run("hi"))
        finally:
            fake.close()
        self.assertEqual(events[-1], {"type": "agent_end", "reason": "aborted"})
        self.assertFalse(agent.is_running())


class ToolsTest(unittest.TestCase):
    def ctx(self, cwd):
        return ToolContext(cwd=cwd, abort=threading.Event())

    def test_read_write_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            write, read, edit = create_write_tool(), create_read_tool(), create_edit_tool()
            self.assertIn("Created", write["execute"]({"path": "a/b.txt", "content": "one\ntwo\n"}, self.ctx(tmp))["content"])

            numbered = read["execute"]({"path": "a/b.txt"}, self.ctx(tmp))["content"]
            self.assertEqual(numbered, "1\tone\n2\ttwo")
            self.assertIn("offset=2", read["execute"]({"path": "a/b.txt", "limit": 1}, self.ctx(tmp))["content"])

            ok = edit["execute"]({"path": "a/b.txt", "oldText": "two", "newText": "2"}, self.ctx(tmp))
            self.assertFalse(ok.get("isError"))
            self.assertEqual(read["execute"]({"path": "a/b.txt"}, self.ctx(tmp))["content"], "1\tone\n2\t2")

            missing = edit["execute"]({"path": "a/b.txt", "oldText": "nope", "newText": "x"}, self.ctx(tmp))
            self.assertTrue(missing["isError"])

            write["execute"]({"path": "dup.txt", "content": "aa\nbb\naa\n"}, self.ctx(tmp))
            dup = edit["execute"]({"path": "dup.txt", "oldText": "aa", "newText": "cc"}, self.ctx(tmp))
            self.assertTrue(dup["isError"])  # ambiguous -> must refuse, not guess
            self.assertIn("not unique", dup["content"])

    def test_edit_preserves_crlf(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "crlf.txt")
            with open(path, "wb") as fh:
                fh.write(b"alpha\r\nbeta\r\n")
            edit = create_edit_tool()
            edit["execute"]({"path": path, "oldText": "alpha\nbeta", "newText": "gamma"}, self.ctx(tmp))
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b"gamma\r\n")

    def test_bash_exit_code_and_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            bash = create_bash_tool()
            ok = bash["execute"]({"command": "echo hi"}, self.ctx(tmp))
            self.assertIn("hi", ok["content"])
            self.assertIn("exit code: 0", ok["content"])

            bad = bash["execute"]({"command": "exit 3"}, self.ctx(tmp))
            self.assertTrue(bad["isError"])
            self.assertIn("exit code: 3", bad["content"])

            ctx = ToolContext(cwd=tmp, abort=threading.Event(), approve=lambda name, args: False)
            declined = bash["execute"]({"command": "echo nope"}, ctx)
            self.assertTrue(declined["isError"])
            self.assertIn("declined", declined["content"])

    def test_abort_kills_a_running_command(self):
        """Stop must stop: pi wires AbortSignal to child.kill, so a running bash must die too."""
        import time

        with tempfile.TemporaryDirectory() as tmp:
            bash = create_bash_tool()
            abort = threading.Event()
            ctx = ToolContext(cwd=tmp, abort=abort)
            threading.Timer(0.4, abort.set).start()
            started = time.monotonic()
            result = bash["execute"]({"command": "sleep 30", "timeout": 60}, ctx)
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5, "abort did not kill the command")
        self.assertIn("aborted by user", result["content"])

    def test_shell_is_chosen_per_platform(self):
        """Windows has no $SHELL and no /bin/sh — picking one shell for both is the whole bug."""
        from mini_agent import tools

        real_name, real_env = tools.os.name, dict(os.environ)
        try:
            tools.os.name = "nt"
            os.environ.pop("SHELL", None)
            os.environ["COMSPEC"] = r"C:\Windows\system32\cmd.exe"
            self.assertEqual(tools._shell_command("dir"), [r"C:\Windows\system32\cmd.exe", "/d", "/c", "dir"])

            os.environ["SHELL"] = r"C:\Program Files\Git\bin\bash.exe"
            self.assertEqual(tools._shell_command("ls")[1], "-lc")  # Git Bash keeps POSIX flags

            tools.os.name = "posix"
            os.environ["SHELL"] = "/bin/zsh"
            self.assertEqual(tools._shell_command("ls"), ["/bin/zsh", "-lc", "ls"])
            del os.environ["SHELL"]
            self.assertEqual(tools._shell_command("ls")[0], "/bin/sh")
        finally:
            tools.os.name = real_name
            os.environ.clear()
            os.environ.update(real_env)

    def test_output_decoding_survives_cmd_codepage(self):
        from mini_agent import tools

        self.assertEqual(tools._decode_output("中文 ok".encode()), "中文 ok")
        garbled = tools._decode_output(b"\xff\xfe\x00bad")  # never raises, keeps what it can
        self.assertIsInstance(garbled, str)
        self.assertIn("bad", garbled)
        if locale.getpreferredencoding(False).lower() not in ("utf-8", "utf8"):
            self.assertEqual(tools._decode_output("中文".encode(locale.getpreferredencoding(False))), "中文")


class UrlTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_base_url("api.x.com/v1"), "https://api.x.com/v1/chat/completions")
        self.assertEqual(normalize_base_url("https://api.x.com/v1/"), "https://api.x.com/v1/chat/completions")
        self.assertEqual(normalize_base_url("https://api.x.com/v1/chat/completions"), "https://api.x.com/v1/chat/completions")
        self.assertEqual(normalize_base_url(""), "https://api.openai.com/v1/chat/completions")


if __name__ == "__main__":
    unittest.main(verbosity=2)
