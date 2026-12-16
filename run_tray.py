"""Windows tray entry point for mini_agent. Also runs from source on Windows.

Windowed PyInstaller builds have `sys.stdout`/`sys.stderr` == None, so this first
redirects them to a log file. It then starts the web server (loopback only) on a
background thread and enters the tray message loop on the main thread.
"""
from __future__ import annotations

import os
import socket
import sys

# Running as a script (not a module) and not frozen: put the repo root on sys.path.
if __package__ in (None, "") and not getattr(sys, "frozen", False):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

MINI_AGENT_DIR = os.path.expanduser("~/.mini_agent")


# ------------------------------------------------------- pure helpers (testable)
def log_path() -> str:
    return os.path.join(MINI_AGENT_DIR, "tray.log")


def port_file_path() -> str:
    return os.path.join(MINI_AGENT_DIR, "tray-port")


def first_run_marker_path() -> str:
    return os.path.join(MINI_AGENT_DIR, "tray-first-run")


def icon_path() -> str:
    if getattr(sys, "frozen", False):
        return os.path.join(sys._MEIPASS, "web", "tray.ico")  # noqa: SLF001
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(here, "mini_agent", "web", "tray.ico")


def candidate_ports(start: int = 8765, count: int = 11) -> list[int]:
    """8765..8765+count-1, then 0 (let the OS pick a free port)."""
    return list(range(start, start + count)) + [0]


def first_available_port(start: int = 8765, count: int = 11) -> int:
    """Probe 8765..8765+count-1 for a free loopback port; fall back to 0 (OS picks)."""
    for p in range(start, start + count):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", p))
                return p
        except OSError:
            continue
    return 0


def write_port_file(port: int) -> None:
    os.makedirs(MINI_AGENT_DIR, exist_ok=True)
    with open(port_file_path(), "w", encoding="utf-8") as fh:
        fh.write(str(port))


def read_port_file() -> int | None:
    try:
        with open(port_file_path(), encoding="utf-8") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def first_run_pending() -> bool:
    return not os.path.exists(first_run_marker_path())


def mark_first_run_done() -> None:
    os.makedirs(MINI_AGENT_DIR, exist_ok=True)
    with open(first_run_marker_path(), "w", encoding="utf-8") as fh:
        fh.write("done")


# ------------------------------------------------------------------- main
def _redirect_io() -> None:
    """Windowed builds have None stdout/stderr; redirect them (and logging) to a file."""
    os.makedirs(MINI_AGENT_DIR, exist_ok=True)
    try:
        log = open(log_path(), "a", encoding="utf-8", buffering=1)
        sys.stdout = log
        sys.stderr = log
    except OSError:
        pass


def main() -> int:
    _redirect_io()
    import logging

    try:
        import errno
        import threading
        import webbrowser

        from mini_agent import tray, web_server

        if not tray.acquire_single_instance():
            # another instance is already running: open its UI and leave
            tray.signal_existing()
            return 0

        cwd = os.path.abspath(os.path.expanduser(os.environ.get("MINI_AGENT_CWD", "~")))
        env_port = os.environ.get("MINI_AGENT_PORT")
        try:
            start = int(env_port) if env_port else 8765
        except ValueError:
            start = 8765

        # Probe once, then serve once — calling serve() repeatedly would spawn a blank
        # Session per failed attempt and leak them into the sidebar.
        port = first_available_port(start)
        try:
            server = web_server.serve("127.0.0.1", port, cwd)
        except OSError as err:
            if err.errno in (errno.EADDRINUSE, errno.EACCES):
                server = web_server.serve("127.0.0.1", 0, cwd)  # probe→bind race; let the OS pick
            else:
                raise
        port = server.server_port

        write_port_file(port)
        url = f"http://127.0.0.1:{port}"

        if first_run_pending():
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001 - a missing browser must not kill the tray
                pass
            mark_first_run_done()

        def stop_server() -> None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:  # noqa: BLE001 - best effort on the way out
                pass

        threading.Thread(target=server.serve_forever, daemon=True).start()
        tray.run(url, icon_path=icon_path(), on_quit=stop_server)
        return 0
    except Exception:  # noqa: BLE001 - windowed build: log + message box, never a bare crash
        logging.exception("tray failed")
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                None, "mini_agent 托盘启动失败，详见 ~/.mini_agent/tray.log", "mini_agent", 0x10
            )
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
