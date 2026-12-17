"""Default tool surface: read / write / edit / bash."""
from __future__ import annotations

import fnmatch
import locale
import os
import re
import signal
import subprocess
import time

from . import jobs as jobs_mod
from . import secrets as secrets_mod

__all__ = [
    "TOOL_NAMES",
    "build_tools",
    "create_bash_tool",
    "create_edit_tool",
    "create_find_tool",
    "create_grep_tool",
    "create_ls_tool",
    "create_read_tool",
    "create_write_tool",
    "default_tools",
]

MAX_LINES = 2000
MAX_BYTES = 128 * 1024
MAX_OUTPUT = 64 * 1024


def _resolve(cwd: str, target: str) -> str:
    return os.path.abspath(target if os.path.isabs(target) else os.path.join(cwd, target))


def _err(content: str) -> dict:
    return {"content": content, "isError": True}


# ---------------------------------------------------------------- read
def _read(args: dict, ctx) -> dict:
    path = _resolve(ctx.cwd, str(args.get("path", "")))
    if not os.path.exists(path):
        return _err(f"File not found: {path}")
    if os.path.isdir(path):
        return _err(f"{path} is a directory, not a file.")
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        # Normalise CRLF before splitting, so a line read here never carries a trailing \r.
        # Leaving it in meant the model saw "beta\r" in the output and, copying it back as
        # oldText, could not match the file — edit reported "could not find" for text it had
        # just been shown. A lone \r (old Mac line endings) is treated as a break too.
        lines = fh.read().replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # trailing newline is not an extra line

    start = max(1, int(args.get("offset") or 1))
    count = max(1, min(int(args.get("limit") or MAX_LINES), MAX_LINES))
    chunk = lines[start - 1 : start - 1 + count]
    text = "\n".join(f"{start + i}\t{line}" for i, line in enumerate(chunk))
    truncated = start - 1 + len(chunk) < len(lines)
    if len(text.encode("utf-8")) > MAX_BYTES:
        text = text.encode("utf-8")[:MAX_BYTES].decode("utf-8", "replace")
        truncated = True
    if truncated:
        text += f"\n[output truncated — continue with offset={start + len(chunk)}]"
    return {"content": text, "details": {"path": path, "totalLines": len(lines)}}


def create_read_tool() -> dict:
    return {
        "name": "read",
        "description": (
            f"Read a file's contents. Supports offset (1-based start line) and limit. Output is truncated at "
            f"{MAX_LINES} lines or {MAX_BYTES // 1024}KB; keep reading with a larger offset when you need the rest."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or workspace-relative file path"},
                "offset": {"type": "number", "description": "1-based line to start from"},
                "limit": {"type": "number", "description": "Maximum number of lines to return"},
            },
            "required": ["path"],
        },
        "execute": _read,
    }


# --------------------------------------------------------------- write
def _write(args: dict, ctx) -> dict:
    if not isinstance(args.get("content"), str):
        return _err("write requires a string `content`.")
    if ctx.abort.is_set():
        return _err("Aborted.")
    path = _resolve(ctx.cwd, str(args.get("path", "")))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    existed = os.path.exists(path)
    # newline="" — write the content byte-for-byte as given.
    # With the default newline=None, Windows translates every "\n" to "\r\n", so content that
    # already carried "\r\n" (what `read` used to hand the model for a CRLF file) landed on disk
    # as "\r\r\n". Edit already wrote with newline=""; this makes both tools agree, and it stops
    # a line ending from being rewritten just because the file was saved on another platform.
    content = args["content"].replace("\r\n", "\n")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(content)
    return {"content": f"{'Overwrote' if existed else 'Created'} {path}", "details": {"path": path}}


def create_write_tool() -> dict:
    return {
        "name": "write",
        "description": "Create or overwrite a file with the given content. Parent directories are created automatically.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or workspace-relative file path"},
                "content": {"type": "string", "description": "Full file contents to write"},
            },
            "required": ["path", "content"],
        },
        "execute": _write,
    }


# ---------------------------------------------------------------- edit
def _normalize(text: str) -> tuple[str, str]:
    """Split a file into "\n"-joined text plus the EOL to restore on write.

    CRLF is the common case; a lone "\r" is old-Mac and also a line break. Both are folded to
    "\n" for matching, so an oldText copied out of `read` matches whatever the file really uses —
    and when the two disagree in favour of the file, its own EOL wins, so an edit never silently
    converts a whole file's line endings.
    """
    eol = "\r\n" if "\r\n" in text else ("\r" if "\r" in text else "\n")
    return text.replace("\r\n", "\n").replace("\r", "\n"), eol


def _parse_edits(args: dict) -> list[dict] | str:
    if isinstance(args.get("edits"), list):
        edits = []
        for item in args["edits"]:
            if not isinstance(item, dict) or not isinstance(item.get("oldText"), str) or not isinstance(item.get("newText"), str):
                return "each edits[] item needs string oldText and newText"
            edits.append({"oldText": item["oldText"], "newText": item["newText"]})
        return edits
    if isinstance(args.get("oldText"), str) and isinstance(args.get("newText"), str):
        return [{"oldText": args["oldText"], "newText": args["newText"]}]
    return "edit needs either { oldText, newText } or { edits: [{ oldText, newText }] }"


def _edit(args: dict, ctx) -> dict:
    edits = _parse_edits(args)
    if isinstance(edits, str):
        return _err(edits)
    path = _resolve(ctx.cwd, str(args.get("path", "")))
    if not os.path.exists(path):
        return _err(f"File not found: {path}. Use write to create it.")

    with open(path, "r", encoding="utf-8", newline="") as fh:
        current, eol = _normalize(fh.read())

    for edit in edits:
        old = _normalize(edit["oldText"])[0]
        new = _normalize(edit["newText"])[0]
        if not old:
            return _err("edit.oldText must not be empty.")
        first = current.find(old)
        if first < 0:
            return _err(f"Could not find oldText in {path}. Re-read the file and match the exact text.")
        if current.find(old, first + 1) >= 0:
            return _err(f"oldText is not unique in {path}. Include more surrounding context.")
        current = current[:first] + new + current[first + len(old) :]

    if ctx.abort.is_set():
        return _err("Aborted.")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(current.replace("\n", eol))
    plural = "" if len(edits) == 1 else "s"
    return {"content": f"Edited {path} ({len(edits)} replacement{plural}).", "details": {"path": path}}


def create_edit_tool() -> dict:
    return {
        "name": "edit",
        "description": (
            "Targeted in-place replacement inside an existing file. Each oldText must match the original file "
            "exactly and uniquely; all edits in one call are applied in order, each against the result of the "
            "previous one, so they must not overlap."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or workspace-relative file path"},
                "edits": {
                    "type": "array",
                    "description": "One or more exact replacements",
                    "items": {
                        "type": "object",
                        "properties": {"oldText": {"type": "string"}, "newText": {"type": "string"}},
                        "required": ["oldText", "newText"],
                    },
                },
                "oldText": {"type": "string", "description": "Shorthand: single exact snippet to replace"},
                "newText": {"type": "string", "description": "Shorthand: its replacement"},
            },
            "required": ["path"],
        },
        "execute": _edit,
    }


# ---------------------------------------------------------------- bash
def _git_bash() -> str:
    """A bash on Windows that is actually a Windows program.

    `SHELL` is not a Windows variable — only a Git Bash session sets it, so a server started
    from cmd or PowerShell saw an empty value and used cmd.exe even on a machine with bash
    installed. Look where Git puts it, and only accept a path that exists.

    WSL's bash is deliberately not found here: `System32\\bash.exe` is the WSL launcher, and it
    rewrites `C:\\...` into `/mnt/c/...`, so every workspace path the tools hand it would miss.
    """
    shell = os.environ.get("SHELL") or ""
    if shell and "bash" in os.path.basename(shell).lower().split(".")[0]:
        return shell  # the user was explicit; honour it even if it is a bare name on PATH
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles(x86)")):
        if not base:
            continue
        candidate = os.path.join(base, "Git", "bin", "bash.exe")
        if os.path.isfile(candidate):
            return candidate
    return ""


def _shell_command(command: str) -> list[str]:
    """argv that runs `command` through a shell. Windows has no $SHELL and no /bin/sh.

    `-c`, not `-lc`: a login shell sources /etc/profile and ~/.bash_profile, which prints banners
    and can reorder PATH. That output would land in the model's tool result, and a PATH change
    would make a command behave differently here than in the user's own terminal.
    """
    if os.name == "nt":
        shell = _git_bash()
        if shell:
            return [shell, "-c", command]
        # /d skips AutoRun registry scripts — without it a machine can inject commands into every call
        return [os.environ.get("COMSPEC") or "cmd.exe", "/d", "/c", command]
    return [os.environ.get("SHELL") or "/bin/sh", "-c", command]


def _oem_codepage() -> str | None:
    """The console (OEM) code page, which is not what locale.getpreferredencoding returns.

    Those are two different numbers on Windows: ANSI 1252 / OEM 437 in English, and both 936 on
    Chinese — which is why this broke silently for some users and not others. Under Python's
    UTF-8 mode getpreferredencoding reports utf-8 regardless, so the OEM page has to be asked for.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes

        return f"cp{ctypes.windll.kernel32.GetOEMCP()}"
    except (ImportError, AttributeError, OSError):
        return None


def _decode_output(raw: bytes, prefer_oem: bool = False) -> str:
    """Decode a command's merged output, trying the likely encoding first.

    The ordering is not cosmetic. GBK is *not* distinguishable from UTF-8 by validity alone:
    「目录」 in cp936 is `C4 BF C2 BC`, which is also a perfectly legal UTF-8 sequence and
    decodes to `Ŀ¼` without any error. So "try UTF-8, fall back on failure" silently produces
    mojibake for exactly the case this is meant to fix — a Chinese Windows `dir`.

    Which one to trust first therefore depends on who wrote the bytes:
      * cmd.exe builtins (`dir`, `ver`, its error messages) speak the OEM page;
      * bash, git, python, node and ripgrep all write UTF-8.
    The shell we picked decides, so callers pass `prefer_oem` for cmd.exe.
    """
    if not raw:
        return ""
    if raw.isascii():
        return raw.decode("ascii")  # identical under every candidate; skip the guessing
    oem = _oem_codepage()
    preferred = [oem, "utf-8"] if prefer_oem else ["utf-8", oem]
    fallbacks = [locale.getpreferredencoding(False), "cp437", "latin-1"]
    for encoding in [*preferred, *fallbacks]:
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    # latin-1 decodes any byte, so this is unreachable in practice — but never raise from a tool
    return raw.decode("utf-8", "replace")


def _is_cmd(argv: list[str]) -> bool:
    """True when the command ran through cmd.exe, whose builtins write the OEM code page.

    Split on both separators rather than using os.path.basename: on a Windows argv seen from a
    POSIX test host, a backslash is not a separator and the whole path would come back.
    """
    if not argv:
        return False
    name = re.split(r"[\\/]", str(argv[0]))[-1].lower()
    return name in ("cmd.exe", "cmd")


def _kill_tree(proc: "subprocess.Popen") -> None:
    """Kill the shell *and* everything it started.

    `proc.kill()` alone was not enough, and the symptom was worse than a leaked process: a shell
    killed mid-pipeline leaves the far end of the pipe (`sleep 5 | cat` — the `cat`) holding
    stdout, so the `communicate()` that followed blocked until that child finished on its own. A
    command with `timeout=1` was measured taking 37s, and the agent was stuck for all of it.

    POSIX: the child was started in its own session, so the whole group goes at once.
    Windows: TerminateProcess only ends that one handle and there are no process groups, so
    `taskkill /T` walks the parent-child chain instead.
    """
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=10)
            return
        except (OSError, subprocess.SubprocessError):
            pass  # fall through to the direct kill; a partial kill beats none
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _bash(args: dict, ctx) -> dict:
    command = str(args.get("command", "")).strip()
    if not command:
        return _err("bash needs a non-empty command.")
    if ctx.approve and not ctx.approve("bash", {"command": command, "cwd": args.get("cwd")}):
        return _err(f"User declined to run: {command}")

    cwd = args.get("cwd")
    cwd = _resolve(ctx.cwd, str(cwd)) if cwd else ctx.cwd
    argv = _shell_command(command)
    secret_env = secrets_mod.current_store().get_env()

    if args.get("background"):
        job = jobs_mod.start(command, cwd, argv, _kill_tree, extra_env=secret_env)
        return {
            "content": f"started background job {job['id']}: {command}",
            "details": {"jobId": job["id"], "background": True},
        }

    timeout = max(1, int(args.get("timeout") or 120))

    # start_new_session puts the child in its own process group, which is what makes a
    # group-wide kill possible below. On Windows it is a no-op; taskkill handles that side.
    extra = {} if os.name == "nt" else {"start_new_session": True}
    env = os.environ.copy()
    env.update(secret_env)
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            **extra,
        )
    except OSError as err:
        return _err(f"Failed to start command: {err}")

    note = ""
    deadline = time.monotonic() + timeout
    killed = False
    while proc.poll() is None:
        if ctx.abort.is_set():
            _kill_tree(proc)
            note = "\n[killed: aborted by user]"
            killed = True
            break
        if time.monotonic() > deadline:
            _kill_tree(proc)
            note = f"\n[killed after {timeout}s timeout]"
            killed = True
            break
        time.sleep(0.05)

    # Backstop, not the main path: after a kill the pipe should close at once, but if a
    # grandchild escaped the kill (a detached service, say) it can still hold stdout open, and
    # without a bound here that turns into the same hang this function exists to prevent.
    try:
        out, _ = proc.communicate(timeout=5 if killed else None)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, _ = proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            out = b""
            note += "\n[output pipe stayed open after the kill — it may belong to a detached child]"

    text = _decode_output(out, prefer_oem=_is_cmd(argv))
    if len(text.encode("utf-8")) > MAX_OUTPUT:
        text = text.encode("utf-8")[:MAX_OUTPUT].decode("utf-8", "replace")
        note += f"\n[output truncated at {MAX_OUTPUT // 1024}KB]"
    code = proc.returncode
    return {
        "content": f"{text.rstrip()}{note}\n\nexit code: {'killed' if code is None else code}",
        "isError": code != 0,
        "details": {"exitCode": code, "cwd": cwd},
    }


def create_bash_tool() -> dict:
    return {
        "name": "bash",
        "description": (
            f"Execute a shell command and return combined stdout/stderr plus the exit code. "
            f"On POSIX it runs through $SHELL (or /bin/sh); on Windows through Git Bash if one is "
            f"installed, otherwise cmd.exe. Keep commands portable: pipes, &&, > and cd work "
            f"everywhere, but under cmd.exe there is no ls/grep/rm and no $VAR (use %VAR%). "
            f"cd applies to this call only — each command starts in the workspace root. "
            f"Output is truncated at {MAX_OUTPUT // 1024}KB. Not interactive — prefer non-interactive flags."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run"},
                "cwd": {"type": "string", "description": "Working directory, defaults to the workspace root"},
                "timeout": {"type": "number", "description": "Seconds before the command is killed"},
                "background": {"type": "boolean", "description": "Run in the background and return a job id immediately; inspect with job_list / job_output / job_kill"},
            },
            "required": ["command"],
        },
        "execute": _bash,
    }


# ---------------------------------------------------------------- search
# ponytail: a fixed ignore list, not real .gitignore parsing — swap in
# `git ls-files -co --exclude-standard` if fidelity ever matters here.
IGNORED_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env",
    "dist", "build", "target", ".next", ".nuxt", ".cache", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".idea", ".gradle", "Pods", "DerivedData",
}
MAX_SEARCH_BYTES = 2 * 1024 * 1024
MAX_GREP_HITS = 100
MAX_FIND_HITS = 1000
MAX_LS_ENTRIES = 500
MAX_HIT_CHARS = 500


def _walk_files(root: str, limit: int = 50000):
    """Every regular file under root, minus the usual noise directories."""
    if os.path.isfile(root):
        yield root
        return
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_DIRS)
        for name in sorted(filenames):
            yield os.path.join(dirpath, name)
            seen += 1
            if seen >= limit:
                return


def _matches_glob(rel: str, name: str, pattern: str) -> bool:
    """`*.py` matches basenames; anything with a slash matches the whole relative path."""
    # ntpath.relpath returns `src\deep\c.ts`, so a pattern with `/` in it could never match a
    # path on Windows — every `find`/`grep` with a path in its glob silently returned nothing.
    rel = rel.replace("\\", "/")
    if "/" not in pattern:
        return fnmatch.fnmatch(name, pattern)
    # fnmatch's `*` already crosses `/`, so `src/**/*.ts` and `src/*/*.ts` behave alike;
    # also try the pattern without `**/` so one level of nesting is not required.
    return fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(rel, pattern.replace("**/", ""))


def _read_text(path: str) -> str | None:
    """File contents, or None for binaries and oversized files."""
    try:
        if os.path.getsize(path) > MAX_SEARCH_BYTES:
            return None
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    return None if "\x00" in text else text


def _grep(args: dict, ctx) -> dict:
    pattern = str(args.get("pattern") or "")
    if not pattern:
        return _err("grep needs a non-empty `pattern`.")
    flags = re.IGNORECASE if args.get("ignoreCase") else 0
    try:
        rx = re.compile(re.escape(pattern) if args.get("literal") else pattern, flags)
    except re.error as err:
        return _err(f"Invalid regex {pattern!r}: {err}. Set literal=true to search it as text.")

    root = _resolve(ctx.cwd, str(args.get("path") or "."))
    if not os.path.exists(root):
        return _err(f"No such path: {root}")
    include = str(args.get("glob") or "").strip()
    context = max(0, int(args.get("context") or 0))
    limit = max(1, min(int(args.get("limit") or MAX_GREP_HITS), MAX_GREP_HITS))

    base = root if os.path.isdir(root) else os.path.dirname(root)
    blocks: list[str] = []
    files_hit = 0
    truncated = False
    for path in _walk_files(root):
        if len(blocks) >= limit:
            truncated = True
            break
        if ctx.abort.is_set():
            return _err("Aborted.")
        rel = os.path.relpath(path, base)
        if include and not _matches_glob(rel, os.path.basename(path), include):
            continue
        text = _read_text(path)
        if text is None:
            continue
        lines = text.split("\n")
        shown: list[str] = []
        for no, line in enumerate(lines, 1):
            if not rx.search(line):
                continue
            if len(blocks) + len(shown) >= limit:  # one match too many: say so, do not hide it
                truncated = True
                break
            if context:
                lo, hi = max(1, no - context), min(len(lines), no + context)
                shown.append("\n".join(
                    f"{rel}:{i}:{'|' if i != no else ':'} {lines[i - 1][:MAX_HIT_CHARS]}" for i in range(lo, hi + 1)
                ))
            else:
                shown.append(f"{rel}:{no}: {line[:MAX_HIT_CHARS]}")
        if shown:
            files_hit += 1
            blocks.extend(shown)

    if not blocks:
        return {"content": f"No matches for {pattern!r} under {root}.", "details": {"matches": 0, "files": 0}}
    header = f"{len(blocks)} match{'es' if len(blocks) != 1 else ''} in {files_hit} file{'s' if files_hit != 1 else ''}"
    if truncated:
        header += f" (capped at {limit} — narrow the pattern, path or glob)"
    return {"content": header + "\n\n" + "\n".join(blocks), "details": {"matches": len(blocks), "files": files_hit}}


def create_grep_tool() -> dict:
    return {
        "name": "grep",
        "description": (
            f"Search file contents for a pattern and return matching lines as path:line: text. Searches recursively, "
            f"skips .git / node_modules / build output, binaries and files over {MAX_SEARCH_BYTES // (1024 * 1024)}MB. "
            f"Capped at {MAX_GREP_HITS} matches. Prefer this over reading files one by one when you are hunting for a symbol."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Search pattern (regex or literal string)"},
                "path": {"type": "string", "description": "Directory or file to search (default: current directory)"},
                "glob": {"type": "string", "description": "Filter files by glob pattern, e.g. '*.py' or 'src/**/*.ts'"},
                "ignoreCase": {"type": "boolean", "description": "Case-insensitive search (default: false)"},
                "literal": {"type": "boolean", "description": "Treat pattern as literal string instead of regex (default: false)"},
                "context": {"type": "number", "description": "Number of lines to show before and after each match (default: 0)"},
                "limit": {"type": "number", "description": f"Maximum number of matches to return (default: {MAX_GREP_HITS})"},
            },
            "required": ["pattern"],
        },
        "execute": _grep,
    }


def _find(args: dict, ctx) -> dict:
    pattern = str(args.get("pattern") or "").strip()
    if not pattern:
        return _err("find needs a non-empty `pattern`, e.g. '*.py'.")
    root = _resolve(ctx.cwd, str(args.get("path") or "."))
    if not os.path.isdir(root):
        return _err(f"Not a directory: {root}")
    limit = max(1, min(int(args.get("limit") or MAX_FIND_HITS), MAX_FIND_HITS))

    hits: list[str] = []
    for path in _walk_files(root):
        if ctx.abort.is_set():
            return _err("Aborted.")
        rel = os.path.relpath(path, root)
        if _matches_glob(rel, os.path.basename(path), pattern):
            hits.append(rel)
            if len(hits) >= limit:
                break

    if not hits:
        return {"content": f"No files matching {pattern!r} under {root}.", "details": {"files": 0}}
    header = f"{len(hits)} file{'s' if len(hits) != 1 else ''}"
    if len(hits) >= limit:
        header += f" (capped at {limit})"
    return {"content": header + "\n" + "\n".join(hits), "details": {"files": len(hits)}}


def create_find_tool() -> dict:
    return {
        "name": "find",
        "description": (
            f"Find files by glob pattern and return paths relative to the search directory. Skips .git, node_modules "
            f"and build output. Capped at {MAX_FIND_HITS} results."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern, e.g. '*.py', '**/*.json' or 'src/**/*.spec.ts'"},
                "path": {"type": "string", "description": "Directory to search in (default: current directory)"},
                "limit": {"type": "number", "description": f"Maximum number of results (default: {MAX_FIND_HITS})"},
            },
            "required": ["pattern"],
        },
        "execute": _find,
    }


def _ls(args: dict, ctx) -> dict:
    path = _resolve(ctx.cwd, str(args.get("path") or "."))
    if not os.path.exists(path):
        return _err(f"No such path: {path}")
    if not os.path.isdir(path):
        return _err(f"{path} is a file, not a directory. Use read.")
    limit = max(1, min(int(args.get("limit") or MAX_LS_ENTRIES), MAX_LS_ENTRIES))
    try:
        with os.scandir(path) as scan:
            entries = sorted(scan, key=lambda e: (not e.is_dir(), e.name.lower()))
    except OSError as err:
        return _err(f"Cannot list {path}: {err}")

    lines: list[str] = []
    for entry in entries[:limit]:
        if entry.is_dir():
            lines.append(f"{entry.name}/")
            continue
        try:
            lines.append(f"{entry.name}  {entry.stat().st_size}")
        except OSError:
            lines.append(entry.name)

    if not lines:
        return {"content": f"{path} is empty.", "details": {"entries": 0}}
    header = f"{path}: {len(entries)} entr{'y' if len(entries) == 1 else 'ies'}"
    if len(entries) > limit:
        header += f" (showing {limit})"
    return {"content": header + "\n" + "\n".join(lines), "details": {"entries": len(entries)}}


def create_ls_tool() -> dict:
    return {
        "name": "ls",
        "description": (
            f"List a directory: entries sorted alphabetically, directories with a trailing '/', files with a size in "
            f"bytes. Includes dotfiles. Capped at {MAX_LS_ENTRIES} entries."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory to list (default: current directory)"},
                "limit": {"type": "number", "description": f"Maximum number of entries to return (default: {MAX_LS_ENTRIES})"},
            },
        },
        "execute": _ls,
    }


TOOL_NAMES = ("read", "write", "edit", "bash", "grep", "find", "ls")

_FACTORIES = {
    "read": create_read_tool,
    "write": create_write_tool,
    "edit": create_edit_tool,
    "bash": create_bash_tool,
    "grep": create_grep_tool,
    "find": create_find_tool,
    "ls": create_ls_tool,
}


def default_tools() -> list[dict]:
    """All four, in the order they are offered to the model."""
    return [factory() for factory in _FACTORIES.values()]


def build_tools(names) -> list[dict]:
    """Only the named tools, in `TOOL_NAMES` order; unknown names are ignored."""
    enabled = set(names or ())
    return [factory() for name, factory in _FACTORIES.items() if name in enabled]
