@echo off
setlocal
rem Build the Windows tray single-file exe (mini_agent_tray.exe).
rem PyInstaller is a BUILD-time tool only: the output .exe is self-contained and
rem has zero runtime dependencies. It lives in a throwaway venv (.build-venv).
cd /d "%~dp0"

set "VENV=.build-venv"
set "PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/"

if not exist "%VENV%\Scripts\python.exe" (
    py -3 -m venv "%VENV%"
)
call "%VENV%\Scripts\activate.bat"

python -m pip install --upgrade pip -i "%PIP_INDEX%"
python -m pip install "pyinstaller>=6.0" -i "%PIP_INDEX%"

rem Tray build (windowed, icon, no UPX). The console build stays separate:
rem   build_exe.bat  ->  dist\mini_agent.exe
pyinstaller --clean --noconfirm mini_agent_tray.spec

echo.
echo Done. Output: %CD%\dist\mini_agent_tray.exe
echo Run it: dist\mini_agent_tray.exe   (or double-click)
endlocal
