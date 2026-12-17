"""Open the UI in a borderless "app" window via Edge/Chrome --app, else the default browser.

Stdlib only. `open_app_window(url)` returns "app" when it spawned a browser with `--app=`
and "browser" when it fell back to `webbrowser.open`.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser

__all__ = ["find_app_browser", "open_app_window", "candidate_paths"]


def candidate_paths() -> list[str]:
    """Executable candidates, in preference order (Edge first on Windows, then Chrome)."""
    paths: list[str] = []
    if os.name == "nt":
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            paths.append(os.path.join(local, "Microsoft", "Edge", "Application", "msedge.exe"))
        paths += [
            os.path.join(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
            os.path.join(pf, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(pf86, "Google", "Chrome", "Application", "chrome.exe"),
        ]
        if local:
            paths.append(os.path.join(local, "Google", "Chrome", "Application", "chrome.exe"))
    elif sys.platform == "darwin":
        paths += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            os.path.expanduser("~/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            os.path.expanduser("~/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        ]
    which_names = ("msedge", "chrome") if os.name == "nt" else \
        ("google-chrome", "chromium", "chromium-browser", "microsoft-edge")
    for name in which_names:
        w = shutil.which(name)
        if w:
            paths.append(w)
    return paths


def find_app_browser() -> str | None:
    for p in candidate_paths():
        if p and os.path.exists(p):
            return p
    return None


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001 - opening the default browser is best-effort
        pass


def open_app_window(url: str) -> str:
    """Open `url` in an app window, falling back to the default browser. Returns the mode."""
    if os.environ.get("MINI_AGENT_OPEN_MODE") == "browser":
        _open_browser(url)
        return "browser"
    exe = find_app_browser()
    if exe:
        try:
            subprocess.Popen(
                [exe, f"--app={url}"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return "app"
        except OSError:
            pass
    _open_browser(url)
    return "browser"
