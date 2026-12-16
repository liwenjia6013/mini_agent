"""Windows 托盘版（tray.py / run_tray.py / spec / ico / BUILD.md）的非 Windows 可测逻辑 + 静态检查。

macOS 上跑：只测导入安全、纯函数、静态结构；Win32 行为留待 Windows 真机冒烟（BUILD.md 清单）。

    /Users/liaobuqi/DS Bot/.venv/bin/python tests/test_tray.py
"""
from __future__ import annotations

import ast
import os
import shutil
import socket
import struct
import sys
import tempfile
import unittest
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, ROOT)

from mini_agent import tray  # noqa: E402
import run_tray  # noqa: E402

TRAY_PY = os.path.join(ROOT, "mini_agent", "tray.py")
SPEC = os.path.join(ROOT, "mini_agent_tray.spec")
ICO = os.path.join(ROOT, "mini_agent", "web", "tray.ico")
BUILD_MD = os.path.join(ROOT, "BUILD.md")


# ---------------------------------------------------------------- 导入安全 / 非 Windows 行为
class TrayImportSafeTest(unittest.TestCase):
    def test_import_is_safe_and_flag_false(self):
        # import 已在模块顶部完成；这里断言 _WINDOWS 与平台一致
        self.assertEqual(tray._WINDOWS, sys.platform == "win32")

    def test_run_raises_on_non_windows(self):
        if tray._WINDOWS:
            self.skipTest("Windows 上无法测这个分支")
        with self.assertRaises(RuntimeError):
            tray.run("http://127.0.0.1:8765")

    def test_is_autostart_enabled_false_on_non_windows(self):
        if tray._WINDOWS:
            self.skipTest("Windows-only")
        self.assertIs(tray.is_autostart_enabled(), False)

    def test_set_autostart_noop_on_non_windows(self):
        if tray._WINDOWS:
            self.skipTest("Windows-only")
        tray.set_autostart(True)  # 不炸即可
        tray.set_autostart(False)

    def test_acquire_single_instance_true_on_non_windows(self):
        if tray._WINDOWS:
            self.skipTest("Windows-only")
        self.assertIs(tray.acquire_single_instance(), True)

    def test_signal_existing_false_on_non_windows(self):
        if tray._WINDOWS:
            self.skipTest("Windows-only")
        self.assertIs(tray.signal_existing(), False)

    def test_copy_to_clipboard_false_on_non_windows(self):
        if tray._WINDOWS:
            self.skipTest("Windows-only")
        self.assertIs(tray._copy_to_clipboard("x"), False)

    def test_autostart_command_source_vs_frozen(self):
        # 非 frozen：含 run_tray.py
        cmd = tray._autostart_command()
        self.assertIn("run_tray.py", cmd)
        self.assertIn(sys.executable, cmd)
        # frozen：只有 exe 路径
        with mock.patch.object(sys, "frozen", True, create=True):
            frozen_cmd = tray._autostart_command()
        self.assertEqual(frozen_cmd, f'"{sys.executable}"')


# ---------------------------------------------------------------- run_tray 纯函数
class RunTrayPureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._orig = run_tray.MINI_AGENT_DIR
        run_tray.MINI_AGENT_DIR = self.tmp

    def tearDown(self):
        run_tray.MINI_AGENT_DIR = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_candidate_ports(self):
        self.assertEqual(run_tray.candidate_ports(8765), list(range(8765, 8776)) + [0])
        self.assertEqual(run_tray.candidate_ports(9000, 3), [9000, 9001, 9002, 0])

    def test_first_available_port_skips_occupied_and_returns_free(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        # 占着 P：probe(P, count=1) 只探 P → 全忙回退 0
        self.assertEqual(run_tray.first_available_port(p, 1), 0)
        # 释放后：返回 P
        s.close()
        self.assertEqual(run_tray.first_available_port(p, 1), p)

    def test_port_file_roundtrip(self):
        run_tray.write_port_file(9999)
        self.assertEqual(run_tray.read_port_file(), 9999)
        run_tray.write_port_file(10001)
        self.assertEqual(run_tray.read_port_file(), 10001)

    def test_read_port_file_missing_is_none(self):
        self.assertIsNone(run_tray.read_port_file())

    def test_first_run_pending_then_marked(self):
        self.assertTrue(run_tray.first_run_pending())
        run_tray.mark_first_run_done()
        self.assertFalse(run_tray.first_run_pending())

    def test_paths_under_mini_agent_dir(self):
        for p in (run_tray.log_path(), run_tray.port_file_path(), run_tray.first_run_marker_path()):
            self.assertTrue(p.startswith(self.tmp), p)


# ---------------------------------------------------------------- 静态检查（spec / ico / 符号 / ast / BUILD.md）
class TrayStaticTest(unittest.TestCase):
    def test_spec_flags(self):
        with open(SPEC, encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("console=False", src)
        self.assertIn('name="mini_agent_tray"', src)
        self.assertIn("tray.ico", src)
        self.assertIn("upx=False", src)
        self.assertIn("run_tray.py", src)

    def test_ico_valid_png_entries(self):
        with open(ICO, "rb") as fh:
            data = fh.read()
        self.assertEqual(struct.unpack("<H", data[0:2])[0], 0)   # reserved
        self.assertEqual(struct.unpack("<H", data[2:4])[0], 1)   # type = icon
        count = struct.unpack("<H", data[4:6])[0]
        self.assertEqual(count, 4)
        sizes = []
        for i in range(count):
            base = 6 + i * 16
            w = data[base] or 256
            h = data[base + 1] or 256
            off = struct.unpack("<I", data[base + 12:base + 16])[0]
            png = data[off:off + 8] == b"\x89PNG\r\n\x1a\n"
            self.assertTrue(png, f"第 {i} 个图应是 PNG")
            sizes.append((w, h))
        self.assertEqual(set(sizes), {(16, 16), (32, 32), (48, 48), (256, 256)})

    def test_tray_uses_expected_win32_symbols(self):
        with open(TRAY_PY, encoding="utf-8") as fh:
            src = fh.read()
        for sym in ("Shell_NotifyIconW", "TrackPopupMenu", "TaskbarCreated", "CreateMutexW",
                    "winreg", "NIM_DELETE", "打开界面", "复制地址", "开机自启", "退出"):
            self.assertIn(sym, src, sym)

    def test_tray_top_level_imports_stdlib_only(self):
        with open(TRAY_PY, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        top_modules = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                top_modules += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
                top_modules.append(node.module)
        stdlib = {"ctypes", "os", "sys", "threading", "webbrowser"}
        self.assertTrue(set(top_modules) <= stdlib, top_modules)
        # winreg 只能在函数内 import（顶层不得有 windll/winreg 副作用）
        self.assertNotIn("winreg", top_modules)

    def test_build_md_smoke_checklist_covers_tray(self):
        with open(BUILD_MD, encoding="utf-8") as fh:
            src = fh.read()
        for kw in ("无黑框", "单实例", "开机自启", "Explorer", "端口", "退出", "复制地址",
                   "通知区", "无异常 traceback", "tray.log", "首次启动"):
            self.assertIn(kw, src, kw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
