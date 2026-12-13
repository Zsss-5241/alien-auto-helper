# -*- coding: utf-8 -*-
"""Windows 右下角系统托盘支持（开机静默全自动运行，不抢占前台焦点）。"""

import os
import threading
from typing import Callable, Optional

from PIL import Image, ImageDraw
import pystray

from . import APP_NAME
from .constants import resource_root


def _load_tray_image() -> Image.Image:
    for rel in ("assets/tray.png", "assets/app.ico"):
        path = os.path.join(resource_root(), rel)
        if os.path.isfile(path):
            try:
                return Image.open(path).convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
            except Exception:
                pass
    # 兜底生成 64x64 图标
    img = Image.new("RGBA", (64, 64), (30, 41, 78, 255))
    d = ImageDraw.Draw(img)
    d.polygon([(35, 14), (21, 34), (31, 34), (27, 50), (43, 28), (33, 28)], fill=(250, 204, 21, 255))
    return img


class TrayController:
    """管理常驻托盘图标与右键菜单。所有 GUI 回调均由外层调度回 Tk 主线程。"""

    def __init__(
        self,
        on_show: Callable[[], None],
        on_stop: Callable[[], None],
        on_exit: Callable[[], None],
    ):
        self.on_show = on_show
        self.on_stop = on_stop
        self.on_exit = on_exit
        self._icon: Optional[pystray.Icon] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._icon is not None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("打开控制面板", lambda _i, _m: self.on_show(), default=True),
            pystray.MenuItem("立即停止任务", lambda _i, _m: self.on_stop()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出程序", lambda _i, _m: self.on_exit()),
        )
        self._icon = pystray.Icon("AlienAutoHelper", _load_tray_image(), APP_NAME, menu)
        self._thread = threading.Thread(target=self._icon.run, daemon=True)
        self._thread.start()

    def set_tooltip(self, text: str) -> None:
        if self._icon is not None:
            try:
                self._icon.title = f"{APP_NAME} - {text}"[:120]
            except Exception:
                pass

    def notify(self, title: str, message: str) -> None:
        if self._icon is not None:
            try:
                self._icon.notify(message, title=title)
            except Exception:
                pass

    def stop(self) -> None:
        icon = self._icon
        self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
