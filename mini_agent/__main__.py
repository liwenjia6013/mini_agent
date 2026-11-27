"""CLI: `python -m mini_agent [prompt]` runs one turn, no prompt starts a REPL.
`--json` emits one JSON event per line on stdout instead of printing text.

Config comes from the same env vars pi uses:
  OPENAI_BASE_URL / LLM_BASE_URL   OPENAI_API_KEY / LLM_API_KEY   OPENAI_MODEL / LLM_MODEL
"""
from __future__ import annotations

import json
import os
import sys

if __package__ in (None, ""):  # ran as a file (`python3 mini_agent/__main__.py`), not as a module
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "mini_agent"

from .core import Agent, tolerate_console_encoding

__all__ = ["main"]


def _model_config() -> dict:
    env = os.environ
    return {
        "base_url": env.get("OPENAI_BASE_URL") or env.get("LLM_BASE_URL") or "https://api.openai.com/v1",
        "api_key": env.get("OPENAI_API_KEY") or env.get("LLM_API_KEY") or "",
        "model": env.get("OPENAI_MODEL") or env.get("LLM_MODEL") or "gpt-4o-mini",
        "temperature": float(env["LLM_TEMPERATURE"]) if env.get("LLM_TEMPERATURE") else None,
        "max_tokens": int(env["LLM_MAX_TOKENS"]) if env.get("LLM_MAX_TOKENS") else None,
    }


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
        cwd = os.path.abspath(args[i + 1])
        del args[i : i + 2]
    prompt = " ".join(args).strip()

    agent = Agent(model=_model_config(), cwd=cwd)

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


if __name__ == "__main__":
    raise SystemExit(main())
