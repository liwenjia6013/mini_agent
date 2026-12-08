# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: single-file build of the mini_agent web UI.

Entry: run_web.py (launcher). Data: the whole mini_agent/web/ static directory is
bundled, so a frozen single-file build never hits "missing asset index.html" —
the assets travel inside the executable.
"""
import os

web_dir = os.path.join(SPECPATH, "mini_agent", "web")

a = Analysis(
    ["run_web.py"],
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
    name="mini_agent",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
