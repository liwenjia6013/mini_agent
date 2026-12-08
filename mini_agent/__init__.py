"""mini_agent — a Python port of pi-agent-core: one loop, seven tools, no SDK."""
from __future__ import annotations

from .core import (
    DEFAULT_SYSTEM_PROMPT,
    Agent,
    ToolContext,
    estimate_messages_tokens,
    estimate_tokens,
    parse_args,
    tolerate_console_encoding,
)
from .llm import build_tool_spec, chat_once, normalize_base_url, stream_chat
from .tools import (
    TOOL_NAMES,
    build_tools,
    create_bash_tool,
    create_edit_tool,
    create_find_tool,
    create_grep_tool,
    create_ls_tool,
    create_read_tool,
    create_write_tool,
    default_tools,
)

__all__ = [
    "Agent",
    "DEFAULT_SYSTEM_PROMPT",
    "TOOL_NAMES",
    "ToolContext",
    "build_tool_spec",
    "build_tools",
    "chat_once",
    "create_bash_tool",
    "create_edit_tool",
    "create_find_tool",
    "create_grep_tool",
    "create_ls_tool",
    "create_read_tool",
    "create_write_tool",
    "default_tools",
    "estimate_messages_tokens",
    "estimate_tokens",
    "normalize_base_url",
    "parse_args",
    "stream_chat",
    "tolerate_console_encoding",
]
__version__ = "0.1.0"
