"""Management tools for the main (single-chat) agent: list / create bots and groups.

Kept separate from web.py (no web import) so it cannot create an import cycle; web.py
passes a `group_synced` callback in, so a freshly created group lands in its live registry
and shows up in /api/groups immediately.

These tools are ONLY for the main conversation agent. Group members must not receive them
(they manage themselves by talking, not by creating more members).
"""
from __future__ import annotations

import json
import os

from . import groups as groups_mod
from . import skills as skills_mod

__all__ = ["build_manage_tools", "MANAGE_TOOL_NAMES"]

MANAGE_TOOL_NAMES = ("list_bots", "create_bot", "list_groups", "create_group")


def _bot_summary(bot: dict) -> dict:
    return {
        "id": bot.get("id"),
        "name": bot.get("name"),
        "role": bot.get("role"),
        "color": bot.get("color"),
        "skills": bot.get("skills") or [],
        "model": bot.get("model") or "",
        "effort": bot.get("effort") or "",
        "work_dir": bot.get("work_dir") or "",
    }


def _group_summary(group, bots_by_id: dict) -> dict:
    return {
        "id": group.id,
        "name": group.name,
        "members": [
            {"id": mid, "name": bots_by_id.get(mid, {}).get("name", mid)} for mid in group.members
        ],
        "created": group.created,
    }


def _list_bots(args: dict, ctx, base_dir: str, group_synced) -> dict:
    bots = groups_mod.load_bots(base_dir)
    return {"content": json.dumps([_bot_summary(b) for b in bots], ensure_ascii=False)}


def _create_bot(args: dict, ctx, base_dir: str, group_synced) -> dict:
    skills_dir = os.path.join(base_dir, "skills")
    state_path = os.path.join(base_dir, "skills-state.json")
    skills = args.get("skills")
    if skills is not None:
        if not isinstance(skills, list):
            return {"content": "创建 bot 失败：skills 必须是数组", "isError": True}
        installed = {s["name"] for s in skills_mod.list_skills(skills_dir, state_path)}
        cleaned: list[str] = []
        for s in skills:
            if not isinstance(s, str) or s.strip() not in installed:
                available = "、".join(sorted(installed)) or "（无）"
                return {"content": f"创建 bot 失败：未知 skill「{s}」。已安装：{available}", "isError": True}
            if s.strip() not in cleaned:
                cleaned.append(s.strip())
        skills = cleaned
    effort = str(args.get("effort") or "").strip()
    if effort not in ("", "low", "medium", "high"):
        return {"content": f"创建 bot 失败：非法 effort「{effort}」（low/medium/high）", "isError": True}
    work_dir = str(args.get("work_dir") or "").strip()
    if work_dir:
        work_dir = os.path.abspath(os.path.expanduser(work_dir))
        if not os.path.isdir(work_dir):
            return {"content": f"创建 bot 失败：work_dir 不是目录：{work_dir}", "isError": True}
    body = {
        "name": args.get("name"),
        "role": args.get("role") or "",
        "system_prompt": args.get("system_prompt") or "",
        "color": args.get("color") if args.get("color") else None,
        "model": str(args.get("model") or "").strip(),
        "effort": effort,
        "work_dir": work_dir,
    }
    if skills is not None:
        body["skills"] = skills
    try:
        bot, _bots = groups_mod.upsert_bot(base_dir, body)
    except groups_mod.GroupError as err:
        return {"content": f"创建 bot 失败：{err.message}", "isError": True}
    return {"content": json.dumps(_bot_summary(bot), ensure_ascii=False)}


def _list_groups(args: dict, ctx, base_dir: str, group_synced) -> dict:
    bots_by_id = {b["id"]: b for b in groups_mod.load_bots(base_dir)}
    meta = groups_mod.scan_groups(base_dir)
    out = []
    for gid in sorted(meta):
        info = meta[gid]
        out.append({
            "id": gid,
            "name": info["name"],
            "members": [
                {"id": mid, "name": bots_by_id.get(mid, {}).get("name", mid)} for mid in info["members"]
            ],
            "created": info["created"],
        })
    return {"content": json.dumps(out, ensure_ascii=False)}


def _create_group(args: dict, ctx, base_dir: str, group_synced) -> dict:
    name = args.get("name")
    raw_members = args.get("members")
    if not isinstance(raw_members, list) or not raw_members:
        return {"content": "创建群失败：members 必须是非空数组（已有 bot 的名字或 id）", "isError": True}

    bots = groups_mod.load_bots(base_dir)
    by_id = {b["id"]: b for b in bots}
    by_name = {b["name"]: b for b in bots}
    ids: list[str] = []
    unknown: list[str] = []
    for m in raw_members:
        m = str(m).strip()
        bot = by_id.get(m) or by_name.get(m)
        if bot is None:
            unknown.append(m)
        elif bot["id"] not in ids:
            ids.append(bot["id"])
    if unknown:
        available = "、".join(b["name"] for b in bots) or "（还没有 bot）"
        return {
            "content": f"创建群失败：找不到这些成员：{', '.join(unknown)}。现有 bot：{available}（先 create_bot 再建群）",
            "isError": True,
        }

    try:
        group = groups_mod.create_group(base_dir, name, ids, ctx.cwd)
    except groups_mod.GroupError as err:
        return {"content": f"创建群失败：{err.message}", "isError": True}
    if group_synced is not None:
        group_synced(group)
    bots_by_id = {b["id"]: b for b in groups_mod.load_bots(base_dir)}
    return {"content": json.dumps(_group_summary(group, bots_by_id), ensure_ascii=False)}


def build_manage_tools(base_dir: str, group_synced=None) -> list[dict]:
    """The four management tools, bound to `base_dir` and an optional group-sync callback.

    group_synced: fn(group) invoked after create_group so the caller can register the new
    group in its live registry (and it shows up without a restart).
    """
    def bind(fn):
        def execute(args, ctx):
            return fn(args, ctx, base_dir, group_synced)
        return execute

    return [
        {
            "name": "list_bots",
            "description": (
                "List the existing bots (chat members): id, name, role, color. Call this first "
                "when the user wants to reuse a bot or see who is available for a group."
            ),
            "parameters": {"type": "object", "properties": {}},
            "execute": bind(_list_bots),
        },
        {
            "name": "create_bot",
            "description": (
                "Create a new bot (chat member). name is required: 1-24 characters, no whitespace, "
                "unique. role / system_prompt / color / skills / model / effort / work_dir are optional. "
                "Call this when the user asks to add a bot."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "bot name (required, unique, no whitespace, ≤24 chars)"},
                    "role": {"type": "string", "description": "short role label (optional)"},
                    "system_prompt": {"type": "string", "description": "persona / system prompt (optional)"},
                    "color": {"type": "string", "description": "palette color (optional)"},
                    "skills": {"type": "array", "items": {"type": "string"}, "description": "skill names this bot may use (optional; must be already installed)"},
                    "model": {"type": "string", "description": "model id this bot uses (optional; empty = global default)"},
                    "effort": {"type": "string", "description": "reasoning effort: low / medium / high (optional; empty = default)"},
                    "work_dir": {"type": "string", "description": "working directory for this bot (optional; empty = group cwd)"},
                },
                "required": ["name"],
            },
            "execute": bind(_create_bot),
        },
        {
            "name": "list_groups",
            "description": (
                "List the existing group chats: id, name, members (id + name), created. Call this "
                "to see existing groups before creating one."
            ),
            "parameters": {"type": "object", "properties": {}},
            "execute": bind(_list_groups),
        },
        {
            "name": "create_group",
            "description": (
                "Create a new group chat. name is required; members is a required array of existing "
                "bot names or bot ids (1-4, create them first with create_bot if they don't exist)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "group name (required)"},
                    "members": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "existing bot names or ids (required, 1-4)",
                    },
                },
                "required": ["name", "members"],
            },
            "execute": bind(_create_group),
        },
    ]
