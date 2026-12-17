"""Web server launcher: `serve()` + `main()`. Feature code lives in mini_agent/web.py.

    python -m mini_agent.web_server --port 8765 --cwd ~/Projects/some-repo
    # open http://127.0.0.1:8765
"""
from __future__ import annotations

import errno
import os
import sys
from http.server import ThreadingHTTPServer

if __package__ in (None, ""):  # ran as a file (`python3 mini_agent/web_server.py`), not as a module
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "mini_agent"

from .config import model_config
from .core import tolerate_console_encoding
from . import web as _web

__all__ = ["serve", "main"]

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _is_loopback(host: str) -> bool:
    return (host or "").strip().lower() in _LOOPBACK_HOSTS


def serve(host: str = "127.0.0.1", port: int = 8765, cwd: str | None = None) -> ThreadingHTTPServer:
    """Start the UI server; returns it so callers (and tests) can shut it down."""
    if not _is_loopback(host):
        raise SystemExit(
            f"refusing to bind to non-loopback host {host!r}: the web UI has no authentication, "
            f"so exposing it beyond this machine would let anyone on the network run commands. "
            f"Use 127.0.0.1 or localhost."
        )
    _web._load_workspace(cwd or _web._workspace)
    _web.secrets_mod.set_base_dir(_web._groups_base())
    _web._scan_sessions()
    _web._scan_groups()
    _web.skills_mod.list_skills(_web._skills_dir(), _web._skills_state_path())  # log invalid skills at boot
    _web._open_initial_session()
    _web._start_scheduler()  # idempotent: one daemon thread, no matter how often serve() is called
    server = ThreadingHTTPServer((host, port), _web.Handler)
    server.daemon_threads = True
    return server


def main(argv: list[str] | None = None) -> int:
    tolerate_console_encoding()

    args = list(sys.argv[1:] if argv is None else argv)

    def take(flag: str, default: str) -> str:
        if flag in args:
            i = args.index(flag)
            if i + 1 >= len(args):
                raise SystemExit(f"missing value for {flag}")
            value = args[i + 1]
            del args[i : i + 2]
            return value
        return default

    port = int(take("--port", "8765"))
    host = take("--host", "127.0.0.1")
    cwd = os.path.abspath(take("--cwd", os.getcwd()))

    try:
        server = serve(host, port, cwd)
    except OSError as err:
        if err.errno not in (errno.EADDRINUSE, errno.EACCES):
            raise
        # a traceback here reads like a bug in the app; it is just a taken port
        raise SystemExit(f"cannot listen on {host}:{port} — {err.strerror}. "
                         f"Another copy is probably running; try --port {port + 1}") from None
    print(f"mini_agent web · {model_config()['model']} · {cwd}\nhttp://{host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
