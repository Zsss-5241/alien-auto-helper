# -*- coding: utf-8 -*-
"""Windows 开机自启快捷方式管理（指向 --autorun 静默托盘模式）。"""

import os
import shutil
import subprocess
import sys
from typing import Tuple

from .constants import NO_WINDOW_FLAG, resource_root

SHORTCUT_NAME = "外星仔全自动助手.lnk"


def startup_shortcut_path() -> str:
    appdata = os.environ.get("APPDATA", "")
    return os.path.join(
        appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup",
        SHORTCUT_NAME,
    )


def is_startup_enabled() -> bool:
    return os.path.isfile(startup_shortcut_path())


def _find_pythonw() -> str:
    exe = sys.executable
    py_dir = os.path.dirname(exe)
    pyw = os.path.join(py_dir, "pythonw.exe")
    if os.path.isfile(pyw) and "windowsapps" not in pyw.lower():
        return pyw
    if "python" in os.path.basename(exe).lower() and "windowsapps" not in exe.lower():
        return exe
    for name in ("pythonw", "python"):
        cand = shutil.which(name)
        if cand and "windowsapps" not in cand.lower():
            return cand
    return exe


def resolve_launch_spec() -> Tuple[str, str, str, str]:
    """返回 (target_exe, arguments, work_dir, icon_path)。"""
    icon = os.path.join(resource_root(), "assets", "app.ico")
    if getattr(sys, "frozen", False):
        exe = os.path.abspath(sys.executable)
        return exe, "--autorun", os.path.dirname(exe), exe

    root = resource_root()
    pyw = _find_pythonw()
    web_entry = os.path.join(root, "src", "run_web.py")
    tk_entry = os.path.join(root, "src", "run_app.py")
    if "alien_helper.app" in sys.modules and "alien_helper.web_desktop" not in sys.modules:
        entry = tk_entry
    else:
        entry = web_entry if os.path.isfile(web_entry) else tk_entry
    if not os.path.isfile(icon):
        icon = pyw
    return pyw, f'"{entry}" --autorun', root, icon


def set_startup_enabled(enable: bool) -> None:
    lnk = startup_shortcut_path()
    if not enable:
        if os.path.exists(lnk):
            os.remove(lnk)
        return

    os.makedirs(os.path.dirname(lnk), exist_ok=True)
    target, args, work_dir, icon = resolve_launch_spec()

    def ps_q(s: str) -> str:
        return s.replace("'", "''")

    script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$sc = $ws.CreateShortcut('{ps_q(lnk)}'); "
        f"$sc.TargetPath = '{ps_q(target)}'; "
        f"$sc.Arguments = '{ps_q(args)}'; "
        f"$sc.WorkingDirectory = '{ps_q(work_dir)}'; "
        f"$sc.IconLocation = '{ps_q(icon)},0'; "
        "$sc.WindowStyle = 7; "
        "$sc.Save()"
    )
    p = subprocess.run(
        ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
        capture_output=True,
        text=True,
        timeout=15,
        creationflags=NO_WINDOW_FLAG,
    )
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout or "创建启动项失败").strip())
