"""delegate_work / cancel_work / note_bot for group-member bots.

These tools live on group members only (mounted in GroupSession._run_bot). The heavy
work-lifecycle logic (recording work_start/work_end, keeping `works`) lives on GroupSession;
this module only shapes the tool arguments and talks to it through the passed closures.
"""
from __future__ import annotations

import json

__all__ = ["build_work_tools"]


def build_work_tools(self_bot, resolve, create_work, cancel_work, note, outbox,
                     work_id=None, ask_back=None, answer_work=None) -> list[dict]:
    """self_bot: {id, name}. resolve(ref)->(id,name)|None. create_work(from_id,from_name,
    to_id,to_name,goal)->work dict. cancel_work(id, from_id)->(ok, msg). note(...)->None.
    outbox: list the delegate_work/answer_work tools append to (drained by the scheduler).
    work_id: the work this run is executing (None = not a work turn), for ask_back.
    ask_back(work_id, question)->None; answer_work(work_id, answer)->(ok, msg)."""

    def _delegate(args, ctx):
        to = str(args.get("to") or "").strip()
        goal = str(args.get("goal") or "").strip()
        if not to or not goal:
            return {"content": "delegate_work 需要 to 和 goal", "isError": True}
        target = resolve(to)
        if target is None:
            return {"content": f"找不到成员：{to}", "isError": True}
        tid, tname = target
        if tid == self_bot["id"]:
            return {"content": "不能把工作委派给自己", "isError": True}
        work = create_work(self_bot["id"], self_bot["name"], tid, tname, goal)
        outbox.append({"id": work["id"], "to_id": tid, "from_name": self_bot["name"], "goal": goal})
        return {"content": json.dumps({"id": work["id"], "to": tname, "goal": goal}, ensure_ascii=False)}

    def _cancel(args, ctx):
        wid = str(args.get("id") or "").strip()
        if not wid:
            return {"content": "cancel_work 需要 id", "isError": True}
        ok, msg = cancel_work(wid, self_bot["id"])
        if not ok:
            return {"content": msg, "isError": True}
        return {"content": msg}

    def _note(args, ctx):
        to = str(args.get("to") or "").strip()
        text = str(args.get("note") or "").strip()
        if not to or not text:
            return {"content": "note_bot 需要 to 和 note", "isError": True}
        target = resolve(to)
        if target is None:
            return {"content": f"找不到成员：{to}", "isError": True}
        tid, tname = target
        note(self_bot["id"], self_bot["name"], tid, tname, text)
        return {"content": f"已给 {tname} 留了便条"}

    def _ask(args, ctx):
        if work_id is None:
            return {"content": "当前没有在执行工单，无法 ask_back", "isError": True}
        q = str(args.get("question") or "").strip()
        if not q:
            return {"content": "ask_back 需要 question", "isError": True}
        ask_back(work_id, q)
        return {"content": json.dumps({"id": work_id, "question": q}, ensure_ascii=False)}

    def _answer(args, ctx):
        wid = str(args.get("work_id") or "").strip()
        ans = str(args.get("answer") or "").strip()
        if not wid or not ans:
            return {"content": "answer_work 需要 work_id 和 answer", "isError": True}
        ok, msg = answer_work(wid, ans)
        if not ok:
            return {"content": msg, "isError": True}
        return {"content": msg}

    return [
        {
            "name": "delegate_work",
            "description": (
                "把一件具体工作委派给另一个群成员，对方完成后结果会回报给你。"
                "to 是成员名字或 id；goal 是要交给对方做的具体工作。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "成员名字或 id"},
                    "goal": {"type": "string", "description": "要交给对方做的具体工作"},
                },
                "required": ["to", "goal"],
            },
            "execute": _delegate,
        },
        {
            "name": "cancel_work",
            "description": "取消自己发起的、尚未结束的工单。id 是工单 id（如 W1）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "工单 id（W1、W2…）"},
                },
                "required": ["id"],
            },
            "execute": _cancel,
        },
        {
            "name": "note_bot",
            "description": "给某个成员留一条静默便条，不唤醒对方、不让对方回答。to 是成员名字或 id，note 是内容。",
            "parameters": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "成员名字或 id"},
                    "note": {"type": "string", "description": "便条内容"},
                },
                "required": ["to", "note"],
            },
            "execute": _note,
        },
        {
            "name": "ask_back",
            "description": (
                "执行工单时向发起者问一个阻塞性问题，工单进入等待。"
                "只能在正在执行某个工单的回合调用；question 是要问的问题。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "要问发起者的问题"},
                },
                "required": ["question"],
            },
            "execute": _ask,
        },
        {
            "name": "answer_work",
            "description": (
                "回答工单执行者 ask_back 的问题，让其继续完成工单。"
                "work_id 是工单 id（如 W1），answer 是你的回答。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "work_id": {"type": "string", "description": "工单 id（W1、W2…）"},
                    "answer": {"type": "string", "description": "回答内容"},
                },
                "required": ["work_id", "answer"],
            },
            "execute": _answer,
        },
    ]
