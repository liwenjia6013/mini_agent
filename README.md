# mini_agent

参考 pi-agent 的思想，用 Python 重写：一个 agent loop、七个工具，**只用标准库**（没有 SDK，没有依赖）。

Python port of `@pi/agent-core` — one agent loop, seven tools, **stdlib only** (no SDK, no deps).

```
mini_agent/
  llm.py         OpenAI-compatible /chat/completions SSE client + tool_call reassembly
  core.py        Agent loop, events, ToolContext, system prompt, context compression
  tools.py       read / write / edit / bash / grep / find / ls
  skills.py      skill storage / loading / injection / zip validation
  groups.py      Bot-mode group chat (bot profiles, GroupSession, @mention routing)
  config.py      model config from env vars
  cli.py         CLI logic (REPL / one-shot / --json JSONL)
  web.py         Web UI feature code (settings / Session / Handler)
  web_server.py  Web server launcher (serve / main)
  tray.py        Windows system tray (ctypes-only, import-safe elsewhere)
  manage_tools.py  main-agent tools to create bots/groups in chat
  approval.py    shared bash-approval handle
  __main__.py    thin CLI entry (→ cli.main)
  web/           index.html / app.css / app.js — no build step, no framework
tests/           fake-SSE-server end-to-end checks (9 suites, 229 checks)
```

Windows 托盘版见 [BUILD.md](BUILD.md)：`mini_agent_tray.exe`（无黑框、通知区图标、单实例、
端口回退、开机自启），`run_tray.py` + `mini_agent/tray.py` 实现。

## Use

Run from the **repository root** — `-m` resolves the package, so a stray `cd` into
`mini_agent/` turns relative imports into `ImportError`.

```bash
export OPENAI_BASE_URL=https://api.openai.com/v1   # or LLM_BASE_URL
export OPENAI_API_KEY=sk-...                       # or LLM_API_KEY
export OPENAI_MODEL=gpt-4o-mini                    # or LLM_MODEL

python3 -m mini_agent.web_server --port 8765 --cwd .  # web UI at http://127.0.0.1:8765
python3 -m mini_agent.web --port 8765 --cwd .       # compat alias (same server)
python3 -m mini_agent "fix the failing test"   # one turn, then exit
python3 -m mini_agent                          # REPL, Ctrl-C aborts a turn
python3 -m mini_agent --json --cwd . "..."     # JSONL events on stdout
python3 tests/test_mini_agent.py               # 31 checks, no API key needed
python3 tests/test_web.py                      # 28 checks: SSE, replay, approval, CSRF, persistence, scale, workspace
python3 tests/test_models.py                   # 14 checks: /models derivation, fail-soft /api/models
```

No key in this repo: the UI's ⚙ button saves one to `~/.mini_agent/settings.json` (0600), which
takes precedence over the environment. Running the files directly
(`python3 mini_agent/web.py`) works too — each entry point sets its own `__package__`.

The web UI drives the same `Agent.run` the CLI does and streams its events to the page:
markdown answers, collapsible thinking, tool cards with args + output, and a **Run / Deny**
prompt before every shell command (`ask before shell`, on by default).

`POST /api/chat` only *starts* a turn (202); the page tails `GET /api/events?session=…&since=N`
over `EventSource`. That split is what lets a turn outlive its tab: close the browser mid-run,
reopen, and the page re-attaches and catches up from the last `seq` it rendered. Heartbeats
every 15s keep a long tool call from looking like a dead stream, and `stream_end` closes it.

**The workspace is a scope, not a startup flag.** Click the path in the sidebar footer to
switch directories: `POST /api/workspace {path}` validates it, and the sidebar then lists that
directory's chats only — the newest reopens, or a blank one starts. Previously seen workspaces
are offered as chips, so switching back does not need the path retyped. `--cwd` only sets the
initial one.

**Browse…** opens the real OS folder chooser via `POST /api/workspace/pick`: AppleScript
`choose folder` on macOS, PowerShell `FolderBrowserDialog` on Windows, `zenity`/`kdialog` on
Linux desktops (501 with a message elsewhere, and the text box stays as the fallback). It has
to run on the server — a browser's `webkitdirectory` only ever sees relative paths — so it is
loopback-only and behind the CSRF header, one dialog at a time, and Cancel is a normal answer
rather than an error.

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

**Permission mode** (four levels, global, applies live) gates only `write` / `edit` / `bash`:
`完全权限 full` (everything allowed) · `工作区修改 workspace` (in-workspace write/edit allowed,
outside → approval; bash → approval) · `审批 ask` (default; write/edit/bash all ask) ·
`全禁止 deny` (write/edit/bash refused). Other tools (read/grep/find/ls and the memory/schedule/
secrets/mcp/job/web tools) are never gated.

**The model picker is a dropdown fed by the endpoint.** Opening Settings asks
`GET {base_url}/models` (with the saved key) and offers what the gateway actually serves;
`↻` re-fetches. A gateway that has no `/models`, answers HTML, or rejects the key shows the
reason as a note and flips to a free-text field, so the name can always be typed by hand —
the saved model also always stays in the list, even when the gateway no longer advertises it.
The request is capped at 10s so a slow endpoint cannot freeze the drawer.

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

**群聊可设一个主 Agent**（建群时或群聊顶部「主 Agent」下拉）：不 @ 任何人的消息直接交给它，
它可以用 `delegate_work` 派工单、`@成员` 接龙并负责汇总；@ 了某人时仍由被 @ 的成员回答。

## Dropped vs. pi-agent-core

| pi | here | why |
|---|---|---|
| `ideActions.ts` (12 IDE tools) | — | exists to proxy VSCode/IDEA APIs; there is no IDE in a terminal |
| `rpc.ts` (JSONL stdin/stdout RPC) | `--json` event stream | the RPC existed for the Kotlin plugin; a pipe of events covers scripted hosts |
| `AbortSignal` | `threading.Event` | `agent.abort()` works from another thread |
| `fetch` + manual SSE buffer | `urllib` line iterator | urllib already yields decoded lines |
| POSIX-only shell | Git Bash if installed, else `cmd.exe /d /c` on Windows; `$SHELL` elsewhere | Windows has no `/bin/sh`; the tool description tells the model to stay portable |
| `grep` / `find` / `ls` (official SDK) | **included** | pi_tool has none of the three, so the model had to `bash grep` or read files one by one |

## Windows

Standard library only, no POSIX-only calls (`select`, `fcntl`, `signal`, `fork` are not used),
so the server and the tools run under `py -3 -m mini_agent.web`. What is Windows-specific:

| | how |
|---|---|
| shell | Git Bash if one is installed (**found without `SHELL`**, which Windows never sets — `%ProgramFiles%\Git\bin\bash.exe`), otherwise `cmd.exe /d /c` (`/d` skips AutoRun registry scripts). WSL's `System32\bash.exe` is deliberately not used: it rewrites `C:\` to `/mnt/c/` |
| shell flags | `-c`, not `-lc` — a login shell sources the profile, which prints banners into the tool result and can reorder `PATH` |
| shell output | decoded for the shell that produced it: cmd.exe → OEM code page, bash/git/python → UTF-8. "Try UTF-8, fall back" is not enough — cp936 「目录」 is `C4 BF C2 BC`, also valid UTF-8, and decodes to `Ŀ¼` without raising |
| command timeout | kills the **process tree**, not just the shell. `sleep 5 \| cat` with `timeout=1` was measured at 37s: killing the shell alone leaves `cat` holding stdout, so the read blocked until that child finished |
| redirected stdout | `errors="replace"` at startup, or the CLI's own `→`/`←` would raise `UnicodeEncodeError` under a pipe |
| globs | `src/**/*.ts` normalises `\` to `/`, since `ntpath.relpath` returns backslashes |
| workspace compare | `os.path.normcase`, so `C:\Proj` and `c:/proj` are the same scope |
| folder chooser | PowerShell `FolderBrowserDialog` on an invisible **TopMost owner form**, run with `-Sta -WindowStyle Hidden`; the path comes back **base64** so neither the console code page nor a byte-order mark can corrupt it |
| workspace path | a leading `\ufeff` is dropped before the `isdir` check — `strip()` does not remove it, and it turns a real directory into "Not a directory" |
| transcripts | written in text mode (`\r\n`) and read back as bytes — both sides tolerate it |
| file line endings | `read` folds CRLF and lone CR to `\n`; `edit` matches on that and restores the file's **own** EOL; `write` uses `newline=""` so content is written verbatim |

Round-tripping a CRLF file used to break in two places. `read` returned `"beta\r"`, and a model
copying that line back as `oldText` could not match — the file's side had been folded to `\n`
while its own `\r` survived, so `edit` said "could not find" about text it had just been shown.
Separately, `write` used the default `newline=None`, which on Windows turns every `\n` into
`\r\n`, so content that already carried `\r\n` landed as `\r\r\n`. Both tools now agree with
`edit`, which already wrote with `newline=""`.

Terminating a command is not one call. POSIX gets `start_new_session=True` and `os.killpg`, so the
whole group dies at once. Windows has no process groups and `TerminateProcess` ends only that one
handle, so it shells out to `taskkill /F /T /PID`. Both are followed by a bounded
`communicate(timeout=5)`, because a child that escaped the kill can still pin the pipe open.

`[Text.Encoding]::UTF8` writes a BOM. If the chooser passed the path through a UTF-8 file, the
three bytes landed inside the path, and because U+FEFF is not whitespace `strip()` kept them —
the folder was picked correctly and still came back as **Not a directory**. Base64 removes both
that and the code page from the picture, since it is pure ASCII.

The dialog gets a `TopMost` owner because it has to. `ShowDialog()` with no owner is placed
wherever Windows puts a window belonging to a process with no visible foreground window — and a
background HTTP server cannot claim the foreground, so the dialog sometimes opened **behind the
browser**. `TopMost` only carries through `ShowDialog($owner)`; setting it on the
`FolderBrowserDialog` itself does nothing.

`base64.b64decode(validate=True)` raises plain `ValueError` on a non-ASCII character (its
`.encode("ascii")` fails), not `binascii.Error`, so that is caught too — uncaught, it escaped
`/api/workspace/pick` as a 500 with no JSON body and the page showed nothing.

Not verified on a Windows machine: the PowerShell branch and `cmd.exe` are covered by tests that
feed the values Windows would produce, not by running there — in particular the z-order fix is a
claim about Win32 behaviour that no test here can observe. Mode bits (`0600`) are a no-op on
Windows, so the tests skip that assertion there and the file is only as private as the user's ACLs.

Custom tools are plain dicts (`name` / `description` / `parameters` / `execute(args, ctx)`);
unlike pi's `Agent`, `Agent.run` yields events instead of calling a callback, and
`approve(name, args) -> bool` gates `bash`.
