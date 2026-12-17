"""Permission modes: gate write/edit/bash tools.

Four modes, applied at the Agent gate (not inside the tools):
  full       allow everything
  workspace  write/edit inside the workspace are allowed; outside → ask; bash → ask
  ask        write/edit/bash all require approval
  deny       write/edit/bash are refused
"""
from __future__ import annotations

import os

__all__ = ["MODES", "LABELS", "decide", "resolve_path", "in_workspace"]

MODES = ("full", "workspace", "ask", "deny")
LABELS = {"full": "完全权限", "workspace": "工作区修改", "ask": "审批", "deny": "全禁止"}

_GATED = ("write", "edit", "bash")


def resolve_path(cwd: str, target: str) -> str:
    """Resolve a tool `path` argument against the workspace, without importing tools."""
    if not target:
        return cwd
    p = os.path.expanduser(str(target))
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.abspath(p)


def in_workspace(path: str, cwd: str) -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(cwd)]) == os.path.abspath(cwd)
    except ValueError:
        return False  # different drive on Windows → definitely outside


def decide(mode: str, name: str, args: dict, cwd: str) -> str:
    """Return "allow" / "ask" / "deny" for a tool call."""
    if name not in _GATED:
        return "allow"
    if mode == "full":
        return "allow"
    if mode == "deny":
        return "deny"
    if mode == "ask":
        return "ask"
    if mode == "workspace":
        if name == "bash":
            return "ask"  # bash can't reliably be scoped to a path
        path = resolve_path(cwd, str((args or {}).get("path") or ""))
        return "allow" if in_workspace(path, cwd) else "ask"
    return "allow"  # unknown/empty mode → no gating (plain Agent stays unchanged)
