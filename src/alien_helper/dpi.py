# -*- coding: utf-8 -*-
"""高 DPI 适配层：进程级 DPI 感知 + 与缩放比例一致的像素度量换算。

字体发糊的根因
--------------
Windows 对「DPI 不感知」进程会把整窗（含标题栏、字形）按缩放比例（125% / 150%）
做一次位图拉伸，字形边缘因此被灰度插值成毛边。Tk 只按逻辑像素排版，无法自愈。

修复路线
--------
1. enable_dpi_awareness() 必须在 Tk() 之前调用：向系统声明 PER_MONITOR_AWARE_V2，
   由 Windows 直接按物理像素绘制，字形回到 ClearType 原生锐度（不再整窗拉伸）。
2. Tk 的 point 字号随 ``tk scaling`` 自动放大（120 DPI 下 8pt -> 13px），
   但代码里写死的像素内边距 / 位图尺寸不会跟着变，所以用 px() / scale_layout_metrics()
   把这些度量统一换算到设备像素，版面比例与 100% 缩放时 1:1 一致。
"""

from __future__ import annotations

import ctypes
import sys
from typing import Any, Optional, Tuple, Union

try:  # Web 版打包会排除 tkinter；此处只做类型/可选依赖，缺失时降级为 1:1 换算
    import tkinter as tk
except Exception:  # pragma: no cover
    tk = None  # type: ignore[assignment]

BASE_DPI = 96.0

# Windows 10 1703+ 的 DPI_AWARENESS_CONTEXT 常量
_DPI_CONTEXT_PER_MONITOR_V2 = -4
_DPI_CONTEXT_PER_MONITOR = -3
_PROCESS_PER_MONITOR_DPI_AWARE = 2


def enable_dpi_awareness() -> str:
    """在创建任何窗口之前声明进程 DPI 感知，返回实际生效的模式名。"""
    if sys.platform != "win32":
        return "non-windows"

    user32 = ctypes.windll.user32

    # 1) Per-Monitor V2（Win10 1703+，缩放最锐利、支持跨屏缩放）
    try:
        set_ctx = user32.SetProcessDpiAwarenessContext
        set_ctx.argtypes = [ctypes.c_void_p]
        set_ctx.restype = ctypes.c_bool
        if set_ctx(ctypes.c_void_p(_DPI_CONTEXT_PER_MONITOR_V2)):
            return "per-monitor-v2"
    except Exception:
        pass

    # 2) Per-Monitor（Win8.1+）
    try:
        shcore = ctypes.windll.shcore
        if shcore.SetProcessDpiAwareness(_PROCESS_PER_MONITOR_DPI_AWARE) == 0:
            return "per-monitor"
    except Exception:
        pass

    # 3) System DPI aware（Vista+，兜底；至少不再整窗位图拉伸）
    try:
        if user32.SetProcessDPIAware():
            return "system"
    except Exception:
        pass

    return "unaware"


class UiScale:
    """把设计稿里的逻辑像素换算成当前 DPI 下的设备像素。"""

    def __init__(self, root: tk.Misc):
        self.root = root
        try:
            dpi = float(root.winfo_fpixels("1i"))
        except Exception:
            dpi = BASE_DPI
        if dpi <= 0:
            dpi = BASE_DPI
        self.dpi = dpi
        self.factor = max(1.0, round(dpi / BASE_DPI, 4))
        # 显式对齐 Tk 的 point -> pixel 换算，避免 Tk 自算与系统 DPI 不一致造成二次缩放
        try:
            root.tk.call("tk", "scaling", self.dpi / 72.0)
        except Exception:
            pass

    def px(self, value: float) -> int:
        return int(round(value * self.factor))

    def px_pair(self, value: Tuple[float, ...]) -> Tuple[int, ...]:
        return tuple(int(round(v * self.factor)) for v in value)

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"UiScale(dpi={self.dpi:.1f}, factor={self.factor:.3f})"


_UI_SCALE: Optional[UiScale] = None


def init_ui_scale(root: tk.Misc) -> UiScale:
    """绑定主窗体并锁定缩放系数（必须在构建界面之前调用）。"""
    global _UI_SCALE
    _UI_SCALE = UiScale(root)
    return _UI_SCALE


def ui_scale() -> UiScale:
    """取当前缩放；界面尚未初始化时退化为 100% 基准。"""
    if _UI_SCALE is None:
        return _UiScaleFallback()
    return _UI_SCALE


class _UiScaleFallback(UiScale):
    """未初始化时的安全占位，保证 1:1 换算。"""

    def __init__(self) -> None:  # noqa: D401 - 无需绑定 root
        self.root = None
        self.dpi = BASE_DPI
        self.factor = 1.0


def px(value: float) -> int:
    """逻辑像素 -> 设备像素。"""
    return ui_scale().px(value)


def _scale_distance(value: Any, factor: float) -> Optional[Any]:
    """把 pack/grid 的距离参数按比例换算，无法解析时返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(round(value * factor))
    if isinstance(value, (tuple, list)):
        return tuple(int(round(float(v) * factor)) for v in value)
    text = str(value).strip()
    if not text:
        return None
    parts = text.replace("{", " ").replace("}", " ").split()
    try:
        nums = [int(round(float(p) * factor)) for p in parts]
    except ValueError:
        return None
    if not nums:
        return None
    return nums[0] if len(nums) == 1 else tuple(nums)


# 以逻辑像素为单位声明尺寸的控件选项（Label 的 width 是字符数，不在此列）
_PIXEL_SIZE_OPTIONS = {
    "Canvas": ("width", "height"),
    "Frame": ("width", "height"),
    "Toplevel": ("width", "height"),
    "Text": ("padx", "pady", "spacing1", "spacing2", "spacing3"),
}


def scale_layout_metrics(root: tk.Misc, factor: Optional[float] = None) -> None:
    """遍历控件树，把已布局的像素度量统一乘以 DPI 系数。

    仅处理 pack/grid 的内外边距与 Canvas/Frame/Text 的像素尺寸，
    幂等（同一控件树重复调用不会叠加缩放）。
    """
    f = ui_scale().factor if factor is None else float(factor)
    if abs(f - 1.0) < 1e-6 or root is None:
        return
    if getattr(root, "_dpi_metrics_scaled", False):
        return
    _walk_and_scale(root, f)
    try:
        root._dpi_metrics_scaled = True  # type: ignore[attr-defined]
    except Exception:
        pass


def _walk_and_scale(parent: tk.Misc, factor: float) -> None:
    for child in parent.winfo_children():
        manager = child.winfo_manager()
        try:
            info = child.pack_info() if manager == "pack" else (
                child.grid_info() if manager == "grid" else {}
            )
        except Exception:
            info = {}

        updates = {}
        if info:
            for key in ("padx", "pady", "ipadx", "ipady"):
                if key in info:
                    new_val = _scale_distance(info[key], factor)
                    if new_val is not None:
                        updates[key] = new_val
        if updates:
            try:
                if manager == "pack":
                    child.pack_configure(**updates)
                elif manager == "grid":
                    child.grid_configure(**updates)
            except Exception:
                pass

        for option in _PIXEL_SIZE_OPTIONS.get(child.winfo_class(), ()):
            try:
                raw = child.cget(option)
            except Exception:
                continue
            scaled = _scale_distance(raw, factor)
            if scaled is not None and not isinstance(scaled, tuple):
                try:
                    child.configure(**{option: scaled})
                except Exception:
                    pass

        _walk_and_scale(child, factor)
