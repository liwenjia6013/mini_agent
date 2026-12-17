"""ask_user: block the agent until the user answers a card in the UI.

The Ask object is a pending question with a done Event; the ask_user tool sets it on the
Session, waits (with timeout / abort), then returns the user's answer. Only the main
single-chat agent gets this tool.
"""
from __future__ import annotations

import threading
import time
import uuid

__all__ = ["Ask", "ASK_TIMEOUT", "ASK_TOOL_NAMES", "build_ask_tool"]

ASK_TIMEOUT = 300  # seconds a question waits before timing out
ASK_TOOL_NAMES = ("ask_user",)


class Ask:
    def __init__(self, rid: str, question: str, options: list[str]) -> None:
        self.rid = rid
        self.question = question
        self.options = list(options or [])
        self.answer: str | None = None
        self.cancelled = False
        self.done = threading.Event()


def build_ask_tool(session) -> dict:
    def execute(args, ctx):
        question = str(args.get("question") or "").strip()
        if not question:
            return {"content": "ask_user 需要 question", "isError": True}
        options = args.get("options")
        if options is None:
            options = []
        elif not isinstance(options, list) or any(not isinstance(o, str) for o in options):
            return {"content": "options 必须是字符串数组", "isError": True}
        options = [o.strip() for o in options]
        if len(options) > 10:
            return {"content": "options 最多 10 个", "isError": True}
        if session.ask is not None and not session.ask.done.is_set():
            return {"content": "已有问题在等回答", "isError": True}

        ask = Ask(uuid.uuid4().hex[:8], question, options)
        session.ask = ask
        try:
            deadline = time.monotonic() + ASK_TIMEOUT
            while not ask.done.is_set():
                if ctx.abort.is_set():
                    ask.cancelled = True
                    ask.done.set()
                    break
                if time.monotonic() > deadline:
                    break
                ask.done.wait(0.2)
            if ask.cancelled or ctx.abort.is_set():
                return {"content": "已中止", "isError": True}
            if ask.answer is None:
                return {"content": "用户没有回答（超时）", "isError": True}
            return {"content": f"用户回答：{ask.answer}"}
        finally:
            if session.ask is ask:
                session.ask = None

    return {
        "name": "ask_user",
        "description": (
            "向用户提一个问题并等待回答（在聊天里显示一张提问卡）。question 是问题；"
            "options 是可选的选项列表（≤10 个，用户也可以自由输入）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要问用户的问题"},
                "options": {"type": "array", "items": {"type": "string"}, "description": "可选答案（≤10 个）"},
            },
            "required": ["question"],
        },
        "execute": execute,
    }
