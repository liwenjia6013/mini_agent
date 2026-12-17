"""A pending bash approval, signalled by the page. Shared by single chat and group chat."""
from __future__ import annotations

import threading

__all__ = ["Approval"]


class Approval:
    def __init__(self, rid: str, command: str, tool: str = "") -> None:
        self.rid = rid
        self.command = command
        self.tool = tool
        self.done = threading.Event()
        self.allow = False
