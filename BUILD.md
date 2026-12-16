# 打包成单文件可执行程序

把 mini_agent 的 Web UI 打成一个**单文件、可直接双击运行**的可执行文件，根治
「missing asset index.html」——静态资源（`web/` 目录）会被打进二进制，运行时不再依赖
磁盘上的源码目录。

## 产物与行为

- 产物在 `dist/`：
  - Windows：`dist/mini_agent.exe`
  - macOS / Linux：`dist/mini_agent`
- 双击（或命令行运行）后：
  1. 在 `127.0.0.1:8765` 起服务，工作目录默认 `~`（用户主目录）；
  2. 自动用默认浏览器打开 `http://127.0.0.1:8765`；
  3. 控制台窗口保留，按 `Ctrl+C` 退出。
- 端口被占用时给出可读提示，不抛裸 traceback。换端口：
  - `MINI_AGENT_PORT=8766 ./dist/mini_agent`（macOS/Linux）
  - `set MINI_AGENT_PORT=8766 && dist\mini_agent.exe`（Windows cmd）

## 关于依赖（重要）

- mini_agent 业务代码**只用标准库**——这条红线不变。
- **PyInstaller 只是构建工具**，装在独立的构建 venv（`.build-venv`）里，不进项目
  运行时依赖。
- 最终可执行文件**自包含、零运行时依赖**：目标机器不需要装 Python 或任何 pip 包。

## Windows 上出 exe（一条命令）

在仓库根目录（Windows PowerShell / cmd）：

```bat
build_exe.bat
```

或手工等价步骤：

```bat
py -3 -m venv .build-venv
call .build-venv\Scripts\activate.bat
python -m pip install "pyinstaller>=6.0" -i https://mirrors.aliyun.com/pypi/simple/
pyinstaller --clean --noconfirm mini_agent.spec
```

产物：`dist\mini_agent.exe`。

> PyInstaller **不能跨平台编译**：Windows 的 `.exe` 必须在 Windows 上出；macOS 产物在
> macOS 上出、Linux 产物在 Linux 上出。三平台共用同一份 `mini_agent.spec`。

## macOS / Linux 上出单文件

```bash
./build_exe.sh            # 默认用 python3；可用 PYTHON=/path/to/python 指定
```

产物：`dist/mini_agent`。

## 打包细节

- **入口**：`run_web.py`（仓库根），起服务 + 打开浏览器 + `serve_forever()`（内部走
  `mini_agent.web_server.serve`）。
- **frozen 路径**：`mini_agent/web.py` 的 `WEB_DIR` 在 `sys.frozen` 时改用
  `sys._MEIPASS/web`（PyInstaller 把 `web/` 目录解压到那里），源码运行时维持原状。
- **资源打入**：`mini_agent.spec` 的 `datas=[(web_dir, "web")]` 把整个
  `mini_agent/web/` 目录（index.html / app.css / app.js）打进二进制。
- **模块收集**：`mini_agent` 包（web_server / web / config / core / llm / tools /
  skills / groups）全由 `run_web.py` 的 `from mini_agent import web_server` 静态引入链
  自动收集，无需 hiddenimports。
