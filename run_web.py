"""Double-click launcher for the mini_agent web UI.

Runs the server on 127.0.0.1:8765, opens the browser, and serves until stopped.
This is the PyInstaller entry point for the frozen single-file build, and also
runs directly from a source checkout (`python3 run_web.py`).

Overrides via env vars:
    MINI_AGENT_HOST   (default 127.0.0.1)
    MINI_AGENT_PORT   (default 8765)
    MINI_AGENT_CWD    (default ~)
"""
from __future__ import annotations

import errno
import os
import sys

# Running as a script (not a module) and not frozen: put the repo root on sys.path
# so `mini_agent` resolves. Frozen builds have the package bundled already.
if __package__ in (None, "") and not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mini_agent import web_server  # noqa: E402
from mini_agent.appwindow import open_app_window  # noqa: E402
from mini_agent.config import model_config  # noqa: E402


def _env_port() -> int:
    try:
        return int(os.environ.get("MINI_AGENT_PORT", "8765"))
    except ValueError:
        return 8765


def main() -> int:
    host = os.environ.get("MINI_AGENT_HOST", "127.0.0.1")
    port = _env_port()
    cwd = os.path.abspath(os.path.expanduser(os.environ.get("MINI_AGENT_CWD", "~")))

    try:
        server = web_server.serve(host, port, cwd)
    except OSError as err:
        if err.errno in (errno.EADDRINUSE, errno.EACCES):
            print(f"端口 {port} 已被占用，mini_agent 无法启动。", file=sys.stderr)
            print(f"  换一个端口重试：MINI_AGENT_PORT=8766 再运行，或先关闭占用 {port} 的程序。", file=sys.stderr)
            return 1
        raise

    url = f"http://{host}:{server.server_port}"
    print(f"mini_agent web · {model_config()['model']} · {cwd}", flush=True)
    print(f"浏览器已打开：{url}", flush=True)
    print("按 Ctrl+C 退出。", flush=True)
    try:
        open_app_window(url)
    except Exception:  # noqa: BLE001 - the server must not die if the browser cannot open
        pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
