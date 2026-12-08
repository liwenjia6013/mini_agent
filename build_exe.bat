@echo off
setlocal
rem Build a single-file mini_agent.exe with PyInstaller (Windows).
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

pyinstaller --clean --noconfirm mini_agent.spec

echo.
echo Done. Output: %CD%\dist\mini_agent.exe
echo Run it: dist\mini_agent.exe   (or double-click)
endlocal
