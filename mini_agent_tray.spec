# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: single-file Windows tray build (mini_agent_tray.exe).

Windowed (no console), custom tray icon, UPX disabled (fewer AV false positives).
The console build (mini_agent.spec -> mini_agent.exe) stays for debugging.
"""
import os

web_dir = os.path.join(SPECPATH, "mini_agent", "web")

a = Analysis(
    ["run_tray.py"],
    pathex=[SPECPATH],
    binaries=[],
    datas=[(web_dir, "web")],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="mini_agent_tray",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=os.path.join(web_dir, "tray.ico"),
)
