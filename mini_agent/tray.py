"""Windows system-tray shell for mini_agent. Stdlib only; Win32 via ctypes.

Import-safe on every OS: all `ctypes.windll` / `winreg` access lives behind
`sys.platform == "win32"` guards, so `import mini_agent.tray` never raises on
macOS / Linux — it only raises when you actually call the Windows-only API there.
"""
from __future__ import annotations

import ctypes
import os
import sys
import threading

_WINDOWS = sys.platform == "win32"

_WINDOW_CLASS = "MiniAgentTrayWindow"
_WINDOW_TITLE = "mini_agent"
_MUTEX_NAME = r"Local\mini_agent_tray"
_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE = "mini_agent"

# menu command ids
ID_OPEN = 1
ID_COPY = 2
ID_AUTOSTART = 3
ID_QUIT = 4

# window messages
WM_APP = 0x8000
WM_TRAY = WM_APP + 1   # uCallbackMessage for Shell_NotifyIconW
WM_OPEN = WM_APP + 2   # posted by signal_existing() to open the UI
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_COMMAND = 0x0111
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_NULL = 0x0000

NIM_ADD = 0
NIM_DELETE = 2
NIF_MESSAGE = 0x1
NIF_ICON = 0x2
NIF_TIP = 0x4
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x10
IDI_APPLICATION = 32512
TPM_RETURNCMD = 0x100
TPM_RIGHTBUTTON = 0x2
TPM_NONOTIFY = 0x80
MF_STRING = 0x0
MF_SEPARATOR = 0x800
MF_CHECKED = 0x8
MF_UNCHECKED = 0x0
CF_UNICODETEXT = 13
GHND = 0x42
SW_HIDE = 0

_mutex_handle = None
_wndproc_holder = None  # keep the WNDPROC callback alive across the message loop


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint),
        ("hWnd", ctypes.c_void_p),
        ("uID", ctypes.c_uint),
        ("uFlags", ctypes.c_uint),
        ("uCallbackMessage", ctypes.c_uint),
        ("hIcon", ctypes.c_void_p),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", ctypes.c_uint),
        ("dwStateMask", ctypes.c_uint),
        ("szInfo", ctypes.c_wchar * 256),
        ("uVersion", ctypes.c_uint),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", ctypes.c_uint),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", ctypes.c_void_p),
    ]


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", ctypes.c_void_p),
        ("hIcon", ctypes.c_void_p),
        ("hCursor", ctypes.c_void_p),
        ("hbrBackground", ctypes.c_void_p),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


if _WINDOWS:
    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p)
else:
    # never actually invoked off Windows; CFUNCTYPE keeps the import side-effect-free
    WNDPROC = ctypes.CFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p)


def _require_windows() -> None:
    if not _WINDOWS:
        raise RuntimeError("mini_agent tray is Windows-only")


def _autostart_command() -> str:
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    run_tray = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "run_tray.py")
    return f'"{sys.executable}" "{run_tray}"'


# ------------------------------------------------------------- autostart
def is_autostart_enabled() -> bool:
    """Whether the HKCU Run entry for mini_agent exists. False on non-Windows."""
    if not _WINDOWS:
        return False
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.QueryValueEx(key, _RUN_VALUE)
            return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    """Write (or delete) the HKCU Run entry. No-op on non-Windows."""
    if not _WINDOWS:
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            winreg.SetValueEx(key, _RUN_VALUE, 0, winreg.REG_SZ, _autostart_command())
        else:
            try:
                winreg.DeleteValue(key, _RUN_VALUE)
            except FileNotFoundError:
                pass


# -------------------------------------------------------- single instance
def acquire_single_instance() -> bool:
    """True when this process should run: it owns the `Local\\mini_agent_tray` mutex."""
    if not _WINDOWS:
        return True
    global _mutex_handle
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    _mutex_handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    # ERROR_ALREADY_EXISTS == 183
    return ctypes.get_last_error() != 183


def signal_existing() -> bool:
    """Tell an already-running tray instance to open its UI. True if one was found."""
    if not _WINDOWS:
        return False
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = ctypes.c_void_p
    user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    hwnd = user32.FindWindowW(_WINDOW_CLASS, _WINDOW_TITLE)
    if not hwnd:
        return False
    user32.PostMessageW(hwnd, WM_OPEN, 0, 0)
    return True


# -------------------------------------------------------------- clipboard
def _copy_to_clipboard(text: str) -> bool:
    if not _WINDOWS:
        return False
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.argtypes = []
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.CloseClipboard.argtypes = []

    data = (text + "\x00").encode("utf-16-le")
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GHND, len(data))
        if not handle:
            return False
        dst = kernel32.GlobalLock(handle)
        ctypes.memmove(dst, data, len(data))
        kernel32.GlobalUnlock(handle)
        user32.SetClipboardData(CF_UNICODETEXT, handle)
        return True
    finally:
        user32.CloseClipboard()


# ------------------------------------------------------------------- tray
def run(url: str, icon_path: str | None = None, on_quit=None) -> None:
    """Enter the Windows tray message loop. Blocks until the user picks 退出.

    url: the Web UI URL to open. icon_path: optional .ico for the tray icon.
    on_quit: optional callable invoked after the loop exits (to shut the server down).
    """
    _require_windows()

    from ctypes import wintypes

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    kernel32.GetModuleHandleW.restype = ctypes.c_void_p
    kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.CreateWindowExW.restype = ctypes.c_void_p
    user32.CreateWindowExW.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.LoadIconW.restype = ctypes.c_void_p
    user32.LoadIconW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.CreatePopupMenu.restype = ctypes.c_void_p
    user32.AppendMenuW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_wchar_p]
    user32.TrackPopupMenu.restype = ctypes.c_int
    user32.TrackPopupMenu.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.DestroyMenu.argtypes = [ctypes.c_void_p]
    user32.DestroyWindow.argtypes = [ctypes.c_void_p]
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.RegisterWindowMessageW.restype = ctypes.c_uint
    user32.RegisterWindowMessageW.argtypes = [ctypes.c_wchar_p]
    shell32.Shell_NotifyIconW.argtypes = [ctypes.c_uint, ctypes.POINTER(NOTIFYICONDATAW)]

    hinst = kernel32.GetModuleHandleW(None)

    state = {"url": url, "on_quit": on_quit, "hwnd": None, "icon": icon_path,
             "taskbar_restart": user32.RegisterWindowMessageW("TaskbarCreated")}

    # -- icon --
    hicon = None
    if icon_path and os.path.exists(icon_path):
        hicon = user32.LoadImageW(None, icon_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE)
    if not hicon:
        hicon = user32.LoadIconW(None, IDI_APPLICATION)

    def open_ui() -> None:
        from . import appwindow

        threading.Thread(target=lambda: appwindow.open_app_window(state["url"]), daemon=True).start()

    def add_icon(hwnd) -> None:
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = hicon
        nid.szTip = "mini_agent"
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def show_menu(hwnd) -> None:
        menu = user32.CreatePopupMenu()
        user32.AppendMenuW(menu, MF_STRING, ID_OPEN, "打开界面")
        user32.AppendMenuW(menu, MF_STRING, ID_COPY, "复制地址")
        user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if is_autostart_enabled() else MF_UNCHECKED),
                           ID_AUTOSTART, "开机自启")
        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
        user32.AppendMenuW(menu, MF_STRING, ID_QUIT, "退出")

        pt = POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        # classic trick so the menu closes on a click outside it
        user32.SetForegroundWindow(hwnd)
        cmd = user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_RIGHTBUTTON | TPM_NONOTIFY,
                                    pt.x, pt.y, 0, hwnd, None)
        user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        user32.DestroyMenu(menu)
        if cmd == ID_OPEN:
            open_ui()
        elif cmd == ID_COPY:
            _copy_to_clipboard(state["url"])
        elif cmd == ID_AUTOSTART:
            set_autostart(not is_autostart_enabled())
        elif cmd == ID_QUIT:
            user32.DestroyWindow(hwnd)

    def wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_TRAY:
            if lparam == WM_LBUTTONUP or lparam == WM_LBUTTONDBLCLK:
                open_ui()
            elif lparam == WM_RBUTTONUP:
                show_menu(hwnd)
        elif msg == WM_OPEN:
            open_ui()
        elif msg == WM_COMMAND:
            pass  # handled inside TrackPopupMenu's return value
        elif msg == state["taskbar_restart"]:
            add_icon(hwnd)  # Explorer restarted; re-add the icon
        elif msg == WM_DESTROY:
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    global _wndproc_holder
    callback = WNDPROC(wndproc)
    _wndproc_holder = callback  # keep alive

    wc = WNDCLASSW()
    wc.lpfnWndProc = ctypes.cast(callback, ctypes.c_void_p)
    wc.hInstance = hinst
    wc.lpszClassName = _WINDOW_CLASS
    if not user32.RegisterClassW(ctypes.byref(wc)):
        raise RuntimeError("RegisterClassW failed")

    hwnd = user32.CreateWindowExW(0, _WINDOW_CLASS, _WINDOW_TITLE, 0, 0, 0, 0, 0, None, None, hinst, None)
    if not hwnd:
        raise RuntimeError("CreateWindowExW failed")
    state["hwnd"] = hwnd
    user32.ShowWindow(hwnd, SW_HIDE)
    add_icon(hwnd)

    msg = wintypes.MSG()
    # GetMessageW returns -1 on error, 0 on WM_QUIT
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))

    # remove icon, then hand control back
    nid = NOTIFYICONDATAW()
    nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    nid.hWnd = hwnd
    nid.uID = 1
    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
    user32.DestroyWindow(hwnd)
    if on_quit is not None:
        on_quit()
