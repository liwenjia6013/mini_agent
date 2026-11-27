# mini_agent

Python port of [`@pi/agent-core`](../../pi_tool/packages/agent-core) — one agent loop, seven tools, **stdlib only** (no SDK, no deps).

```
mini_agent/
  llm.py    OpenAI-compatible /chat/completions SSE client + tool_call reassembly
  core.py   Agent loop, events, ToolContext, system prompt
  tools.py  read / write / edit / bash / grep / find / ls
  __main__.py  CLI (REPL or one-shot, --json for JSONL events)
  web.py    Web UI server (http.server + SSE), approval handshake for bash
  web/      index.html / app.css / app.js — no build step, no framework
tests/      fake-SSE-server end-to-end checks for the loop and the web layer
```

## Use

```bash
export OPENAI_BASE_URL=https://api.openai.com/v1   # or LLM_BASE_URL
export OPENAI_API_KEY=sk-...                       # or LLM_API_KEY
export OPENAI_MODEL=gpt-4o-mini                    # or LLM_MODEL

python3 -m mini_agent "fix the failing test"   # one turn, then exit
python3 -m mini_agent                          # REPL, Ctrl-C aborts a turn
python3 -m mini_agent --json --cwd . "..."     # JSONL events on stdout
python3 -m mini_agent.web --port 8765 --cwd .  # web UI at http://127.0.0.1:8765
python3 tests/test_mini_agent.py               # 9 checks, no API key needed
python3 tests/test_web.py                      # 20 checks: SSE, replay, approval, CSRF, persistence, scale
```

The web UI drives the same `Agent.run` the CLI does and streams its events to the page:
markdown answers, collapsible thinking, tool cards with args + output, and a **Run / Deny**
prompt before every shell command (`ask before shell`, on by default).

`POST /api/chat` only *starts* a turn (202); the page tails `GET /api/events?session=…&since=N`
over `EventSource`. That split is what lets a turn outlive its tab: close the browser mid-run,
reopen, and the page re-attaches and catches up from the last `seq` it rendered. Heartbeats
every 15s keep a long tool call from looking like a dead stream, and `stream_end` closes it.

**Sessions persist** to `~/.mini_agent/sessions/<id>.jsonl` (mode 0600, append-only): every
event for replay, plus a `_messages` record of the model context so a resumed chat keeps its
tool results. The newest chat for the workspace reopens on restart; `×` deletes one.

Both sides of that scale. Indexing a transcript reads only its **first line and last 256KB**
(title/cwd/created from the `_session` record, message count from the final `_messages`) —
300 chats totalling 211MB index in 240ms instead of 2.4s. Opening one sends the last 800
events plus an `offset`, with a one-click "load earlier" for the rest; a 1200-turn chat opens
in 30ms and 380 DOM nodes instead of 1.3s and 15,000.

**Settings** (`⚙` or ⌘,) saves base URL, API key, model, temperature, max tokens, max turns,
**which of the seven tools are offered at all**, system prompt and the shell-approval default to
`~/.mini_agent/settings.json` (mode 0600 — it holds the key). Env vars only seed that file; after that the file wins. Saving applies to
live sessions too, and **Test connection** makes one real call instead of pretending. The key
never travels back to the browser — it only ever sees `••••1234`.

```python
from mini_agent import Agent

agent = Agent(model={"base_url": "...", "api_key": "...", "model": "..."}, cwd=".")
for event in agent.run("what does main.py do?"):
    print(event["type"], event.get("text") or event.get("name") or "")
```

Events mirror pi's `AgentEvent`: `agent_start, turn_start, text_delta, thinking_delta, tool_start, tool_end, turn_end, agent_end, error` (plus `context_trimmed` when history was dropped, and `stream_end` on the web SSE tail).

**Context never grows without bound.** Every model call trims the oldest exchanges once the
history passes `MAX_CONTEXT_CHARS` (200k chars ≈ 50k tokens, so it fits a 64k-token window):
the system prompt and the newest turns survive, and the kept suffix never starts on a `tool`
message — that orphan is a 400 from every OpenAI-compatible API. Without this, a long enough
chat gets a permanent rejection, and with sessions persisted there is no restart to clear it.

## Dropped vs. pi-agent-core

| pi | here | why |
|---|---|---|
| `ideActions.ts` (12 IDE tools) | — | exists to proxy VSCode/IDEA APIs; there is no IDE in a terminal |
| `rpc.ts` (JSONL stdin/stdout RPC) | `--json` event stream | the RPC existed for the Kotlin plugin; a pipe of events covers scripted hosts |
| `AbortSignal` | `threading.Event` | `agent.abort()` works from another thread |
| `fetch` + manual SSE buffer | `urllib` line iterator | urllib already yields decoded lines |
| POSIX-only shell | `cmd.exe /d /c` on Windows, `$SHELL` elsewhere | Windows has no `/bin/sh`; the tool description tells the model to stay portable |
| `grep` / `find` / `ls` (official SDK) | **included** | pi_tool has none of the three, so the model had to `bash grep` or read files one by one |

Custom tools are plain dicts (`name` / `description` / `parameters` / `execute(args, ctx)`);
unlike pi's `Agent`, `Agent.run` yields events instead of calling a callback, and
`approve(name, args) -> bool` gates `bash`.
