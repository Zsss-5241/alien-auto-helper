# -*- coding: utf-8 -*-
"""设备屏幕唤醒、无密码解锁、夜间静音调暗还原以及息屏锁回控制。"""

import re
import time
from typing import Callable, Dict, Optional, Tuple

from .adb_client import AdbClient, AdbError

KEYCODE_HOME = 3
KEYCODE_BACK = 4
KEYCODE_APP_SWITCH = 187
KEYCODE_SLEEP = 223
KEYCODE_WAKEUP = 224
KEYCODE_MENU = 82


class DeviceEnvController:
    """负责设备电源状态、无密码解锁与临时媒体/亮度接管（支持安全还原）。"""

    def __init__(self, adb: AdbClient, serial: str, log: Optional[Callable[[str], None]] = None):
        self.adb = adb
        self.serial = serial
        self.log = log or (lambda _msg: None)
        self._saved_state: Optional[Dict[str, Optional[int]]] = None

    # ------------------------------------------------------------------ screen & lock state
    def is_awake(self) -> bool:
        out = self.adb.shell(self.serial, "dumpsys power", timeout=6.0)
        m = re.search(r"mWakefulness=(\w+)", out)
        if m:
            return m.group(1) == "Awake"
        return True

    def is_keyguard_showing(self) -> bool:
        out = self.adb.shell(self.serial, "dumpsys window policy", timeout=6.0)
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("showing="):
                return s.endswith("true")
            if "mIsShowing=" in s:
                return "mIsShowing=true" in s
            if "isStatusBarKeyguard=" in s:
                return "isStatusBarKeyguard=true" in s
        return False

    def wake_and_unlock(self) -> Tuple[bool, str]:
        """若灭屏则亮屏，若处于无密码锁屏则自动解锁并复核。返回 (是否已解锁, 描述)。"""
        if not self.is_awake():
            self.log("  屏幕处于熄灭状态，发送唤醒键 (KEYCODE_WAKEUP)…")
            self.adb.shell(self.serial, f"input keyevent {KEYCODE_WAKEUP}", timeout=5.0)
            time.sleep(0.8)

        if not self.is_keyguard_showing():
            return True, "屏幕已亮屏且未锁定"

        self.log("  检测到锁屏，尝试系统级无密码解锁 (wm dismiss-keyguard)…")
        try:
            self.adb.shell(self.serial, "wm dismiss-keyguard", timeout=5.0)
            time.sleep(0.7)
            if not self.is_keyguard_showing():
                return True, "已通过系统指令跳过锁屏"
        except AdbError:
            pass

        # 自适应分辨率上滑解锁（适用于禁用 dismiss-keyguard 的国产 ROM）
        w, h = self.adb.read_wm_size(self.serial)
        if w <= 0 or h <= 0:
            w, h = 1080, 2400
        x = w // 2
        y_start = int(h * 0.82)
        y_end = int(h * 0.25)
        self.log(f"  按当前分辨率 {w}×{h} 上滑解锁 ({x},{y_start}) → ({x},{y_end})…")
        self.adb.shell(self.serial, f"input swipe {x} {y_start} {x} {y_end} 320", timeout=6.0)
        time.sleep(1.0)

        if not self.is_keyguard_showing():
            return True, "已滑动解锁成功"

        # 第二次略换起止高度补试
        self.adb.shell(self.serial, f"input keyevent {KEYCODE_MENU}", timeout=5.0)
        time.sleep(0.5)
        self.adb.shell(self.serial, f"input swipe {x} {int(h * 0.88)} {x} {int(h * 0.20)} 280", timeout=6.0)
        time.sleep(1.0)

        if not self.is_keyguard_showing():
            return True, "已二次上滑解锁成功"
        return False, "未能自动解开锁屏（请确认设备没有设置密码/图案锁）"

    def sleep_screen(self) -> bool:
        """发送仅熄屏指令 KEYCODE_SLEEP (223)，安全锁屏且不误唤醒。"""
        try:
            if self.is_awake():
                self.adb.shell(self.serial, f"input keyevent {KEYCODE_SLEEP}", timeout=5.0)
                return True
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------ quiet night mode (mute + dim + restore)
    def _get_int_setting(self, key: str) -> Optional[int]:
        try:
            out = self.adb.shell(self.serial, f"settings get system {key}", timeout=5.0).strip()
            return int(out)
        except Exception:
            return None

    def _get_media_volume(self) -> Optional[int]:
        try:
            out = self.adb.shell(self.serial, "cmd media_session volume --stream 3 --get", timeout=5.0)
            m = re.search(r"volume\s+is\s+(\d+)\s+in\s+range", out)
            if m:
                return int(m.group(1))
        except Exception:
            pass
        return None

    def apply_quiet_mode(self, dim_brightness: int = 12) -> None:
        """保存原亮度和媒体音量后临时静音调暗；不支持的机型静默降级跳过。"""
        if self._saved_state is not None:
            return
        state: Dict[str, Optional[int]] = {
            "brightness_mode": self._get_int_setting("screen_brightness_mode"),
            "brightness": self._get_int_setting("screen_brightness"),
            "media_volume": self._get_media_volume(),
        }
        changed = []
        if state["brightness_mode"] is not None:
            try:
                self.adb.shell(self.serial, "settings put system screen_brightness_mode 0", timeout=5.0)
            except Exception:
                pass
        if state["brightness"] is not None:
            try:
                self.adb.shell(self.serial, f"settings put system screen_brightness {int(dim_brightness)}", timeout=5.0)
                changed.append(f"亮度 {state['brightness']}→{dim_brightness}")
            except Exception:
                state["brightness"] = None
        if state["media_volume"] is not None:
            try:
                self.adb.shell(self.serial, "cmd media_session volume --stream 3 --set 0", timeout=5.0)
                changed.append(f"媒体音量 {state['media_volume']}→0")
            except Exception:
                state["media_volume"] = None

        self._saved_state = state
        if changed:
            self.log("  已开启夜间静音低亮（" + "，".join(changed) + "；结束后自动还原）")

    def restore_quiet_mode(self) -> None:
        """恢复运行前记录的屏幕亮度和媒体音量。"""
        state = self._saved_state
        if not state:
            return
        self._saved_state = None
        restored = []
        if state.get("brightness") is not None:
            try:
                self.adb.shell(self.serial, f"settings put system screen_brightness {state['brightness']}", timeout=5.0)
                restored.append(f"亮度→{state['brightness']}")
            except Exception:
                pass
        if state.get("brightness_mode") is not None:
            try:
                self.adb.shell(self.serial, f"settings put system screen_brightness_mode {state['brightness_mode']}", timeout=5.0)
            except Exception:
                pass
        if state.get("media_volume") is not None:
            try:
                self.adb.shell(self.serial, f"cmd media_session volume --stream 3 --set {state['media_volume']}", timeout=5.0)
                restored.append(f"音量→{state['media_volume']}")
            except Exception:
                pass
        if restored:
            self.log("  已还原设备设置（" + "，".join(restored) + "）")
