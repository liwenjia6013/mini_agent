"""CLI: `python -m mini_agent [prompt]` runs one turn, no prompt starts a REPL.
`--json` emits one JSON event per line on stdout instead of printing text.

The entry point (`mini_agent/__main__.py`) is a thin shim that calls `main()` here.
"""
from __future__ import annotations

import json
import os
import sys

from .config import model_config
from .core import Agent, tolerate_console_encoding

__all__ = ["main"]


def _print_event(event: dict, json_mode: bool, seen_text: list[bool]) -> None:
    kind = event["type"]
    if json_mode:
        print(json.dumps(event, ensure_ascii=False), flush=True)
        return
    if kind == "text_delta":
        seen_text[0] = True
        sys.stdout.write(event["text"])
        sys.stdout.flush()
    elif kind == "thinking_delta":
        sys.stderr.write(f"\033[2m{event['text']}\033[0m")
        sys.stderr.flush()
    elif kind == "tool_start":
        seen_text[0] = False
        print(f"\n\033[36m→ {event['name']} {json.dumps(event['args'], ensure_ascii=False)[:200]}\033[0m", file=sys.stderr)
    elif kind == "tool_end":
        status = "error" if event["isError"] else "ok"
        first_line = event["content"].strip().splitlines()[0][:160] if event["content"].strip() else ""
        print(f"\033[36m← {event['name']} [{status}] {first_line}\033[0m", file=sys.stderr)
    elif kind == "error":
        print(f"\n\033[31merror: {event['message']}\033[0m", file=sys.stderr)
    elif kind == "agent_end":
        if event["reason"] != "finished":
            print(f"\n[{event['reason']}]", file=sys.stderr)


def _run(agent: Agent, prompt: str, json_mode: bool) -> str:
    seen_text = [False]
    reason = "finished"
    try:
        for event in agent.run(prompt):
            _print_event(event, json_mode, seen_text)
            if event["type"] == "agent_end":
                reason = event["reason"]
    except KeyboardInterrupt:
        agent.abort()
        print("\n[aborted]", file=sys.stderr)
        return "aborted"
    if not json_mode and seen_text[0]:
        print()
    return reason


def main(argv: list[str] | None = None) -> int:
    tolerate_console_encoding()
    args = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in args
    args = [a for a in args if a != "--json"]
    cwd = os.getcwd()
    if "--cwd" in args:
        i = args.index("--cwd")
        if i + 1 >= len(args):
            raise SystemExit("missing value for --cwd")
        cwd = os.path.abspath(args[i + 1])
        del args[i : i + 2]
    prompt = " ".join(args).strip()

    agent = Agent(model=model_config(), cwd=cwd)

    if prompt:
        return 0 if _run(agent, prompt, json_mode) in ("finished", "max_turns") else 1

    print(f"mini_agent · {agent.model['model']} · {cwd}\nCtrl-C aborts a turn, Ctrl-D exits.", file=sys.stderr)
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return 0
        if not line:
            continue
        if line in ("exit", "quit"):
            return 0
        _run(agent, line, json_mode)
