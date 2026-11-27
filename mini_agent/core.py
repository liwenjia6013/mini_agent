"""The agent loop: send context -> model streams text and/or tool calls ->
execute tools -> append results -> repeat until the model stops asking for tools.
"""
from __future__ import annotations

import json
import sys
import threading
from dataclasses import dataclass, field
from typing import Callable, Iterator

from .llm import stream_chat

__all__ = ["Agent", "ToolContext", "DEFAULT_SYSTEM_PROMPT", "parse_args"]

DEFAULT_SYSTEM_PROMPT = """You are a coding agent working in a user's workspace from a terminal.

Tools:
- read / write / edit for files. edit requires exact, unique oldText — re-read a file before editing it.
- grep / find / ls to locate code: search contents, match filenames, list a directory. Reach for these
  before reading files one by one or guessing paths.
- bash for shell commands (build, test, git). Always check the exit code.

Method:
1. Understand the request, then inspect before you change. Never edit a file you have not read.
2. Make the smallest correct change. Follow the conventions already in the codebase.
3. Verify: run the relevant build/test command and confirm it passes.
4. Report what changed and how you verified it. If something failed, say so plainly instead of claiming success.

Never invent file contents, command output, or results you did not actually observe."""


def tolerate_console_encoding() -> None:
    """Keep a redirected stdout from killing the run on Windows.

    When stdout/stderr is not a console — `> log.txt`, a pipe, a service — Windows encodes with
    the ANSI code page. Every non-ASCII character then raises UnicodeEncodeError: the CLI's own
    `→`/`←`, and any Chinese the model or a file happens to contain. Replacing is the honest
    outcome; the unencodable glyph is lost, the run is not.
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):  # a detached or already-closed stream: nothing to do
                pass


# ponytail: a character budget, not a token count — a real tokenizer is a dependency, and this
# only has to be roughly right. ~4 chars/token puts this near a 64k window's worth of history.
MAX_CONTEXT_CHARS = 200_000


@dataclass
class ToolContext:
    cwd: str
    abort: threading.Event
    """Ask the human before running this tool. Resolves False when declined."""
    approve: Callable[[str, dict], bool] | None = None


@dataclass
class Agent:
    model: dict
    tools: list[dict] | None = None
    system_prompt: str | None = None
    max_turns: int = 40
    cwd: str = "."
    approve: Callable[[str, dict], bool] | None = None
    messages: list[dict] = field(default_factory=list)
    _by_name: dict[str, dict] = field(default_factory=dict, repr=False)
    _abort: threading.Event = field(default_factory=threading.Event, repr=False)
    _running: bool = field(default=False, repr=False)

    def __post_init__(self) -> None:
        if self.tools is None:
            from .tools import default_tools

            self.tools = default_tools()
        self.use_tools(self.tools)
        self.messages.append({"role": "system", "content": self.system_prompt or DEFAULT_SYSTEM_PROMPT})

    def use_tools(self, tools: list[dict]) -> None:
        """Swap the tool surface mid-conversation (an empty list means no tools at all)."""
        self.tools = list(tools)
        self._by_name = {t["name"]: t for t in self.tools}

    def abort(self) -> None:
        self._abort.set()

    def is_running(self) -> bool:
        return self._running

    def history(self) -> list[dict]:
        return self.messages

    def _trim_context(self) -> int:
        """Drop the oldest exchanges once the context outgrows the model's window.

        A chat that passes the window is not self-healing: the session transcript persists, so
        every reopen replays the same history and every request fails the same way. Keeping the
        newest turns is what makes the failure recoverable.

        Returns how many messages were dropped (0 when nothing was over budget).
        """
        if len(self.messages) <= 2:
            return 0
        sizes = [len(json.dumps(m)) for m in self.messages]
        if sum(sizes) <= MAX_CONTEXT_CHARS:
            return 0

        # walk from the newest backwards until the budget is spent, always keeping the system
        # prompt — losing it would change the agent's behaviour rather than just its memory
        used = sizes[0]
        cut = len(self.messages)
        while cut > 1 and used + sizes[cut - 1] <= MAX_CONTEXT_CHARS:
            cut -= 1
            used += sizes[cut]
        # a kept suffix must not start with tool results: their assistant/tool_calls parent is
        # gone and every OpenAI-compatible API rejects an orphaned tool message
        while cut < len(self.messages) and self.messages[cut].get("role") == "tool":
            cut += 1
        if cut >= len(self.messages) and len(self.messages) > 1:
            cut = len(self.messages) - 1  # never trim everything: keep the newest message
        dropped = cut - 1
        if dropped <= 0:
            return 0
        self.messages = self.messages[:1] + self.messages[cut:]
        return dropped

    def reset(self) -> None:
        """Stop any run and drop the conversation, keeping the system prompt."""
        self._abort.set()
        self._abort = threading.Event()
        del self.messages[1:]
        self._running = False

    def run(self, user_input: str) -> Iterator[dict]:
        """Add a user message and yield agent events until the model stops using tools."""
        if self._running:
            raise RuntimeError("Agent is already running. Call abort() first.")
        self._running = True
        abort = self._abort  # a pre-armed abort() must still stop this run
        self.messages.append({"role": "user", "content": user_input})
        reason = "finished"

        yield {"type": "agent_start"}
        try:
            for turn in range(1, self.max_turns + 1):
                if abort.is_set():
                    reason = "aborted"
                    break
                yield {"type": "turn_start", "turn": turn}
                dropped = self._trim_context()
                if dropped:
                    yield {"type": "context_trimmed", "dropped": dropped}

                assistant_text = ""
                calls: list[dict] = []
                try:
                    for event in stream_chat(self.model, self.messages, self.tools, abort):
                        if event["type"] == "text":
                            assistant_text += event["text"]
                            yield {"type": "text_delta", "text": event["text"]}
                        elif event["type"] == "thinking":
                            yield {"type": "thinking_delta", "text": event["text"]}
                        elif event["type"] == "tool_call":
                            calls.append(event["tool_call"])
                except Exception as err:  # noqa: BLE001 - surfaced to the caller as an event
                    if abort.is_set():
                        reason = "aborted"
                        break
                    yield {"type": "error", "message": str(err)}
                    reason = "error"
                    break

                message: dict = {"role": "assistant", "content": assistant_text or None}
                if calls:
                    message["tool_calls"] = calls
                self.messages.append(message)
                yield {"type": "turn_end", "turn": turn, "assistant_text": assistant_text}

                if abort.is_set():
                    reason = "aborted"
                    break
                if not calls:
                    break

                for call in calls:
                    args = parse_args(call["function"]["arguments"])
                    yield {"type": "tool_start", "callId": call["id"], "name": call["function"]["name"], "args": args}
                    result = self._execute_tool(call["function"]["name"], call["function"]["arguments"], abort)
                    yield {
                        "type": "tool_end",
                        "callId": call["id"],
                        "name": call["function"]["name"],
                        "content": result["content"],
                        "isError": bool(result.get("isError")),
                        "details": result.get("details"),
                    }
                    self.messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "name": call["function"]["name"],
                            "content": result["content"],
                        }
                    )
                if turn == self.max_turns:
                    reason = "max_turns"
            if abort.is_set():
                reason = "aborted"
        finally:
            self._running = False
            abort.clear()

        yield {"type": "agent_end", "reason": reason}

    def _execute_tool(self, name: str, raw_args: str, abort: threading.Event) -> dict:
        tool = self._by_name.get(name)
        if not tool:
            return {"content": f"Unknown tool: {name}", "isError": True}
        try:
            args = json.loads(raw_args) if raw_args else {}
        except json.JSONDecodeError:
            return {"content": f"Invalid JSON arguments for {name}: {str(raw_args)[:200]}", "isError": True}
        if not isinstance(args, dict):
            return {"content": f"{name} expects a JSON object, got {type(args).__name__}", "isError": True}
        try:
            result = tool["execute"](args, ToolContext(cwd=self.cwd, abort=abort, approve=self.approve))
            content = result.get("content")
            result["content"] = content if isinstance(content, str) else json.dumps(content)
            return result
        except Exception as err:  # noqa: BLE001 - tool failures go back to the model
            if abort.is_set():
                return {"content": "Aborted by user.", "isError": True}
            return {"content": f"{name} failed: {str(err)[:2000]}", "isError": True}


def parse_args(raw: str) -> dict:
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return {"raw": raw}
    return parsed if isinstance(parsed, dict) else {"raw": raw}
