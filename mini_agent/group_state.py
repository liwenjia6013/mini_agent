"""Group collaboration state: goal / task board / todo list (DS Bot style).

The state is stored as `group_state` events in the group jsonl (replayed by load_group)
and kept in memory on the GroupSession. The three tools here are ONLY mounted on
group-member bots — never on the main single-chat agent.
"""
from __future__ import annotations

import copy
import json
import time
import uuid

__all__ = ["default_state", "build_group_state_tools", "GOAL_STATUSES", "TASK_STATUSES"]

GOAL_STATUSES = ("active", "paused", "completed", "stopped")
STAGE_TASK_STATUSES = ("pending", "working", "done")
TASK_STATUSES = ("open", "working", "review", "blocked", "done", "cancelled")


def default_state() -> dict:
    return {"goal": None, "tasks": [], "todos": []}


def _now() -> float:
    return time.time()


def _err(msg: str) -> tuple[bool, str]:
    return True, msg


# ------------------------------------------------------------------- goal
def _apply_goal(state: dict, action: str, args: dict) -> tuple[dict, str, bool]:
    new = copy.deepcopy(state)
    goal = new["goal"]

    if action == "show":
        return new, json.dumps(goal, ensure_ascii=False), False

    if action == "start":
        title = str(args.get("title") or "").strip()
        objective = str(args.get("objective") or "").strip()
        acceptance = str(args.get("acceptance") or "").strip()
        if not title or not objective or not acceptance:
            return new, "start 需要 title、objective、acceptance", True
        if goal is not None and goal.get("status") in ("active", "paused"):
            return new, "已有进行中的目标，先 stop 或 complete", True
        stages: list[dict] = []
        raw_stages = args.get("stages")
        if raw_stages is not None:
            if not isinstance(raw_stages, list) or not raw_stages:
                return new, "stages 必须是非空数组", True
            for i, s in enumerate(raw_stages):
                if not isinstance(s, dict) or not str(s.get("title") or "").strip():
                    return new, "每个 stage 需要 title", True
                tasks = []
                for t in (s.get("tasks") or []):
                    if isinstance(t, dict) and t.get("bot") and t.get("task"):
                        tasks.append({
                            "id": f"t{len(tasks) + 1}",
                            "bot": str(t["bot"]),
                            "task": str(t["task"]),
                            "status": "pending",
                        })
                stages.append({
                    "title": str(s["title"]).strip(),
                    "acceptance": str(s.get("acceptance") or "").strip(),
                    "tasks": tasks,
                    "status": "current" if i == 0 else "pending",
                })
        new["goal"] = {
            "title": title,
            "objective": objective,
            "acceptance": acceptance,
            "constraints": [str(c) for c in (args.get("constraints") or []) if str(c).strip()],
            "status": "active",
            "stage": 1,
            "stages": stages,
            "created": _now(),
            "updated": _now(),
        }
        return new, json.dumps(new["goal"], ensure_ascii=False), False

    if goal is None:
        return new, "还没有群目标，先 group_goal start", True

    if action == "pass":
        evidence = str(args.get("evidence") or "").strip()
        if not evidence:
            return new, "pass 需要 evidence", True
        if not goal["stages"]:
            return new, "目标没有 stages，无法 pass", True
        idx = min(goal["stage"], len(goal["stages"])) - 1
        goal["stages"][idx]["evidence"] = evidence
        goal["stages"][idx]["status"] = "passed"
        if goal["stage"] < len(goal["stages"]):
            goal["stage"] += 1
            goal["stages"][goal["stage"] - 1]["status"] = "current"
        goal["updated"] = _now()
        return new, json.dumps(goal, ensure_ascii=False), False

    if action == "rework":
        reason = str(args.get("reason") or "").strip()
        if not reason:
            return new, "rework 需要 reason", True
        if goal["stages"]:
            idx = min(goal["stage"], len(goal["stages"])) - 1
            goal["stages"][idx]["evidence"] = None
            goal["stages"][idx]["status"] = "current"
        goal["rework_reason"] = reason
        goal["updated"] = _now()
        return new, json.dumps(goal, ensure_ascii=False), False

    if action == "task":
        bot = str(args.get("bot") or "").strip()
        status = str(args.get("status") or "").strip()
        task_id = str(args.get("task_id") or "").strip()
        if not bot or status not in STAGE_TASK_STATUSES:
            return new, f"task 需要 bot 和 status（{STAGE_TASK_STATUSES}）", True
        if not goal["stages"]:
            return new, "目标没有 stages", True
        idx = min(goal["stage"], len(goal["stages"])) - 1
        matched = 0
        for t in goal["stages"][idx]["tasks"]:
            if t["bot"] != bot:
                continue
            if task_id and t["id"] != task_id:
                continue
            t["status"] = status
            matched += 1
        if matched == 0:
            return new, f"当前 stage 找不到 bot「{bot}」的任务", True
        goal["updated"] = _now()
        return new, json.dumps(goal["stages"][idx]["tasks"], ensure_ascii=False), False

    if action == "complete":
        # no stages = no gate (a stage-less goal completes directly)
        if goal["stages"] and not all(s.get("evidence") for s in goal["stages"]):
            return new, "所有 stage 通过后才能 complete", True
        goal["status"] = "completed"
        goal["summary"] = str(args.get("summary") or "").strip()
        for s in goal["stages"]:
            s["status"] = "passed"
        goal["updated"] = _now()
        return new, json.dumps(goal, ensure_ascii=False), False

    if action == "stop":
        reason = str(args.get("reason") or "").strip()
        if not reason:
            return new, "stop 需要 reason", True
        goal["status"] = "stopped"
        goal["evidence"] = reason
        goal["updated"] = _now()
        return new, json.dumps(goal, ensure_ascii=False), False

    if action == "revise":
        if "title" in args:
            goal["title"] = str(args["title"] or "").strip() or goal["title"]
        if "objective" in args:
            goal["objective"] = str(args["objective"] or "").strip()
        if "acceptance" in args:
            goal["acceptance"] = str(args["acceptance"] or "").strip()
        if "constraints" in args and isinstance(args["constraints"], list):
            goal["constraints"] = [str(c) for c in args["constraints"] if str(c).strip()]
        goal["updated"] = _now()
        return new, json.dumps(goal, ensure_ascii=False), False

    if action in ("pause", "resume"):
        goal["status"] = "paused" if action == "pause" else "active"
        goal["updated"] = _now()
        return new, json.dumps(goal, ensure_ascii=False), False

    return new, f"未知 goal action：{action}", True


# ------------------------------------------------------------------- tasks
def _apply_task(state: dict, action: str, args: dict) -> tuple[dict, str, bool]:
    new = copy.deepcopy(state)
    tasks = new["tasks"]

    if action == "show":
        return new, json.dumps(tasks, ensure_ascii=False), False

    if action == "open":
        text = str(args.get("goal") or "").strip()
        if not text:
            return new, "open 需要 goal（任务描述）", True
        task = {
            "id": uuid.uuid4().hex[:8],
            "goal": text,
            "status": "open",
            "created": _now(),
            "updated": _now(),
        }
        tasks.append(task)
        return new, json.dumps(task, ensure_ascii=False), False

    def find(tid):
        for t in tasks:
            if t["id"] == tid:
                return t
        return None

    tid = str(args.get("id") or "").strip()

    if action == "update":
        t = find(tid)
        if t is None:
            return new, f"找不到任务：{tid}", True
        status = str(args.get("status") or "").strip()
        if status and status in TASK_STATUSES:
            t["status"] = status
        elif status:
            return new, f"非法 status：{status}（{TASK_STATUSES}）", True
        if "progress" in args:
            t["progress"] = str(args.get("progress") or "").strip()
        t["updated"] = _now()
        return new, json.dumps(t, ensure_ascii=False), False

    if action == "complete":
        t = find(tid)
        if t is None:
            return new, f"找不到任务：{tid}", True
        t["status"] = "done"
        t["result"] = str(args.get("result") or "").strip()
        t["updated"] = _now()
        return new, json.dumps(t, ensure_ascii=False), False

    if action == "cancel":
        t = find(tid)
        if t is None:
            return new, f"找不到任务：{tid}", True
        t["status"] = "cancelled"
        t["reason"] = str(args.get("reason") or "").strip()
        t["updated"] = _now()
        return new, json.dumps(t, ensure_ascii=False), False

    return new, f"未知 task action：{action}", True


# ------------------------------------------------------------------- todos
def _apply_todo(state: dict, action: str, args: dict) -> tuple[dict, str, bool]:
    new = copy.deepcopy(state)
    todos = new["todos"]

    if action == "list":
        return new, json.dumps(todos, ensure_ascii=False), False

    if action == "add":
        text = str(args.get("text") or "").strip()
        if not text:
            return new, "add 需要 text", True
        todos.append({"id": uuid.uuid4().hex[:8], "text": text, "done": False})
        return new, json.dumps(todos[-1], ensure_ascii=False), False

    def find(tid):
        for t in todos:
            if t["id"] == tid:
                return t
        return None

    if action == "check":
        t = find(str(args.get("id") or "").strip())
        if t is None:
            return new, f"找不到待办：{args.get('id')}", True
        t["done"] = bool(args.get("done", True))
        return new, json.dumps(t, ensure_ascii=False), False

    if action == "remove":
        tid = str(args.get("id") or "").strip()
        before = len(todos)
        new["todos"] = [t for t in todos if t["id"] != tid]
        if len(new["todos"]) == before:
            return new, f"找不到待办：{tid}", True
        return new, json.dumps(new["todos"], ensure_ascii=False), False

    if action == "clear":
        new["todos"] = [t for t in todos if not t["done"]]
        return new, json.dumps(new["todos"], ensure_ascii=False), False

    return new, f"未知 todo action：{action}", True


# ------------------------------------------------------------------ factory
def build_group_state_tools(get_state, set_state) -> list[dict]:
    """The three collaboration tools. get_state() -> current snapshot dict;
    set_state(dict) -> persist the snapshot and broadcast a group_state event."""

    def make(name, description, properties, required, apply):
        def execute(args, ctx):
            state = get_state()
            new_state, content, is_error = apply(state, args.get("action"), args)
            if is_error:
                return {"content": content, "isError": True}
            if new_state != state:  # read-only actions (show/list) must not broadcast
                set_state(new_state)
            return {"content": content}

        return {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {"action": {"type": "string", "description": "要执行的动作"}, **properties},
                "required": ["action", *required],
            },
            "execute": execute,
        }

    return [
        make(
            "group_goal",
            "管理群目标：分阶段目标 + 验收。start 建立目标（title/objective/acceptance/stages），"
            "show 查看，pass 通过当前阶段（需 evidence）、rework 退回（需 reason）、"
            "task 更新某阶段某成员任务的状态、complete 全部通过后完结、stop 停止。",
            {
                "title": {"type": "string"}, "objective": {"type": "string"},
                "acceptance": {"type": "string"},
                "constraints": {"type": "array", "items": {"type": "string"}},
                "stages": {"type": "array", "items": {"type": "object"}},
                "evidence": {"type": "string"}, "reason": {"type": "string"},
                "bot": {"type": "string"}, "task_id": {"type": "string"},
                "status": {"type": "string"}, "summary": {"type": "string"},
            },
            [], _apply_goal,
        ),
        make(
            "group_task",
            "管理共享任务板。show 查看、open 建任务（goal 为任务描述）、"
            "update 改状态/进度（id+status+progress）、complete 标记完成（id+result）、cancel 取消（id+reason）。",
            {
                "goal": {"type": "string"}, "id": {"type": "string"},
                "status": {"type": "string"}, "progress": {"type": "string"},
                "result": {"type": "string"}, "reason": {"type": "string"},
            },
            [], _apply_task,
        ),
        make(
            "group_todo",
            "管理共享待办清单。list 查看、add 加一条（text）、check 勾选/取消（id+done）、"
            "remove 删除（id）、clear 清除已完成的。",
            {
                "text": {"type": "string"}, "id": {"type": "string"},
                "done": {"type": "boolean"},
            },
            [], _apply_todo,
        ),
    ]
