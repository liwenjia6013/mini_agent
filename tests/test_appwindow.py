"""Edge/Chrome --app 窗口 helper 用例（mock，不真起浏览器）。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_appwindow.py
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)

from mini_agent import appwindow  # noqa: E402

TRAY_PY = os.path.join(ROOT, "mini_agent", "tray.py")
RUN_TRAY_PY = os.path.join(ROOT, "run_tray.py")
RUN_WEB_PY = os.path.join(ROOT, "run_web.py")


class CandidatePathsTest(unittest.TestCase):
    def test_windows_edge_before_chrome(self):
        local = r"C:\Users\x\AppData\Local"
        pf86 = r"C:\Program Files (x86)"
        pf = r"C:\Program Files"
        with mock.patch.object(appwindow.os, "name", "nt"), \
             mock.patch.dict(os.environ, {
                 "LOCALAPPDATA": local, "ProgramFiles(x86)": pf86, "ProgramFiles": pf}):
            with mock.patch.object(appwindow.shutil, "which", return_value=None):
                paths = appwindow.candidate_paths()
        j = os.path.join
        self.assertEqual(paths[0], j(local, "Microsoft", "Edge", "Application", "msedge.exe"))
        self.assertIn(j(pf86, "Microsoft", "Edge", "Application", "msedge.exe"), paths)
        self.assertIn(j(pf, "Microsoft", "Edge", "Application", "msedge.exe"), paths)
        self.assertIn(j(pf, "Google", "Chrome", "Application", "chrome.exe"), paths)
        self.assertIn(j(pf86, "Google", "Chrome", "Application", "chrome.exe"), paths)
        self.assertIn(j(local, "Google", "Chrome", "Application", "chrome.exe"), paths)
        edge = paths.index(j(pf, "Microsoft", "Edge", "Application", "msedge.exe"))
        chrome = paths.index(j(pf, "Google", "Chrome", "Application", "chrome.exe"))
        self.assertLess(edge, chrome, "Edge 应在 Chrome 之前")

    def test_macos_candidates(self):
        with mock.patch.object(appwindow.os, "name", "posix"), \
             mock.patch.object(appwindow.sys, "platform", "darwin"):
            with mock.patch.object(appwindow.shutil, "which", return_value=None):
                paths = appwindow.candidate_paths()
        self.assertIn("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", paths)
        self.assertIn("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", paths)

    def test_linux_candidates(self):
        with mock.patch.object(appwindow.os, "name", "posix"), \
             mock.patch.object(appwindow.sys, "platform", "linux"):
            with mock.patch.object(appwindow.shutil, "which",
                                   side_effect=lambda n: f"/usr/bin/{n}" if n == "google-chrome" else None):
                paths = appwindow.candidate_paths()
        self.assertEqual(paths, ["/usr/bin/google-chrome"])


class FindAppBrowserTest(unittest.TestCase):
    def test_finds_existing(self):
        with mock.patch.object(appwindow, "candidate_paths", return_value=["/a", "/b"]), \
             mock.patch.object(appwindow.os.path, "exists", side_effect=lambda p: p == "/b"):
            self.assertEqual(appwindow.find_app_browser(), "/b")

    def test_none_when_all_missing(self):
        with mock.patch.object(appwindow, "candidate_paths", return_value=["/a"]), \
             mock.patch.object(appwindow.os.path, "exists", return_value=False):
            self.assertIsNone(appwindow.find_app_browser())


class OpenAppWindowTest(unittest.TestCase):
    def test_found_spawns_app(self):
        with mock.patch.object(appwindow, "find_app_browser", return_value="/edge"), \
             mock.patch.object(appwindow.subprocess, "Popen") as pk:
            self.assertEqual(appwindow.open_app_window("http://127.0.0.1:8765"), "app")
        pk.assert_called_once()
        args, kwargs = pk.call_args
        self.assertEqual(args[0], ["/edge", "--app=http://127.0.0.1:8765"])
        self.assertEqual(kwargs.get("stdin"), appwindow.subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stdout"), appwindow.subprocess.DEVNULL)
        self.assertEqual(kwargs.get("stderr"), appwindow.subprocess.DEVNULL)
        self.assertFalse(pk.return_value.wait.called, "不应 wait")

    def test_not_found_fallback_browser(self):
        with mock.patch.object(appwindow, "find_app_browser", return_value=None), \
             mock.patch.object(appwindow.webbrowser, "open") as wb:
            self.assertEqual(appwindow.open_app_window("http://x"), "browser")
        wb.assert_called_once_with("http://x")

    def test_popen_oserror_fallback(self):
        with mock.patch.object(appwindow, "find_app_browser", return_value="/edge"), \
             mock.patch.object(appwindow.subprocess, "Popen", side_effect=OSError("nope")), \
             mock.patch.object(appwindow.webbrowser, "open") as wb:
            self.assertEqual(appwindow.open_app_window("http://x"), "browser")
        wb.assert_called_once()

    def test_env_browser_mode_skips_popen(self):
        with mock.patch.dict(os.environ, {"MINI_AGENT_OPEN_MODE": "browser"}), \
             mock.patch.object(appwindow.webbrowser, "open") as wb, \
             mock.patch.object(appwindow.subprocess, "Popen") as pk:
            self.assertEqual(appwindow.open_app_window("http://x"), "browser")
        wb.assert_called_once()
        pk.assert_not_called()


class IntegrationStaticTest(unittest.TestCase):
    def test_tray_open_ui_uses_appwindow_in_thread(self):
        with open(TRAY_PY, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("appwindow.open_app_window", src)
        self.assertIn("threading.Thread", src)
        self.assertNotIn("import webbrowser", src, "tray.py 不应再有 webbrowser import")

    def test_run_tray_uses_appwindow(self):
        with open(RUN_TRAY_PY, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("appwindow.open_app_window", src)

    def test_run_web_uses_appwindow_no_webbrowser_import(self):
        with open(RUN_WEB_PY, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("open_app_window", src)
        self.assertNotIn("import webbrowser", src, "run_web.py 不应再有 webbrowser import")


if __name__ == "__main__":
    unittest.main(verbosity=2)
