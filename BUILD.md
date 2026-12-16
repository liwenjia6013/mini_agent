# 打包成单文件可执行程序

把 mini_agent 的 Web UI 打成一个**单文件、可直接双击运行**的可执行文件，根治
「missing asset index.html」——静态资源（`web/` 目录）会被打进二进制，运行时不再依赖
磁盘上的源码目录。

## 产物与行为

- 产物在 `dist/`：
  - Windows：`dist/mini_agent.exe`（控制台版，调试用）、`dist/mini_agent_tray.exe`（托盘版，主用）
  - macOS / Linux：`dist/mini_agent`
- 双击（或命令行运行）后：
  1. 在 `127.0.0.1:8765` 起服务，工作目录默认 `~`（用户主目录）；
  2. 自动用默认浏览器打开 `http://127.0.0.1:8765`；
  3. 控制台窗口保留，按 `Ctrl+C` 退出。
- 端口被占用时给出可读提示，不抛裸 traceback。换端口：
  - `MINI_AGENT_PORT=8766 ./dist/mini_agent`（macOS/Linux）
  - `set MINI_AGENT_PORT=8766 && dist\mini_agent.exe`（Windows cmd）

## 关于依赖（重要）

- mini_agent 业务代码**只用标准库**——这条红线不变（托盘版 Win32 全走 `ctypes`）。
- **PyInstaller 只是构建工具**，装在独立的构建 venv（`.build-venv`）里，不进项目
  运行时依赖。
- 最终可执行文件**自包含、零运行时依赖**：目标机器不需要装 Python 或任何 pip 包。

## Windows 上出 exe（一条命令）

在仓库根目录（Windows PowerShell / cmd）：

```bat
build_exe.bat      rem 控制台版 -> dist\mini_agent.exe
build_tray.bat     rem 托盘版   -> dist\mini_agent_tray.exe
```

或手工等价步骤：

```bat
py -3 -m venv .build-venv
call .build-venv\Scripts\activate.bat
python -m pip install "pyinstaller>=6.0" -i https://mirrors.aliyun.com/pypi/simple/
pyinstaller --clean --noconfirm mini_agent.spec
pyinstaller --clean --noconfirm mini_agent_tray.spec
```

产物：`dist\mini_agent.exe`（控制台）、`dist\mini_agent_tray.exe`（托盘）。

> PyInstaller **不能跨平台编译**：Windows 的 `.exe` 必须在 Windows 上出；macOS 产物在
> macOS 上出、Linux 产物在 Linux 上出。三平台共用同一份 `mini_agent.spec`。

## macOS / Linux 上出单文件

```bash
./build_exe.sh            # 默认用 python3；可用 PYTHON=/path/to/python 指定
```

产物：`dist/mini_agent`。

## Windows 托盘版（mini_agent_tray.exe）

- **入口**：`run_tray.py`（仓库根），`tray` 逻辑在 `mini_agent/tray.py`（Win32 全走 `ctypes`）。
- **行为**：无黑框控制台；通知区图标；左键单击/双击 → 默认浏览器打开界面；右键菜单
  **打开界面 / 复制地址 / 开机自启（默认关）/ 退出**。
- **只绑 127.0.0.1**（`web_server.serve` 会拒绝非 loopback）。
- **单实例**：`Local\mini_agent_tray` mutex；再次双击 → 打开已有实例界面后退出。
- **端口回退**：8765 → 8766 … 8775 → 0（系统分配）；实际端口写 `~/.mini_agent/tray-port`。
- **首次启动**：自动开一次浏览器（`~/.mini_agent/tray-first-run` marker），之后只常驻托盘。
- **退出**：`NIM_DELETE` 删图标 → `server.shutdown()+close()` 释放端口 → 退出。关浏览器 tab 不影响服务。
- **Explorer 重启**：注册 `TaskbarCreated`，收到后重新 `NIM_ADD`。
- **开机自启**：写/删 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`（值名 `mini_agent`），无需管理员。
- **日志**：windowed 模式下 stdout/stderr 为 None，统一重定向到 `~/.mini_agent/tray.log`；致命错误 `MessageBoxW` 提示。
- **限制**：未签名 exe 会被 SmartScreen 拦一下（「仍要运行」）；托盘版 `upx=False` 以减少误报。

### Windows 真机冒烟清单（未在 macOS 上验证，需在 Windows 上确认）

1. 双击 `mini_agent_tray.exe`：**无黑框**、通知区出现图标。
2. 首次启动自动开浏览器 → 指向 `http://127.0.0.1:<实际端口>`。
3. 左键单击 / 双击图标 → 打开界面。
4. 右键菜单四项都在；「复制地址」后粘贴得到正确 URL。
5. 「开机自启」勾选 → 注册表出现 HKCU Run 的 `mini_agent`；再点一次取消 → 删除。
6. 再次双击 exe：不重复起服务，而是打开已有界面（单实例）。
7. 8765 被别的程序占：自动落到 8766 等，`tray.log`/`tray-port` 记录实际端口。
8. 「退出」后端口释放、图标消失、进程退出。
9. `taskkill /f explorer.exe` 再重启 explorer：托盘图标回来。
10. 退出后 `~/.mini_agent/tray.log` 无异常 traceback。

## 打包细节

- **入口**：`run_web.py`（仓库根），起服务 + 打开浏览器 + `serve_forever()`（内部走
  `mini_agent.web_server.serve`）。
- **frozen 路径**：`mini_agent/web.py` 的 `WEB_DIR` 在 `sys.frozen` 时改用
  `sys._MEIPASS/web`（PyInstaller 把 `web/` 目录解压到那里），源码运行时维持原状。
- **资源打入**：`mini_agent.spec` / `mini_agent_tray.spec` 的 `datas=[(web_dir, "web")]` 把
  整个 `mini_agent/web/` 目录（index.html / app.css / app.js / tray.ico）打进二进制。
- **模块收集**：`mini_agent` 包（web_server / web / config / core / llm / tools /
  skills / groups / tray）全由 `run_web.py` / `run_tray.py` 的静态引入链自动收集，
  无需 hiddenimports。
