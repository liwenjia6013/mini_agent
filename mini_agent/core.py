"""The agent loop: send context -> model streams text and/or tool calls ->
execute tools -> append results -> repeat until the model stops asking for tools.
"""
from __future__ import annotations

import json
import math
import sys
import threading
import time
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
MAX_CONTEXT_CHARS = 200_000  # legacy single-level budget; run() now uses the token pipeline below


# ------------------------------------------------------- multi-level compression
# stdlib has no tokenizer, so tokens are estimated from characters:
# CJK ≈ 1.5 chars/token, non-CJK ≈ 4 chars/token.
WINDOW_DEFAULT = 65536
WINDOW_MIN = 8192
WINDOW_MAX = 262144
TRIGGER_RATIO = 0.80
TARGET_RATIO = 0.50
L0_RATIO = 0.50  # newest: kept verbatim
L1_RATIO = 0.30  # next: oversized tool results truncated
# L2 = the oldest ~20%: summarised (LLM) or folded (deterministic)
L1_TRIGGER_TOKENS = 2048  # truncate a tool result larger than this
L1_HEAD_TOKENS = 1024
L1_TAIL_TOKENS = 1024
SUMMARY_MAX_TOKENS = 1024

_HEADER_TRUNCATED = "…[工具输出已截断：省略约 {n} tokens]…"
_HEADER_SUMMARY = "[更早对话摘要]\n"
_HEADER_FOLDED = "[更早的对话已压缩]"


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (
        0x4E00 <= o <= 0x9FFF      # CJK Unified Ideographs
        or 0x3400 <= o <= 0x4DBF   # CJK Extension A
        or 0xF900 <= o <= 0xFAFF   # CJK Compatibility Ideographs
        or 0x3040 <= o <= 0x30FF   # Hiragana + Katakana
        or 0xAC00 <= o <= 0xD7AF   # Hangul Syllables
        or 0x3000 <= o <= 0x303F   # CJK punctuation
        or 0xFF00 <= o <= 0xFFEF   # fullwidth forms / punctuation
    )


def estimate_tokens(text: str) -> int:
    """Rough token count: CJK chars / 1.5 + non-CJK chars / 4, rounded up."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if _is_cjk(ch))
    other = len(text) - cjk
    return math.ceil(cjk / 1.5 + other / 4.0)


def estimate_messages_tokens(messages: list[dict]) -> int:
    # ensure_ascii=False keeps CJK as-is; the default \uXXXX escape would be miscounted.
    return sum(estimate_tokens(json.dumps(m, ensure_ascii=False)) for m in messages)


def truncate_head(text: str, budget: int) -> str:
    """Longest prefix whose token estimate ≤ budget."""
    if budget <= 0 or not text:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo]


def truncate_tail(text: str, budget: int) -> str:
    """Longest suffix whose token estimate ≤ budget."""
    if budget <= 0 or not text:
        return ""
    if estimate_tokens(text) <= budget:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_tokens(text[len(text) - mid :]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return text[len(text) - lo :]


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
    context_window: int = WINDOW_DEFAULT
    summarize: bool = False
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

    # ------------------------------------------------------------ multi-level compression
    def _align_back(self, cut: int) -> int:
        """Move a zone boundary back to the nearest `user` message, so a turn is never split."""
        while cut > 1 and self.messages[cut].get("role") != "user":
            cut -= 1
        return cut

    def _l1_truncate(self, message: dict) -> tuple[dict, bool]:
        """Truncate an oversized tool result to head + marker + tail. Returns (msg, changed)."""
        if message.get("role") != "tool":
            return message, False
        content = message.get("content")
        if not isinstance(content, str):
            return message, False
        total = estimate_tokens(content)
        if total <= L1_TRIGGER_TOKENS:
            return message, False
        head = truncate_head(content, L1_HEAD_TOKENS)
        tail = truncate_tail(content, L1_TAIL_TOKENS)
        omitted = max(0, total - estimate_tokens(head) - estimate_tokens(tail))
        new_message = dict(message)
        new_message["content"] = f"{head}\n{_HEADER_TRUNCATED.format(n=omitted)}\n{tail}"
        return new_message, True

    def _truncate_largest(self) -> bool:
        """Fallback: cut the single largest message (except system) down to head+tail."""
        best_idx, best_size = None, -1
        for i in range(1, len(self.messages)):
            content = self.messages[i].get("content")
            if not isinstance(content, str) or not content:
                continue
            size = estimate_tokens(content)
            if size > best_size:
                best_idx, best_size = i, size
        if best_idx is None or best_size <= L1_TRIGGER_TOKENS:
            return False
        head = truncate_head(self.messages[best_idx]["content"], L1_HEAD_TOKENS)
        tail = truncate_tail(self.messages[best_idx]["content"], L1_TAIL_TOKENS)
        omitted = max(0, best_size - estimate_tokens(head) - estimate_tokens(tail))
        self.messages[best_idx]["content"] = f"{head}\n{_HEADER_TRUNCATED.format(n=omitted)}\n{tail}"
        return True

    def _summarize(self, l2_messages: list[dict]) -> str:
        """Rolling LLM summary of the oldest zone; any failure falls back to deterministic fold."""
        try:
            from .llm import chat_once

            prompt = (
                "把以下对话压缩成一段简洁的滚动摘要，保留：关键事实、已做出的决定、未完成的任务、"
                "工具输出的关键结果。用原文的语言输出，不超过 500 字。"
            )
            summary = chat_once(self.model, list(l2_messages) + [{"role": "user", "content": prompt}],
                                max_tokens=SUMMARY_MAX_TOKENS, abort=self._abort)
            summary = (summary or "").strip()
            if not summary:
                raise RuntimeError("empty summary")
            return _HEADER_SUMMARY + summary
        except Exception:  # noqa: BLE001 - a summary must never break the run
            return _HEADER_FOLDED

    def _compress_context(self) -> dict | None:
        """Three-level compression when occupancy passes the trigger ratio.

        L2 (oldest ~20%): summarise (LLM) or fold (deterministic) into one user message.
        L1 (next ~30%):    truncate oversized tool results.
        L0 (newest ~50%):  kept verbatim.

        Returns a `context_compressed` event dict, or None when nothing was compressed.
        """
        window = max(WINDOW_MIN, min(WINDOW_MAX, int(self.context_window)))
        before = estimate_messages_tokens(self.messages)
        if before <= int(window * TRIGGER_RATIO) or len(self.messages) <= 1:
            return None

        l0_budget = max(1, int(window * L0_RATIO))
        l1_budget = max(1, int(window * L1_RATIO))
        sizes = [estimate_tokens(json.dumps(m, ensure_ascii=False)) for m in self.messages]
        n = len(self.messages)

        # L0: newest messages within l0_budget
        acc = 0
        cut0 = n
        for i in range(n - 1, 0, -1):
            if cut0 < n and acc + sizes[i] > l0_budget:
                break
            acc += sizes[i]
            cut0 = i
        cut0 = self._align_back(cut0)

        # L1: messages just before L0 within l1_budget
        acc = 0
        cut1 = cut0
        for i in range(cut0 - 1, 0, -1):
            if cut1 < cut0 and acc + sizes[i] > l1_budget:
                break
            acc += sizes[i]
            cut1 = i
        cut1 = self._align_back(cut1)

        levels: list[int] = []
        summarized = False
        new_messages = [self.messages[0]]  # system prompt survives untouched

        # L2
        if cut1 > 1:
            l2_messages = self.messages[1:cut1]
            if self.summarize and self.model.get("api_key"):
                summary = self._summarize(l2_messages)
                summarized = not summary.startswith(_HEADER_FOLDED)
            else:
                summary = _HEADER_FOLDED
            new_messages.append({"role": "user", "content": summary})
            levels.append(2)

        # L1
        l1_applied = False
        for m in self.messages[cut1:cut0]:
            nm, changed = self._l1_truncate(m)
            new_messages.append(nm)
            l1_applied = l1_applied or changed
        if l1_applied:
            levels.append(1)

        # L0
        new_messages.extend(self.messages[cut0:])
        self.messages = new_messages

        # Fallback: still over the target — cut the single largest message.
        if estimate_messages_tokens(self.messages) > int(window * TARGET_RATIO):
            self._truncate_largest()

        after = estimate_messages_tokens(self.messages)
        return {
            "type": "context_compressed",
            "levels": sorted(levels),
            "before_tokens": before,
            "after_tokens": after,
            "freed_tokens": max(0, before - after),
            "summarized": summarized,
            "at": time.time(),
        }

    def _usage_event(self) -> dict:
        return {
            "type": "context_usage",
            "current_tokens": estimate_messages_tokens(self.messages),
            "window_tokens": int(self.context_window),
        }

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
                compressed = self._compress_context()
                if compressed is not None:
                    yield compressed
                    yield self._usage_event()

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
                yield self._usage_event()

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
