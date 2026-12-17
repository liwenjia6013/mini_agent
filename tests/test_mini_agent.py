"""End-to-end check: a fake OpenAI-compatible SSE server drives the real agent loop,
so SSE parsing, tool_call reassembly, tool execution and history bookkeeping are all
exercised without a network or an API key.  Run: python -m pytest -q  (or python tests/test_mini_agent.py)
"""
from __future__ import annotations

import base64
import io
import json
import locale
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from unittest import mock  # noqa: E402

from mini_agent import (  # noqa: E402
    Agent,
    ToolContext,
    create_bash_tool,
    create_edit_tool,
    create_read_tool,
    create_write_tool,
    normalize_base_url,
    tolerate_console_encoding,
)
from mini_agent import web  # noqa: E402
from mini_agent.tools import _matches_glob, _shell_command  # noqa: E402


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


class ChooserTest(unittest.TestCase):
    """`_pick_folder` shells out to the OS. These fake the process, not a directory.

    Cancel from AppleScript is error -128 (userCanceledErr). Treating it as a failure would
    show an error every time someone opens the chooser and changes their mind.
    """

    def _with(self, returncode, stdout="", stderr=""):
        import subprocess
        from unittest import mock
        done = subprocess.CompletedProcess([], returncode, stdout, stderr)
        with mock.patch("mini_agent.web.subprocess.run", return_value=done), \
             mock.patch("mini_agent.web.sys.platform", "darwin"):
            return web._pick_folder()

    def test_cancel_is_not_an_error(self):
        self.assertEqual(self._with(1, stderr="execution error: User canceled. (-128)"), "")
        self.assertEqual(self._with(1, stderr="28:35: execution error: (-128)"), "")

    def test_a_chosen_folder_comes_back_trimmed(self):
        self.assertEqual(self._with(0, stdout="/Users/someone/Projects/x/\n"), "/Users/someone/Projects/x/")

    def test_a_real_failure_is_raised_not_swallowed(self):
        with self.assertRaises(RuntimeError):
            self._with(1, stderr="osascript: command not found")


class WindowsCompatTest(unittest.TestCase):
    """Windows behaviour that can be checked from anywhere: the inputs nt returns, not the OS.

    No Windows machine is available here, so these feed the exact values ntpath produces and
    the exact code page a redirected Windows stdout uses. They do not prove the whole platform.
    """

    def test_a_glob_with_a_path_matches_a_windows_relative_path(self):
        """ntpath.relpath gives `src\\deep\\c.ts`; a pattern with `/` must still match it."""
        self.assertTrue(_matches_glob("src\\deep\\c.ts", "c.ts", "src/**/*.ts"))
        self.assertTrue(_matches_glob("src\\b.py", "b.py", "src/*.py"))
        self.assertTrue(_matches_glob("src\\deep\\c.ts", "c.ts", "src/*/*.ts"))
        self.assertTrue(_matches_glob("a.py", "a.py", "*.py"))
        # and it must not start matching things it did not before
        self.assertFalse(_matches_glob("other\\b.py", "b.py", "src/*.py"))
        self.assertFalse(_matches_glob("src\\deep\\c.ts", "c.ts", "src/*.rb"))

    def test_the_windows_shell_is_cmd_and_git_bash_is_honoured(self):
        """Two shells, two argument shapes; the wrong one silently fails to run the command."""
        with mock.patch("mini_agent.tools.os.name", "nt"), \
             mock.patch.dict(os.environ, {"COMSPEC": r"C:\Windows\system32\cmd.exe"}, clear=False):
            os.environ.pop("SHELL", None)
            self.assertEqual(_shell_command("dir"), [r"C:\Windows\system32\cmd.exe", "/d", "/c", "dir"])
            os.environ["SHELL"] = r"C:\Program Files\Git\bin\bash.exe"
            self.assertEqual(_shell_command("ls"), [r"C:\Program Files\Git\bin\bash.exe", "-c", "ls"])

    def test_the_console_encoding_does_not_kill_a_run(self):
        """A redirected Windows stdout is the ANSI code page; `→` there is a crash without this."""
        buf = io.BytesIO()
        fake = io.TextIOWrapper(buf, encoding="cp1252", errors="strict", write_through=True)
        real_out, real_err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = fake
        try:
            with self.assertRaises(UnicodeEncodeError):  # precondition: this is what crashes
                print("\u2192 read a.py")
            tolerate_console_encoding()
            print("\u2192 read a.py")  # must not raise now
        finally:
            sys.stdout, sys.stderr = real_out, real_err
        self.assertIn(b"read a.py", buf.getvalue())

    def test_the_windows_chooser_decodes_a_path_whatever_the_code_page(self):
        """PowerShell is unavailable here, so fake it and check the contract.

        The script must emit base64 (ASCII, so neither the console code page nor a BOM can
        corrupt the path), and we must decode it. A Chinese path is the case that breaks when
        the encoding is left to the pipe — 桌面 in UTF-8 is not representable as cp936 text.
        """
        path = "C:\\Users\\\u6211\\\u684c\u9762\\proj"
        seen = {}

        def fake_run(argv, **kwargs):
            script = argv[-1]
            self.assertIn("-NoProfile", argv)
            self.assertIn("-Sta", argv)
            self.assertIn("ToBase64String", script)
            self.assertIn("GetBytes($d.SelectedPath)", script)
            self.assertNotIn("WriteAllText", script, "a file round-trip brings the BOM back")
            seen["argv"] = argv
            if seen.get("cancel"):
                return subprocess.CompletedProcess(argv, 0, "", "")  # Cancel prints nothing
            # exactly what PowerShell's stdout carries: base64, plus the CRLF it appends
            return subprocess.CompletedProcess(
                argv, 0, base64.b64encode(path.encode("utf-8")).decode("ascii") + "\r\n", "")

        with mock.patch("mini_agent.web.os.name", "nt"), \
             mock.patch("mini_agent.web.sys.platform", "win32"), \
             mock.patch("mini_agent.web.subprocess.run", fake_run):
            self.assertEqual(web._pick_folder(), path)
            seen["cancel"] = True
            self.assertEqual(web._pick_folder(), "", "Cancel must be silent, not an error")

    def test_a_bom_in_the_chooser_result_would_not_be_a_directory(self):
        """Why the chooser must not rely on a UTF-8 file: the BOM lands inside the path.

        [Text.Encoding]::UTF8 is UTF8Encoding(true) — it writes EF BB BF first, and U+FEFF is
        not whitespace, so .strip() keeps it. This is the shape of the Windows report: the
        folder was picked correctly and still came back as "Not a directory".
        """
        decorated = "\ufeffC:\\Users\\me\\Desktop"
        self.assertFalse(os.path.isdir(decorated))
        self.assertTrue(decorated.startswith("\ufeff"))
        self.assertEqual(decorated.strip(), decorated, "strip() cannot remove it")
        self.assertEqual(decorated.encode("utf-8")[:3], b"\xef\xbb\xbf")
        # decoding with -sig is the one way it disappears
        decoded = b"\xef\xbb\xbf" + "C:\\Users\\me\\Desktop".encode("utf-8")
        self.assertFalse(decoded.decode("utf-8-sig").startswith("\ufeff"))

    def test_the_chooser_dialog_is_shown_on_a_topmost_owner(self):
        """A dialog with no owner lands wherever the z-order happens to put it.

        The server is a background process, so Windows will not let it claim the foreground;
        the report was a dialog that sometimes opened behind the browser. An invisible TopMost
        owner is what makes it deterministic — and TopMost has to be on the owner, setting it
        on the FolderBrowserDialog itself does nothing.
        """
        seen = {}

        def fake_run(argv, **kwargs):
            seen["argv"] = argv
            seen["script"] = argv[-1]
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch("mini_agent.web.os.name", "nt"), \
             mock.patch("mini_agent.web.sys.platform", "win32"), \
             mock.patch("mini_agent.web.subprocess.run", fake_run):
            web._pick_folder()

        script = seen["script"]
        self.assertIn("$o.TopMost = $true", script, "the owner must be topmost")
        self.assertIn("$d.ShowDialog($o)", script, "the dialog must be shown on that owner")
        self.assertNotIn("$d.ShowDialog()", script, "an ownerless dialog is the bug")
        self.assertIn("$o.Opacity = 0", script, "the owner itself must stay invisible")
        self.assertIn("$o.Close()", script)
        # a console flashing on every click is the other half of the same complaint
        self.assertEqual(seen["argv"][2:4], ["-Sta", "-WindowStyle"])

    def test_a_non_ascii_chooser_output_is_an_error_the_page_can_read(self):
        """validate=True raises plain ValueError on non-ASCII, not binascii.Error.

        Caught as a RuntimeError it becomes a 501 with a message; uncaught it escaped the
        handler as a 500 with no JSON body, so the page showed nothing at all.
        """
        def fake_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 0, "\ufeffQzpcVXNlcnM=", "")

        with mock.patch("mini_agent.web.os.name", "nt"), \
             mock.patch("mini_agent.web.sys.platform", "win32"), \
             mock.patch("mini_agent.web.subprocess.run", fake_run):
            with self.assertRaises(RuntimeError):
                web._pick_folder()

    def test_a_workspace_path_with_a_leading_bom_still_resolves(self):
        """The BOM is gone from the chooser, but a path pasted from a UTF-8 file keeps it.

        U+FEFF is not whitespace, so the strip() in _load_workspace cannot remove it, and
        isdir("\ufeff/tmp/x") is False — this is the "Not a directory" complaint arriving
        through the text box instead of the dialog.
        """
        with tempfile.TemporaryDirectory() as tmp:
            before = web._workspace
            try:
                self.assertEqual(web._load_workspace("\ufeff" + tmp), os.path.abspath(tmp))
                self.assertEqual(web._load_workspace("\ufeff  " + tmp + "  "), os.path.abspath(tmp))
            finally:
                web._workspace = before  # it is process-wide; do not leak it into other tests

    def test_a_transcript_line_written_on_windows_still_parses(self):
        """Text mode writes \r\n on Windows; the scanner reads bytes and splits on \n."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "crlf.jsonl")
            with open(path, "wb") as fh:
                fh.write(b'{"type": "_session", "title": "crlf chat", "cwd": "/w", "created": 5.0}\r\n')
                fh.write(b'{"type": "user", "text": "hi"}\r\n')
                fh.write(b'{"type": "_messages", "messages": [{"role": "user", "content": "a"}]}\r\n')
            meta = web._scan_one(path, "crlf")
            self.assertEqual(meta["title"], "crlf chat")
            self.assertEqual(meta["created"], 5.0)
            self.assertEqual(meta["messages"], 1)


class LoopTest(unittest.TestCase):
    def test_a_context_that_outgrows_the_window_is_compressed(self):
        """Sessions persist, so an over-long history must heal itself or the chat is bricked."""
        agent = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": "k", "model": "m"})
        agent.context_window = 8192  # WINDOW_MIN: small so a few big turns overrun the budget
        big = "x" * 1000
        for _ in range(20):
            agent.messages.append({"role": "user", "content": big})
            agent.messages.append({"role": "assistant", "content": big})

        event = agent._compress_context()
        self.assertIsNotNone(event, "over-budget context must compress")
        self.assertEqual(event["type"], "context_compressed")
        self.assertGreater(event["freed_tokens"], 0)
        self.assertLess(event["after_tokens"], event["before_tokens"])
        self.assertEqual(agent.messages[0]["role"], "system", "the system prompt must survive")
        self.assertEqual(agent.history()[-1]["content"], big, "the newest message must survive")

    def test_compression_never_leaves_an_orphaned_tool_result(self):
        """A kept suffix starting with a tool message is rejected by every OpenAI-style API."""
        agent = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": "k", "model": "m"})
        agent.context_window = 8192
        big = "x" * 1000
        for i in range(10):
            agent.messages.append({"role": "user", "content": big})
            # an assistant tool_call immediately followed by its result — an inseparable pair
            agent.messages.append({"role": "assistant", "content": None,
                                   "tool_calls": [{"id": f"c{i}", "type": "function",
                                                   "function": {"name": "read", "arguments": "{}"}}]})
            agent.messages.append({"role": "tool", "tool_call_id": f"c{i}", "content": big})
            agent.messages.append({"role": "assistant", "content": big})

        agent._compress_context()
        # every surviving tool result must sit directly after its assistant tool_calls parent
        for idx, m in enumerate(agent.messages[1:], start=1):
            if m.get("role") == "tool":
                parent = agent.messages[idx - 1]
                self.assertEqual(parent.get("role"), "assistant", "orphaned tool result at the boundary")
                self.assertIn("tool_calls", parent, "orphaned tool result: parent has no tool_calls")

    def test_compression_keeps_a_small_context_untouched(self):
        agent = Agent(model={"base_url": "http://127.0.0.1:1", "api_key": "k", "model": "m"})
        agent.messages.append({"role": "user", "content": "hi"})
        agent.messages.append({"role": "assistant", "content": "hello"})
        before = list(agent.messages)
        self.assertIsNone(agent._compress_context())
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

    def test_read_never_returns_a_trailing_carriage_return(self):
        """`read` used to emit "beta\\r" for a CRLF file, and copying that line back failed.

        The model was shown a line and then told it could not be found — the \r survived into the
        oldText while `_normalize` folded the file's side to "\\n", so the two never met.
        """
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "crlf.txt")
            with open(path, "wb") as fh:
                fh.write(b"alpha\r\nbeta\r\ngamma\r\n")
            read = create_read_tool()
            out = read["execute"]({"path": path}, self.ctx(tmp))["content"]
            self.assertNotIn("\r", out, "a line read back must not carry \\r")
            self.assertIn("beta", out)

            # and the far more important half: an edit with the line as shown now applies
            edit = create_edit_tool()
            res = edit["execute"]({"path": path, "oldText": "beta", "newText": "BETA"}, self.ctx(tmp))
            self.assertNotIn("isError", res, res["content"])
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), b"alpha\r\nBETA\r\ngamma\r\n", "the file's own EOL must survive")

    def test_a_lone_cr_is_a_line_break_too(self):
        """Old-Mac files use \\r alone; reading and editing them must not see one long line."""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cr.txt")
            with open(path, "wb") as fh:
                fh.write(b"alpha\rbeta\rgamma\r")
            read = create_read_tool()
            self.assertIn("3\tgamma", read["execute"]({"path": path}, self.ctx(tmp))["content"])

    def test_write_does_not_double_the_carriage_return(self):
        """Windows open(...,'w') turns \\n into \\r\\n; content already holding \\r\\n became \\r\\r\\n.

        Simulated rather than skipped on POSIX: the bug only exists on the platform whose newline
        translation does it, and a test that never leaves macOS would never see it.
        """
        real_open = open

        def windows_open(p, mode="r", *args, **kwargs):
            if "w" in mode and "newline" not in kwargs and "b" not in mode:
                kwargs["newline"] = "\r\n"  # what newline=None does on Windows
            return real_open(p, mode, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "w.txt")
            write = create_write_tool()
            with mock.patch("builtins.open", windows_open):
                write["execute"]({"path": path, "content": "a\r\nb\r\n"}, self.ctx(tmp))
            with open(path, "rb") as fh:
                data = fh.read()
            self.assertNotIn(b"\r\r\n", data)
            self.assertEqual(data, b"a\nb\n", "written verbatim: no translation, no doubling")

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

    def test_a_timeout_does_not_wait_for_the_far_end_of_a_pipe(self):
        """Measured before the fix: `sleep 37 | cat` with timeout=1 returned after 37s.

        Killing only the shell left `cat` holding stdout, so the communicate() that followed
        blocked until that child finished on its own — the agent sat there for the full 37s while
        already reporting a 1s timeout. Killing the process group is what closes the pipe.
        """
        import time

        with tempfile.TemporaryDirectory() as tmp:
            bash = create_bash_tool()
            ctx = ToolContext(cwd=tmp, abort=threading.Event())
            started = time.monotonic()
            result = bash["execute"]({"command": "sleep 30 | cat", "timeout": 1}, ctx)
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 8, f"timeout did not close the pipe ({elapsed:.1f}s)")
        self.assertIn("timeout", result["content"])

    def test_an_abort_also_ends_the_whole_pipeline(self):
        """Stop is wired to the same kill path, so it must not leave the pipe holding on."""
        import time

        with tempfile.TemporaryDirectory() as tmp:
            bash = create_bash_tool()
            abort = threading.Event()
            ctx = ToolContext(cwd=tmp, abort=abort)
            threading.Timer(0.4, abort.set).start()
            started = time.monotonic()
            result = bash["execute"]({"command": "sleep 30 | cat", "timeout": 60}, ctx)
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 8, f"abort did not end the pipeline ({elapsed:.1f}s)")
        self.assertIn("aborted by user", result["content"])

    def test_shell_is_chosen_per_platform(self):
        """Windows has no $SHELL and no /bin/sh — picking one shell for both is the whole bug."""
        from mini_agent import tools

        real_name, real_env = tools.os.name, dict(os.environ)
        try:
            tools.os.name = "nt"
            os.environ.pop("SHELL", None)
            os.environ["COMSPEC"] = r"C:\Windows\system32\cmd.exe"
            for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
                os.environ.pop(var, None)  # no Git installed: cmd.exe is the right answer
            self.assertEqual(tools._shell_command("dir"), [r"C:\Windows\system32\cmd.exe", "/d", "/c", "dir"])

            os.environ["SHELL"] = r"C:\Program Files\Git\bin\bash.exe"
            self.assertEqual(tools._shell_command("ls")[1], "-c")  # -c, not -lc: no profile

            tools.os.name = "posix"
            os.environ["SHELL"] = "/bin/zsh"
            self.assertEqual(tools._shell_command("ls"), ["/bin/zsh", "-c", "ls"])
            del os.environ["SHELL"]
            self.assertEqual(tools._shell_command("ls")[0], "/bin/sh")
            self.assertEqual(tools._shell_command("ls")[1], "-c")
        finally:
            tools.os.name = real_name
            os.environ.clear()
            os.environ.update(real_env)

    def test_git_bash_is_found_even_when_shell_is_unset(self):
        """SHELL is not a Windows variable; a Git Bash install must still be used.

        Started from cmd or PowerShell on a machine with Git installed, the old code saw an empty
        SHELL and quietly fell back to cmd.exe — POSIX commands then failed for no visible reason.
        """
        from mini_agent import tools

        real_name, real_env = tools.os.name, dict(os.environ)
        try:
            tools.os.name = "nt"
            os.environ.pop("SHELL", None)
            with tempfile.TemporaryDirectory() as tmp:
                bash = os.path.join(tmp, "Git", "bin", "bash.exe")
                os.makedirs(os.path.dirname(bash))
                open(bash, "wb").close()
                os.environ["ProgramFiles"] = tmp
                os.environ["COMSPEC"] = r"C:\Windows\system32\cmd.exe"
                self.assertEqual(tools._shell_command("ls"), [bash, "-c", "ls"])

                # WSL's launcher is not this: a missing file must not be returned
                os.environ["ProgramFiles"] = os.path.join(tmp, "nowhere")
                self.assertEqual(tools._shell_command("ls")[0], r"C:\Windows\system32\cmd.exe")
        finally:
            tools.os.name = real_name
            os.environ.clear()
            os.environ.update(real_env)

    def test_the_oem_codepage_is_asked_for_separately_on_windows(self):
        """getpreferredencoding is the ANSI page; cmd.exe writes the OEM one.

        Under Python's UTF-8 mode getpreferredencoding reports utf-8 no matter what the console
        uses, so the OEM page has to be queried or a Chinese `dir` comes back as `Ŀ¼`.
        """
        from mini_agent import tools
        from mini_agent import encoding

        real_name = tools.os.name
        fake_kernel = type("K", (), {"GetOEMCP": staticmethod(lambda: 936)})()
        fake_ctypes = types.SimpleNamespace(windll=types.SimpleNamespace(kernel32=fake_kernel))
        real_ctypes = sys.modules.get("ctypes")
        sys.modules["ctypes"] = fake_ctypes  # `import ctypes` inside the function picks this up
        try:
            tools.os.name = "nt"
            self.assertEqual(encoding.oem_codepage(), "cp936")
            # cmd.exe spoke, so its OEM page wins — and it has to, because GBK "目录" is also
            # valid UTF-8 and decodes to "Ŀ¼" without raising
            self.assertEqual(encoding.decode_output("目录".encode("gbk"), prefer_oem=True), "目录")
            self.assertTrue(tools._is_cmd([r"C:\Windows\system32\cmd.exe", "/d", "/c", "dir"]))
            self.assertFalse(tools._is_cmd([r"C:\Program Files\Git\bin\bash.exe", "-c", "ls"]))

            tools.os.name = "posix"
            self.assertIsNone(encoding.oem_codepage(), "no OEM page off Windows")
        finally:
            tools.os.name = real_name
            if real_ctypes is None:
                sys.modules.pop("ctypes", None)
            else:
                sys.modules["ctypes"] = real_ctypes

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
