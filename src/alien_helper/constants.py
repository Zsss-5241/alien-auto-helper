# -*- coding: utf-8 -*-
"""全局常量与路径定位。"""

import os
import re
import sys

TARGET_PKG = "com.etalien.booster"
MAIN_ACTIVITY_HINTS = ("MainActivity", "SplashActivity")
MAIN_COMPONENT = f"{TARGET_PKG}/com.etalien.booster.ui.MainActivity"

PHASE_NAMES = ("阶段一", "阶段二", "加油包")
DEFAULT_STAGE_TARGETS = {"阶段一": 9, "阶段二": 3, "加油包": 9}

CTA_KEYWORDS = ("领时长", "点广告", "点广", "观看广告", "看广告")
CTA_EXCLUDE_WORDS = ("免费玩", "每日刷新", "待解锁", "已完成", "明日再来")
DONE_PAGE_WORDS = ("明日再来", "已看完", "次数已用完", "已达上限")
RECENTS_CLEAR_WORDS = (
    "全部清除", "清除全部", "清除所有", "全部关闭", "关闭所有",
    "清理全部", "一键清理", "Clear all", "Clear All", "清除",
)

COUNT_PATTERN = re.compile(r"(\d+)\s*/\s*(\d+)")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
NO_WINDOW_FLAG = 0x08000000 if sys.platform == "win32" else 0


def app_data_dir() -> str:
    """持久化用户配置、设备档案和今日本地账本目录（不随软件升级覆盖）。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "AlienAutoHelper")
    os.makedirs(path, exist_ok=True)
    return path


def resource_root() -> str:
    """运行期静态资源根目录（兼容源码直接运行与 PyInstaller 打包）。"""
    if getattr(sys, "frozen", False):
        return getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def find_adb_binary() -> str:
    """查找随附或内置的 adb.exe，找不到时退回系统 PATH 中的 adb。"""
    frozen_base = getattr(sys, "_MEIPASS", "")
    exe_dir = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else ""
    repo_root = resource_root()
    candidates = [
        os.path.join(frozen_base, "adb", "adb.exe") if frozen_base else "",
        os.path.join(frozen_base, "adb.exe") if frozen_base else "",
        os.path.join(exe_dir, "_internal", "adb", "adb.exe") if exe_dir else "",
        os.path.join(repo_root, "runtime", "adb", "adb.exe"),
        os.path.join(repo_root, "adb.exe"),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return p
    return "adb"
