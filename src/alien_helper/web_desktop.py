# -*- coding: utf-8 -*-
"""桌面外壳：本地 Web 服务 + Chromium（Chrome/Edge）的 --app 窗口 + 系统托盘。

为什么不用 pywebview：本机 pywebview 的 WinForms/WebView2 JS 注入通道会长时间阻塞
首帧（实测 28–84 秒，且 CoreWebView2 初始化回调不到达），与 Python 版本无关。
改用系统已装的 Chromium 以 ``--app`` 方式承载同一套 webui：渲染、动效、DPI 全部由
浏览器负责，启动 <1s；Python 侧只暴露一个本地 HTTP 接口（/api/state、/api/events、
/api/action），不依赖任何 JS 注入桥。

行为对齐原 Tk 版：
- 关掉窗口 = 缩到托盘继续跑，托盘「打开控制面板」重新拉起窗口；
- 托盘「立即停止任务」/「退出程序」与主界面按钮同一套动作；
- ``--autorun`` 时不弹窗，直接静默开跑。
"""

import ctypes
import ctypes.wintypes
import os
import subprocess
import sys
import threading
import time
import webbrowser
from typing import Any, List, Optional, Tuple

from . import APP_NAME, APP_VERSION
from .constants import resource_root
from .dpi import enable_dpi_awareness
from .engine import run_env_selftest
from .tray import TrayController
from .web_host import WebHost
from .webserve import DEFAULT_PORT, start_server

CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Google\Chrome\Application\chrome.exe"),
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

WINDOW_TITLE = "%s v%s" % (APP_NAME, APP_VERSION)
WINDOW_SEARCH = APP_NAME  # 页面 <title> 不带版本号，按前缀匹配才找得到
WM_CLOSE = 0x0010

GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
SW_MINIMIZE = 6

class _MARGINS(ctypes.Structure):
    _fields_ = [("left", ctypes.c_int), ("right", ctypes.c_int),
                ("top", ctypes.c_int), ("bottom", ctypes.c_int)]


def _make_frameless(hwnd: int) -> bool:
    """去掉 Chromium 自带标题栏（保留可缩放边框），由页面自绘标题栏接管。"""
    if not hwnd or sys.platform != "win32":
        return False
    try:
        u = ctypes.windll.user32
        u.GetWindowLongPtrW.restype = ctypes.c_void_p
        u.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.SetWindowLongPtrW.restype = ctypes.c_void_p
        u.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]

        style = int(u.GetWindowLongPtrW(hwnd, GWL_STYLE) or 0)
        new_style = (style & ~WS_CAPTION & ~WS_SYSMENU) | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX
        u.SetWindowLongPtrW(hwnd, GWL_STYLE, ctypes.c_void_p(new_style))
        # 客户区铺满整窗（含原标题栏高度）
        ctypes.windll.dwmapi.DwmExtendFrameIntoClientArea(
            hwnd, ctypes.byref(_MARGINS(-1, -1, -1, -1))
        )
        u.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0002 | 0x0001 | 0x0004 | 0x0020)  # NOMOVE|NOSIZE|NOZORDER|FRAMECHANGED
        return True
    except Exception as exc:
        _log("frameless failed: %s" % exc)
        return False
_MUTEX_NAME = "Global\\AlienAutoHelper.SingleInstance"
_MUTEX_HANDLE = None  # 进程内保持引用，进程退出才释放


def _single_instance_guard() -> bool:
    """命名互斥体保证全局只有一份实例（重复启动会叠加托盘图标）。

    返回 True = 本进程是唯一实例；False = 已有实例在跑。
    """
    global _MUTEX_HANDLE
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, _MUTEX_NAME)
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return False
        _MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def _activate_existing() -> bool:
    """第二实例启动时，尽量把已在运行的控制面板唤起。"""
    import json
    import urllib.request

    for port in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:%d/api/action" % port,
                data=json.dumps({"name": "show_window", "args": []}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=1.2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            continue
    return False


def _log(msg: str) -> None:
    """把外壳生命周期写进 %LOCALAPPDATA%\\AlienAutoHelper\\shell.log，便于回溯退出原因。"""
    try:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        path = os.path.join(base, "AlienAutoHelper", "shell.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def webui_dir() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "webui")


def find_browser() -> Optional[str]:
    for path in CHROME_CANDIDATES:
        if path and os.path.isfile(path):
            return path
    return None


def _profile_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "AlienAutoHelper", "webruntime")
    os.makedirs(path, exist_ok=True)
    return path


def _find_window(title: str, wait: float = 0.0) -> int:
    if sys.platform != "win32":
        return 0
    user32 = ctypes.windll.user32
    gw_owner = 4

    def scan() -> int:
        found: List[int] = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def cb(hwnd, _l):
            if not user32.IsWindow(hwnd):      # 只要窗口存在即可（隐藏状态也要能找回）
                return True
            if user32.GetWindow(hwnd, gw_owner):
                return True
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if not cls_buf.value.startswith("Chrome_WidgetWin_"):
                return True
            n = user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, buf, n + 1)
            text = buf.value
            if text != title and not text.startswith(title + " -"):
                return True
            rect = ctypes.wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if not user32.IsIconic(hwnd) and (w < 200 or h < 150):
                    return True
            found.append(hwnd)
            return False

        user32.EnumWindows(cb, 0)
        return found[0] if found else 0

    deadline = time.time() + max(0.0, wait)
    while True:
        hwnd = scan()
        if hwnd or time.time() >= deadline:
            return hwnd
        time.sleep(0.2)


_WINDOW_ICONS: Optional[Tuple[Any, Any]] = None


def _load_window_icons() -> Tuple[Any, Any]:
    """懒加载并缓存窗口大/小图标句柄，确保 Chromium 窗口启动首帧即显示应用图标。"""
    global _WINDOW_ICONS
    if _WINDOW_ICONS is not None:
        return _WINDOW_ICONS
    ico = os.path.join(resource_root(), "assets", "app.ico")
    if sys.platform != "win32" or not os.path.isfile(ico):
        _WINDOW_ICONS = (None, None)
        return _WINDOW_ICONS
    try:
        u = ctypes.WinDLL("user32")
        u.LoadImageW.restype = ctypes.c_void_p
        u.LoadImageW.argtypes = [
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint,
            ctypes.c_int, ctypes.c_int, ctypes.c_uint,
        ]
        big_w = max(48, int(u.GetSystemMetrics(11) or 48))
        big_h = max(48, int(u.GetSystemMetrics(12) or 48))
        sml_w = max(16, int(u.GetSystemMetrics(49) or 16))
        sml_h = max(16, int(u.GetSystemMetrics(50) or 16))
        h_big = u.LoadImageW(None, ico, 1, big_w, big_h, 0x0010)
        h_sml = u.LoadImageW(None, ico, 1, sml_w, sml_h, 0x0010)
        _WINDOW_ICONS = (h_big, h_sml)
    except Exception:
        _WINDOW_ICONS = (None, None)
    return _WINDOW_ICONS


def _apply_window_style(hwnd: int) -> None:
    """深色标题栏 + Win11 圆角 + 应用图标（首帧即用 app.ico，消除默认灰色地球图标）。"""
    if not hwnd or sys.platform != "win32":
        return
    try:
        dwm = ctypes.windll.dwmapi
        one = ctypes.c_int(1)
        rounded = ctypes.c_int(2)
        dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(one), ctypes.sizeof(one))
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(rounded), ctypes.sizeof(rounded))
    except Exception:
        pass
    try:
        h_big, h_sml = _load_window_icons()
        if h_big or h_sml:
            u = ctypes.WinDLL("user32")
            u.SendMessageW.restype = ctypes.c_ssize_t
            u.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_void_p]
            wm_seticon = 0x0080
            if h_big:
                u.SendMessageW(hwnd, wm_seticon, 1, h_big)
            if h_sml:
                u.SendMessageW(hwnd, wm_seticon, 0, h_sml)
    except Exception:
        pass


class ChromiumShell:
    """托管 --app 窗口：可反复关闭/拉起，关闭窗口不等于退出程序。"""

    def __init__(self, browser: str, url: str) -> None:
        self.browser = browser
        self.url = url
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()

    def _args(self) -> List[str]:
        return [
            self.browser,
            "--app=%s" % self.url,
            "--window-size=1248,738",
            "--window-position=140,48",
            "--user-data-dir=%s" % _profile_dir(),
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,MediaRouter",
            "--force-dark-mode",
        ]

    def launch(self, timeout: float = 6.0) -> None:
        with self._lock:
            self._proc = subprocess.Popen(self._args(), close_fds=True)
        hwnd = _find_window(WINDOW_SEARCH, wait=timeout)
        _apply_window_style(hwnd)
        if os.environ.get("ALIEN_FRAMELESS") == "1":
            ok = _make_frameless(hwnd)
            _log("frameless(experimental)=%s hwnd=%s" % (ok, hwnd))

    def alive(self) -> bool:
        """以窗口是否存在为准：Chrome 在已有实例时会把命令行 handoff 给旧进程并立即退出。"""
        return bool(_find_window(WINDOW_SEARCH, wait=0.0))

    @property
    def hwnd(self) -> int:
        return _find_window(WINDOW_SEARCH, wait=0.15)

    def show(self) -> None:
        hwnd = self.hwnd
        if hwnd:
            user32 = ctypes.windll.user32
            user32.ShowWindow(hwnd, 9)   # SW_RESTORE：缩托盘后从隐藏状态恢复
            user32.ShowWindow(hwnd, 5)   # SW_SHOW，双保险
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
            _log("show hwnd=%s" % hwnd)
            return
        _log("show -> relaunch (no window)")
        self.launch()

    def hide(self) -> None:
        hwnd = self.hwnd
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE

    def minimize(self) -> None:
        hwnd = self.hwnd
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, SW_MINIMIZE)

    def start_drag(self) -> None:
        """无边框窗口拖拽：按住期间按光标位移移动窗口（跨进程无法子类化 WndProc）。"""
        hwnd = self.hwnd
        if not hwnd:
            return

        def loop():
            u = ctypes.windll.user32

            class POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            p = POINT()
            u.GetCursorPos(ctypes.byref(p))
            cx0, cy0 = p.x, p.y
            r = ctypes.wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            w, h = r.right - r.left, r.bottom - r.top
            while u.GetAsyncKeyState(0x01) & 0x8000:  # 左键仍按下
                u.GetCursorPos(ctypes.byref(p))
                u.MoveWindow(hwnd, r.left + (p.x - cx0), r.top + (p.y - cy0), w, h, True)
                time.sleep(0.012)

        threading.Thread(target=loop, daemon=True).start()

    def close(self) -> None:
        """退出：先让窗口立刻消失，再关 Chromium，最多等 0.35s 后强杀。"""
        t0 = time.time()
        hwnd = self.hwnd
        user32 = ctypes.windll.user32
        if hwnd:
            user32.ShowWindow(hwnd, 0)          # SW_HIDE：视觉上瞬时消失
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        with self._lock:
            proc = self._proc
        if proc is not None:
            try:
                proc.wait(timeout=0.35)
            except Exception:
                try:
                    proc.kill()   # 专用 profile，无需优雅退出，直接结束进程树
                except Exception:
                    pass
            _log("chrome closed in %.0fms" % ((time.time() - t0) * 1000))


class _FallbackBrowserShell:
    """未找到 Chrome/Edge 时，以系统默认浏览器兜底承载控制面板。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self._opened = False

    def launch(self, timeout: float = 6.0) -> None:
        self.show()

    def alive(self) -> bool:
        return self._opened

    def show(self) -> None:
        self._opened = True
        try:
            webbrowser.open(self.url)
        except Exception as exc:
            _log("fallback webbrowser.open failed: %s" % exc)

    def hide(self) -> None:
        pass

    def minimize(self) -> None:
        pass

    def start_drag(self) -> None:
        pass

    def close(self) -> None:
        pass


def main(argv: Optional[List[str]] = None) -> int:
    dpi_mode = enable_dpi_awareness()
    args = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in args:
        print("DPI awareness: %s" % dpi_mode)
        return run_env_selftest()
    autorun = "--autorun" in args

    if "--check" not in args and not _single_instance_guard():
        woken = _activate_existing()
        print("已有实例在运行，%s（本进程退出，避免重复托盘图标）。"
              % ("已唤起原窗口" if woken else "请查看系统托盘"), flush=True)
        return 0

    host = WebHost()
    server, url = start_server(webui_dir(), host)

    if "--check" in args:
        # 打包校验：不开窗，只确认接口与静态资源可用
        snap = host.snapshot()
        print("webui: %s" % webui_dir(), flush=True)
        print("url: %s" % url, flush=True)
        print("state keys: %s" % ",".join(sorted(snap.keys())), flush=True)
        print("browser: %s" % (find_browser() or "FALLBACK_DEFAULT_BROWSER"), flush=True)
        server.shutdown()
        print("WEB_CHECK_OK", flush=True)
        return 0

    browser = find_browser()
    shell: Any = ChromiumShell(browser, url) if browser else _FallbackBrowserShell(url)
    host.on_hide_window = shell.hide
    host.on_show_window = shell.show
    host.on_minimize = shell.minimize
    host.on_drag = shell.start_drag

    state: dict = {"quit": False}

    def on_exit() -> None:
        state["quit"] = True
        _log("quit requested (tray/UI)")

    host.on_quit = on_exit

    tray = TrayController(
        on_show=lambda: host.show_window(from_tray=True),
        on_stop=host.stop,
        on_exit=on_exit,
    )
    host.on_tray_tooltip = tray.set_tooltip
    host.on_tray_notify = tray.notify
    tray.start()
    tray.set_tooltip("就绪")

    if not browser:
        _log("Chrome/Edge not found, falling back to system default browser")
        tray.notify(APP_NAME, "未检测到 Chrome/Edge，已用默认浏览器打开控制面板")

    if autorun:
        tray.set_tooltip("开机静默全自动运行中")
        host.start(autorun_flow=True)
    else:
        shell.launch()

    _log("start browser=%s url=%s autorun=%s" % (browser or "default-browser", url, autorun))
    print("[shell] %s -> %s" % (browser or "default-browser", url), flush=True)
    last_alive: Optional[bool] = None
    try:
        while not state["quit"]:
            now_alive = bool(shell.alive())
            if browser and last_alive is True and not now_alive:
                # 窗口刚被关掉：切为托盘提示并继续跑（不反复覆盖任务完成后状态）
                tray.set_tooltip("已缩到托盘，任务继续")
            last_alive = now_alive
            time.sleep(0.2)
    except KeyboardInterrupt:
        _log("interrupted (KeyboardInterrupt)")
    finally:
        t0 = time.time()
        _log("shutdown begin (quit=%s)" % state["quit"])
        host.cancel_auto_exit()
        # 1. 先撤托盘图标，桌面立刻干净
        tray.stop()
        # 2. 请求引擎安全停止（还原亮度/音量），最多等 1.2 秒
        host.stop_evt.set()
        if host.worker is not None and host.worker.is_alive():
            host.worker.join(0.8)
            _log("engine worker joined=%.0fms" % ((time.time() - t0) * 1000))
        # 3. 关窗（隐藏 + 关进程）
        shell.close()
        # 4. 停本地服务
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
        _log("shutdown done in %.0fms" % ((time.time() - t0) * 1000))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
