# -*- coding: utf-8 -*-
"""全自动智能调度引擎。

核心原则：
1. 老设备（硬件序列号 + 分辨率 + 外星仔 versionCode 命中档案）开局 0 截图盲跑，仅末尾终验；
2. 点击 CTA 后依赖系统焦点探针 mCurrentFocus，绝不碰广告内的假关闭 ×；
3. 点不动或跨阶段停滞时按需触发 1 次异常补截，自动处理已领完、待解锁或坐标漂移更新档案；
4. 运行中途无线/USB 断线自动自愈重连，结束后按设置还原亮度/音量并自动息屏锁回。
"""

import random
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import APP_NAME, APP_VERSION
from .adb_client import AdbClient, AdbError, is_wireless_serial, pick_preferred_serial
from .constants import (
    DEFAULT_STAGE_TARGETS,
    MAIN_ACTIVITY_HINTS,
    MAIN_COMPONENT,
    PHASE_NAMES,
    RECENTS_CLEAR_WORDS,
    TARGET_PKG,
)
from .device_env import DeviceEnvController, KEYCODE_APP_SWITCH, KEYCODE_BACK, KEYCODE_HOME
from .ocr_winrt import (
    all_stages_done,
    any_stage_locked,
    current_stage_remaining,
    extract_targets,
    find_cta_row,
    format_progress_summary,
    has_done_banner,
    last_ocr_error,
    ocr_available,
    parse_progress_from_rows,
    parse_uiautomator_xml,
    read_png_bytes,
    remaining_all_stages,
    remaining_current_stage,
)
from .profiles import StateStore

FOCUS_RE = re.compile(r"mCurrentFocus=Window\{[^}]*?([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)\}")
FOCUS_APP_RE = re.compile(r"mFocusedApp=.*?([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)")


def short_activity_name(pkg: str, act: str) -> str:
    act = act.split("/")[-1]
    if act.startswith("."):
        act = pkg + act
    if act.startswith(pkg + "."):
        act = act[len(pkg) + 1 :]
    return act


def is_main_window(pkg: str, act: str) -> bool:
    return pkg == TARGET_PKG and act.endswith(MAIN_ACTIVITY_HINTS)


@dataclass
class ConnectedContext:
    serial: str
    hw_serial: str
    width: int
    height: int
    model: str
    android_release: str
    version_code: str
    is_wireless: bool
    wifi_ip: str = ""
    profile_hit: bool = False
    profile_reason: str = ""
    cta_xy: Optional[Tuple[int, int]] = None
    cta_box: Optional[List[int]] = None
    dump_supported: Optional[bool] = None
    targets: Dict[str, int] = field(default_factory=lambda: dict(DEFAULT_STAGE_TARGETS))


@dataclass
class RunResult:
    status: str  # "done" | "stopped" | "no_device" | "locked" | "error"
    summary: str
    rounds_run: int = 0
    last_prog: Dict[str, Any] = field(default_factory=dict)
    last_png: bytes = b""


class AutomationEngine:
    """结合 5037 Socket、设备档案与账本的三阶段自动化引擎。"""

    def __init__(
        self,
        adb: AdbClient,
        store: StateStore,
        log_cb: Optional[Callable[[str], None]] = None,
        progress_cb: Optional[Callable[[int, int, str], None]] = None,
        shot_cb: Optional[Callable[[bytes, Dict[str, Any], Optional[Tuple[int, int]]], None]] = None,
    ):
        self.adb = adb
        self.store = store
        self.log = log_cb or (lambda _m: None)
        self.progress_cb = progress_cb or (lambda _cur, _tot, _msg: None)
        self.shot_cb = shot_cb

    # ------------------------------------------------------------------ device discovery & attach
    def connect_best_device(
        self,
        wait_seconds: float = 25.0,
        stop_evt: Optional[threading.Event] = None,
    ) -> Optional[ConnectedContext]:
        """按 有线 USB → 已知局域网无线 → mDNS 广播 顺位发现并建立上下文。"""
        try:
            self.adb.ensure_server()
        except AdbError:
            pass
        deadline = time.time() + max(1.0, wait_seconds)
        last_mdns_check = 0.0
        tried_saved_wifi = False

        while time.time() < deadline:
            if stop_evt and stop_evt.is_set():
                return None

            try:
                devs = self.adb.list_online_devices()
            except AdbError:
                devs = []

            if not devs and not tried_saved_wifi:
                tried_saved_wifi = True
                for prof in self.store.data["profiles"].values():
                    if not isinstance(prof, dict):
                        continue
                    ip = prof.get("wifi_ip") or ""
                    port = int(prof.get("wifi_port") or 0)
                    if ip and port:
                        self.log(f"  尝试历史记录的无线地址 {ip}:{port}…")
                        self.adb.connect_wireless(f"{ip}:{port}", timeout=4.0)
                try:
                    devs = self.adb.list_online_devices()
                except AdbError:
                    devs = []

            if not devs and (time.time() - last_mdns_check >= 5.0):
                last_mdns_check = time.time()
                found = self.adb.mdns_services()
                c_addr = found.get("connect")
                if c_addr:
                    self.log(f"  发现局域网无线调试 {c_addr}，正在连接…")
                    self.adb.connect_wireless(c_addr, timeout=6.0)
                    try:
                        devs = self.adb.list_online_devices()
                    except AdbError:
                        devs = []

            if devs:
                serial = pick_preferred_serial(devs)
                return self.inspect_device(serial)

            time.sleep(1.8)
        return None

    def inspect_device(self, serial: str) -> ConnectedContext:
        hw_serial = self.adb.read_hardware_serial(serial)
        w, h = self.adb.read_wm_size(serial)
        if w <= 0 or h <= 0:
            w, h = 1080, 2400
        model = self.adb.shell(serial, "getprop ro.product.model", timeout=5.0).strip()
        rel = self.adb.shell(serial, "getprop ro.build.version.release", timeout=5.0).strip()
        ver_code = self.adb.read_package_version_code(serial, TARGET_PKG)
        wifi_ip = self.adb.read_wifi_ip(serial)
        wireless = is_wireless_serial(serial)

        wifi_port = 0
        if wireless and ":" in serial and not serial.startswith("_"):
            try:
                wifi_port = int(serial.rsplit(":", 1)[1])
            except ValueError:
                wifi_port = 0

        if wifi_ip or wifi_port:
            self.store.save_profile(
                hw_serial, w, h,
                model=model, android_release=rel, wifi_ip=wifi_ip, wifi_port=wifi_port,
            )

        hit, reason = self.store.is_profile_ready(hw_serial, w, h, ver_code)
        prof = self.store.get_profile(hw_serial, w, h) or {}
        cta_xy = tuple(prof["cta_xy"]) if isinstance(prof.get("cta_xy"), list) and len(prof["cta_xy"]) == 2 else None
        cta_box = prof.get("cta_box") if isinstance(prof.get("cta_box"), list) and len(prof["cta_box"]) == 4 else None
        targets = dict(DEFAULT_STAGE_TARGETS)
        if isinstance(prof.get("targets"), dict):
            targets.update({k: int(v) for k, v in prof["targets"].items() if k in PHASE_NAMES})

        return ConnectedContext(
            serial=serial,
            hw_serial=hw_serial,
            width=w,
            height=h,
            model=model or "Android",
            android_release=rel or "?",
            version_code=ver_code,
            is_wireless=wireless,
            wifi_ip=wifi_ip,
            profile_hit=hit,
            profile_reason=reason,
            cta_xy=(int(cta_xy[0]), int(cta_xy[1])) if cta_xy else None,
            cta_box=cta_box,
            dump_supported=prof.get("dump_supported"),
            targets=targets,
        )

    # ------------------------------------------------------------------ safe ADB call with auto-reconnect
    def _safe_shell(self, ctx: ConnectedContext, cmd: str, stop_evt: Optional[threading.Event], timeout: float = 12.0) -> str:
        try:
            return self.adb.shell(ctx.serial, cmd, timeout=timeout)
        except AdbError:
            self.log("  [断线保护] 检测到设备连接波动，尝试自动恢复…")
            hint_ip, hint_port = self.store.find_any_wifi_hint(ctx.hw_serial)
            new_serial = self.adb.reconnect_device(
                ctx.serial,
                known_wifi_ip=hint_ip or ctx.wifi_ip,
                known_wifi_port=hint_port,
                timeout=25.0,
                stop_check=(lambda: bool(stop_evt and stop_evt.is_set())),
                log=self.log,
            )
            if not new_serial:
                raise AdbError("设备已断开且在 25 秒内未能重连")
            ctx.serial = new_serial
            ctx.is_wireless = is_wireless_serial(new_serial)
            self.log(f"  [断线保护] 已重连至 {new_serial}，继续执行。")
            return self.adb.shell(ctx.serial, cmd, timeout=timeout)

    def focus(self, ctx: ConnectedContext, stop_evt: Optional[threading.Event] = None) -> Tuple[str, str]:
        out = self._safe_shell(ctx, "dumpsys window", stop_evt, timeout=10.0)
        m = FOCUS_RE.search(out) or FOCUS_APP_RE.search(out)
        if not m:
            return "", ""
        pkg, act = m.group(1), m.group(2)
        return pkg, short_activity_name(pkg, act)

    def launch_target(self, ctx: ConnectedContext, stop_evt: Optional[threading.Event] = None, cold: bool = True) -> bool:
        if cold:
            self._safe_shell(ctx, f"am force-stop {TARGET_PKG}", stop_evt, timeout=8.0)
            time.sleep(0.4)
        out = self._safe_shell(
            ctx,
            f"monkey -p {TARGET_PKG} -c android.intent.category.LAUNCHER 1",
            stop_evt,
            timeout=20.0,
        )
        if "No activities found" not in out:
            return True
        self._safe_shell(ctx, f"am start -n {MAIN_COMPONENT}", stop_evt, timeout=10.0)
        return True

    def wait_main(self, ctx: ConnectedContext, timeout: float = 22.0, stop_evt: Optional[threading.Event] = None) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if stop_evt and stop_evt.is_set():
                return False
            pkg, act = self.focus(ctx, stop_evt)
            if is_main_window(pkg, act):
                return True
            time.sleep(0.5)
        return False

    def clear_recents(self, ctx: ConnectedContext, stop_evt: Optional[threading.Event] = None) -> None:
        self._safe_shell(ctx, f"input keyevent {KEYCODE_APP_SWITCH}", stop_evt, timeout=6.0)
        time.sleep(1.0)
        # 若支持 dump 则快速查找「全部清除」，否则直接回桌面（避免截屏）
        if ctx.dump_supported is not False:
            xml = self._try_uiautomator_dump(ctx, stop_evt)
            rows = parse_uiautomator_xml(xml)
            for r in rows:
                if any(w in r["text"] for w in RECENTS_CLEAR_WORDS):
                    self._safe_shell(ctx, f"input tap {r['cx']} {r['cy']}", stop_evt, timeout=5.0)
                    time.sleep(0.5)
                    break
        self._safe_shell(ctx, f"input keyevent {KEYCODE_HOME}", stop_evt, timeout=5.0)

    def _try_uiautomator_dump(self, ctx: ConnectedContext, stop_evt: Optional[threading.Event] = None) -> str:
        try:
            self._safe_shell(
                ctx,
                "uiautomator dump --compressed /sdcard/_alien_helper_ui.xml",
                stop_evt,
                timeout=15.0,
            )
            xml = self._safe_shell(ctx, "cat /sdcard/_alien_helper_ui.xml", stop_evt, timeout=10.0)
            if "<hierarchy" in xml:
                self._safe_shell(ctx, "rm -f /sdcard/_alien_helper_ui.xml", stop_evt, timeout=5.0)
                return xml
        except AdbError:
            pass
        return ""

    # ------------------------------------------------------------------ screen capture & calibration
    def capture_and_parse(
        self,
        ctx: ConnectedContext,
        stop_evt: Optional[threading.Event] = None,
        allow_dump: bool = True,
    ) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], Optional[str], bytes]:
        """读取主页当前三阶段进度、CTA 按钮区域及完成横幅。"""
        rows: List[Dict[str, Any]] = []
        png_bytes = b""

        if allow_dump and ctx.dump_supported is not False:
            xml = self._try_uiautomator_dump(ctx, stop_evt)
            rows = parse_uiautomator_xml(xml)
            if rows:
                if ctx.dump_supported is None:
                    ctx.dump_supported = True
            else:
                if ctx.dump_supported is None:
                    ctx.dump_supported = False
                    self.log("  检测到当前系统禁用 uiautomator，已自动记忆并切换 Windows OCR。")

        if not rows:
            png_bytes = self.adb.screencap_bytes(ctx.serial, timeout=20.0)
            rows = read_png_bytes(png_bytes)

        prog = parse_progress_from_rows(rows) if rows else {}
        cta = find_cta_row(rows) if rows else None
        done_banner = has_done_banner(rows) if rows else None

        if prog:
            ctx.targets = extract_targets(prog, ctx.targets)
        if cta:
            ctx.cta_xy = (int(cta["cx"]), int(cta["cy"]))
            ctx.cta_box = [int(cta["x1"]), int(cta["y1"]), int(cta["x2"]), int(cta["y2"])]
            ctx.profile_hit = True
            self.store.save_profile(
                ctx.hw_serial,
                ctx.width,
                ctx.height,
                model=ctx.model,
                android_release=ctx.android_release,
                version_code=ctx.version_code,
                dump_supported=ctx.dump_supported,
                cta_xy=ctx.cta_xy,
                cta_box=ctx.cta_box,
                targets=ctx.targets,
                wifi_ip=ctx.wifi_ip,
            )
        elif prog or ctx.dump_supported is False:
            self.store.save_profile(
                ctx.hw_serial,
                ctx.width,
                ctx.height,
                model=ctx.model,
                android_release=ctx.android_release,
                version_code=ctx.version_code,
                dump_supported=ctx.dump_supported,
                targets=ctx.targets,
                wifi_ip=ctx.wifi_ip,
            )

        if self.shot_cb and png_bytes:
            self.shot_cb(png_bytes, prog, ctx.cta_xy)

        return prog, cta, done_banner, png_bytes

    def _pick_tap_xy(self, ctx: ConnectedContext, max_jitter: int) -> Tuple[int, int]:
        if not ctx.cta_xy:
            raise AdbError("没有可用的点击坐标")
        cx, cy = ctx.cta_xy
        if max_jitter <= 0:
            return cx, cy
        if ctx.cta_box and len(ctx.cta_box) == 4:
            x1, y1, x2, y2 = ctx.cta_box
            rx = max(2, min(max_jitter, (x2 - x1) // 4))
            ry = max(2, min(max_jitter, (y2 - y1) // 4))
            return cx + random.randint(-rx, rx), cy + random.randint(-ry, ry)
        return cx + random.randint(-max_jitter, max_jitter), cy + random.randint(-max_jitter, max_jitter)

    # ------------------------------------------------------------------ single ad watching round
    def _watch_ad(
        self,
        ctx: ConnectedContext,
        wait_seconds: float,
        stop_evt: threading.Event,
        enter_timeout: float = 7.5,
    ) -> Tuple[bool, float]:
        """盯焦点直到广告发奖结束。返回 (广告是否真的起来过, 总耗时)。"""
        t0 = time.time()
        ad_started_at: Optional[float] = None
        jumped = set()
        early_min = max(14.0, wait_seconds - 6.0)

        while not stop_evt.is_set():
            now = time.time()
            elapsed = now - t0
            if ad_started_at is not None and elapsed >= wait_seconds:
                break
            if ad_started_at is None and elapsed >= enter_timeout:
                # 点完按钮超过 enter_timeout 秒仍停在主页，说明未进广告（已完成/待解锁/坐标失效）
                return False, elapsed

            pkg, act = self.focus(ctx, stop_evt)
            if pkg and pkg not in (TARGET_PKG, "com.android.systemui"):
                if pkg not in jumped:
                    self.log(f"  拦截外跳广告：{pkg}")
                    jumped.add(pkg)
                self._safe_shell(ctx, f"input keyevent {KEYCODE_BACK}", stop_evt, timeout=5.0)
                time.sleep(0.7)
                pkg2, _ = self.focus(ctx, stop_evt)
                if pkg2 == pkg and len(jumped) <= 6:
                    self._safe_shell(ctx, f"am force-stop {pkg}", stop_evt, timeout=6.0)
                    time.sleep(0.4)
                continue

            if pkg == TARGET_PKG and not is_main_window(pkg, act):
                if ad_started_at is None:
                    ad_started_at = now
                    self.log(f"  广告已启动：{act}（+{elapsed:.1f}s）")
            elif ad_started_at is not None and elapsed >= early_min:
                self.log(f"  广告自动结束返回（+{elapsed:.1f}s），本轮提前完成")
                break

            time.sleep(0.35)

        return ad_started_at is not None, time.time() - t0

    def _exit_ad_round(
        self,
        ctx: ConnectedContext,
        keep_alive: bool,
        clear_after: bool,
        stop_evt: threading.Event,
    ) -> None:
        if keep_alive:
            self._safe_shell(ctx, f"input keyevent {KEYCODE_BACK}", stop_evt, timeout=5.0)
            time.sleep(1.1)
            pkg, act = self.focus(ctx, stop_evt)
            if pkg == TARGET_PKG and not is_main_window(pkg, act):
                self._safe_shell(ctx, f"input keyevent {KEYCODE_BACK}", stop_evt, timeout=5.0)
                time.sleep(0.8)
                pkg, act = self.focus(ctx, stop_evt)
            if is_main_window(pkg, act):
                return
            self.log("  返回键未能退回主页，强停 App 兜底")

        self._safe_shell(ctx, f"am force-stop {TARGET_PKG}", stop_evt, timeout=8.0)
        if clear_after:
            self.clear_recents(ctx, stop_evt)

    # ------------------------------------------------------------------ main run loop
    def run_all(
        self,
        ctx: Optional[ConnectedContext],
        *,
        stop_evt: threading.Event,
        force_verify_start: bool = False,
        round_cap: int = 0,
        auto_stages: bool = True,
    ) -> RunResult:
        """执行核心流程：查账本 → 唤醒解锁/静音调暗 → 单阶段或三阶段盲跑 → 末尾验收与补跑 → 还原并息屏。"""
        s = self.store.settings
        if ctx is None:
            ctx = self.connect_best_device(wait_seconds=25.0, stop_evt=stop_evt)
            if ctx is None:
                return RunResult("no_device", "30 秒内未检测到有线或无线调试设备")

        ledger = self.store.get_today_ledger(ctx.hw_serial)
        if not force_verify_start and round_cap <= 0 and ledger.get("all_done"):
            self.log("[今日本地账本] 记录显示今日三个阶段已全部领完，无需唤醒设备。")
            return RunResult("done", "今日账本已记录全部完成，已跳过执行", 0, ledger.get("prog") or {})

        env = DeviceEnvController(self.adb, ctx.serial, log=self.log)
        base_sec = max(12.0, float(s.get("watch_seconds", 25.0)))
        settle_sec = max(0.5, float(s.get("settle_seconds", 2.0)))
        keep_alive = True
        clear_after = bool(s.get("clear_recents", True))
        auto_unlock = bool(s.get("auto_unlock", True))
        quiet_night = bool(s.get("quiet_night", True))
        auto_sleep = bool(s.get("auto_sleep", True))
        zero_start = not force_verify_start
        jitter_px = int(s.get("zero_jitter_px", 10))
        jitter_s = float(s.get("watch_jitter_s", 2.5))

        rounds_done = 0
        last_prog: Dict[str, Any] = dict(ledger.get("prog") or {})
        last_png = b""
        finished_cleanly = False
        active_stage_name = ""

        try:
            # 1. 自动唤醒与无密码解锁
            if auto_unlock:
                ok_unlock, unlock_msg = env.wake_and_unlock()
                self.log(f"[屏幕状态] {unlock_msg}")
                if not ok_unlock:
                    return RunResult("locked", unlock_msg, 0, last_prog)

            # 2. 夜间防打扰模式（静音 + 降亮度，finally 自动还原）
            if quiet_night:
                env.apply_quiet_mode(dim_brightness=12)

            # 3. 首次建档 / 版本变化 / 手动强制检测时，开局看 1 次屏标定
            if not ctx.profile_hit or not zero_start or ctx.cta_xy is None:
                why = "手动全检" if force_verify_start else ctx.profile_reason
                self.log(f"[建档标定] {why}，打开主页截屏建档一次…")
                self.launch_target(ctx, stop_evt, cold=True)
                if not self.wait_main(ctx, timeout=24.0, stop_evt=stop_evt):
                    return RunResult("error", "24 秒内未能打开外星仔主页（请确认已登录）")
                prog0, cta0, banner0, png0 = self.capture_and_parse(ctx, stop_evt)
                if png0:
                    last_png = png0
                if prog0:
                    last_prog = prog0
                    self.store.update_today_ledger(ctx.hw_serial, prog=prog0, all_done=all_stages_done(prog0))
                    self.log("  当前进度：" + format_progress_summary(prog0, ctx.targets))
                if banner0 or all_stages_done(prog0):
                    self.store.update_today_ledger(ctx.hw_serial, all_done=True, prog=prog0)
                    finished_cleanly = True
                    return RunResult("done", "今日三个阶段已全部领完", 0, prog0, last_png)
                if ctx.cta_xy is None:
                    return RunResult("error", "未识别到「点广告 领时长」按钮位置", 0, last_prog, last_png)
                if auto_stages:
                    planned = remaining_all_stages(prog0, ctx.targets) if prog0 else sum(ctx.targets.values())
                    planned = max(1, int(planned or sum(ctx.targets.values())))
                else:
                    active_stage_name, stage_rem = current_stage_remaining(prog0, ctx.targets) if prog0 else ("阶段一", ctx.targets.get("阶段一", 9))
                    if prog0 and stage_rem == 0 and any_stage_locked(prog0):
                        return RunResult("stage_done", f"「{active_stage_name or '当前阶段'}」待解锁或已完成，请确认后手动点击继续", 0, prog0, last_png)
                    planned = max(1, int(stage_rem or ctx.targets.get(active_stage_name or "阶段一", 9)))
            else:
                if auto_stages:
                    self.log(
                        f"[档案直跑] {ctx.profile_reason}（{ctx.model} {ctx.width}×{ctx.height}，"
                        f"坐标 {ctx.cta_xy[0]},{ctx.cta_xy[1]}）→ 开局 0 截图连跑三阶段"
                    )
                    planned = self.store.estimate_remaining_from_ledger(ledger, ctx.targets)
                else:
                    active_stage_name, stage_rem = self.store.estimate_current_stage_from_ledger(ledger, ctx.targets)
                    planned = max(1, int(stage_rem or ctx.targets.get("阶段一", 9)))
                    self.log(
                        f"[档案直跑] 半自动单阶段（{active_stage_name or '当前阶段'} 预计 {planned} 轮，坐标 {ctx.cta_xy[0]},{ctx.cta_xy[1]}）→ 跑完当前阶段暂停"
                    )
                self.launch_target(ctx, stop_evt, cold=True)
                if not self.wait_main(ctx, timeout=24.0, stop_evt=stop_evt):
                    return RunResult("error", "24 秒内未能打开外星仔主页（请确认已登录）")

            if round_cap > 0:
                planned = min(planned, round_cap)

            # 4. 智能主循环：盲点 + 焦点探针 + 异常才插截 + 阶段边界/停顿 + 末尾统一验账
            stage1_cap = int(ctx.targets.get("阶段一", 9))
            stage2_cap = stage1_cap + int(ctx.targets.get("阶段二", 3))
            stage_done_baseline = int(ledger.get("done_rounds_today") or 0)
            verify_retries = 0
            idx = 0

            while not stop_evt.is_set():
                if round_cap > 0 and rounds_done >= round_cap:
                    self.log(f"\n已达到设定轮数上限 {round_cap} 轮。")
                    break

                while idx < planned and not stop_evt.is_set():
                    cur_num = rounds_done + 1
                    est_total = rounds_done + (planned - idx)
                    self.progress_cb(rounds_done, max(1, est_total), f"正在跑第 {cur_num} 轮（盲跑中）")
                    self.log(f"\n[第 {cur_num} / 预计 {est_total} 轮]")

                    pkg_now, act_now = self.focus(ctx, stop_evt)
                    if not is_main_window(pkg_now, act_now):
                        self.log("  当前不在主页，重新拉起外星仔主页…")
                        self.launch_target(ctx, stop_evt, cold=True)
                        if not self.wait_main(ctx, timeout=20.0, stop_evt=stop_evt):
                            self.log("  重试拉起仍未回到主页，尝试诊断截图…")
                            prog_e, _, _, png_e = self.capture_and_parse(ctx, stop_evt)
                            if png_e:
                                last_png = png_e
                            return RunResult("error", "连续未能回到外星仔主页", rounds_done, last_prog, last_png)

                    tx, ty = self._pick_tap_xy(ctx, jitter_px)
                    self._safe_shell(ctx, f"input tap {tx} {ty}", stop_evt, timeout=5.0)
                    wait_this = base_sec + (random.uniform(0.0, jitter_s) if jitter_s > 0 else 0.0)
                    self.log(f"  点击 ({tx},{ty})，等待发奖 {wait_this:.1f}s…")

                    seen, used = self._watch_ad(ctx, wait_this, stop_evt, enter_timeout=7.5)
                    if stop_evt.is_set():
                        break

                    if not seen:
                        # 异常触发 1 次现场诊断截图：区分 已领完 / 阶段待解锁 / 按钮改版
                        self.log(f"  [异常补截] {used:.1f}s 未进入广告，现场抓图确认原因…")
                        prog_d, cta_d, banner_d, png_d = self.capture_and_parse(ctx, stop_evt)
                        if png_d:
                            last_png = png_d
                        if prog_d:
                            last_prog = prog_d
                            self.store.update_today_ledger(ctx.hw_serial, prog=prog_d, all_done=all_stages_done(prog_d))
                            self.log("  当前进度：" + format_progress_summary(prog_d, ctx.targets))
                        if banner_d or all_stages_done(prog_d):
                            self.log("  ✓ 今日全部阶段已领完，提前收工！")
                            self.store.update_today_ledger(ctx.hw_serial, all_done=True, prog=prog_d)
                            finished_cleanly = True
                            return RunResult("done", "今日三个阶段已全部领完", rounds_done, prog_d, last_png)

                        next_stage, rem_now = current_stage_remaining(prog_d, ctx.targets) if prog_d else ("", None)
                        if not auto_stages and rounds_done > 0 and (
                            (active_stage_name and next_stage != active_stage_name)
                            or (rem_now == 0 and any_stage_locked(prog_d))
                        ):
                            return RunResult(
                                "stage_done",
                                f"「{active_stage_name or '当前阶段'}」已完成，请手动点击「开始运行」进入下一阶段",
                                rounds_done,
                                prog_d,
                                last_png,
                            )

                        if prog_d and rem_now == 0 and any_stage_locked(prog_d):
                            self.log("  当前处于阶段切换锁定，冷重启 App 刷新下一阶段…")
                            self.launch_target(ctx, stop_evt, cold=True)
                            self.wait_main(ctx, timeout=20.0, stop_evt=stop_evt)
                            prog_r, cta_r, _, png_r = self.capture_and_parse(ctx, stop_evt)
                            if png_r:
                                last_png = png_r
                            if prog_r:
                                last_prog = prog_r
                                rem_all_r = remaining_all_stages(prog_r, ctx.targets)
                                if rem_all_r is not None:
                                    idx = 0
                                    planned = max(0, rem_all_r)
                                    if round_cap > 0:
                                        planned = min(planned, max(0, round_cap - rounds_done))
                            continue

                        if cta_d:
                            new_xy = (int(cta_d["cx"]), int(cta_d["cy"]))
                            self.log(f"  已重新识别按钮位置 {new_xy} 并刷新设备档案，重试本轮…")
                            continue

                        return RunResult("error", "点击后未进广告且无法识别页面状态", rounds_done, last_prog, last_png)

                    time.sleep(settle_sec)
                    self._exit_ad_round(ctx, keep_alive=keep_alive, clear_after=clear_after, stop_evt=stop_evt)
                    rounds_done += 1
                    idx += 1
                    self.store.update_today_ledger(ctx.hw_serial, add_rounds=1)

                    # 全自动连跑跨越阶段边界时主动冷重启刷新解锁；单阶段模式则等到阶段末收尾
                    total_now = stage_done_baseline + rounds_done
                    if auto_stages and idx < planned and total_now in (stage1_cap, stage2_cap):
                        self.log("  [阶段衔接] 已达阶段边界，主动冷重启刷新下一阶段状态…")
                        self.launch_target(ctx, stop_evt, cold=True)
                        self.wait_main(ctx, timeout=20.0, stop_evt=stop_evt)
                    elif idx < planned:
                        pause = random.uniform(1.5, 3.0)
                        time.sleep(pause)

                if stop_evt.is_set() or (round_cap > 0 and rounds_done >= round_cap):
                    break

                # 5. 末尾统一截 1 张验收（确认本阶段或三阶段是否完成，缺则补跑）
                self.progress_cb(rounds_done, max(1, rounds_done), "末尾截屏验收中…")
                self.log("\n[末尾验收] 本批预计轮次已跑完，截 1 次屏确认最终进度…")
                self.launch_target(ctx, stop_evt, cold=True)
                self.wait_main(ctx, timeout=20.0, stop_evt=stop_evt)
                prog_end, _, banner_end, png_end = self.capture_and_parse(ctx, stop_evt)
                if png_end:
                    last_png = png_end
                if prog_end:
                    last_prog = prog_end
                    self.store.update_today_ledger(ctx.hw_serial, prog=prog_end, all_done=all_stages_done(prog_end))
                    self.log("  验收结果：" + format_progress_summary(prog_end, ctx.targets))

                if banner_end or all_stages_done(prog_end):
                    self.store.update_today_ledger(ctx.hw_serial, all_done=True, prog=prog_end)
                    finished_cleanly = True
                    return RunResult("done", "三阶段已全部验收完成！", rounds_done, prog_end, last_png)

                if not auto_stages:
                    end_stage, end_rem = current_stage_remaining(prog_end, ctx.targets) if prog_end else ("", None)
                    # 若当前阶段还没真正满额，按本阶段差额补跑；否则单阶段完成并提示手动进下一阶段
                    if active_stage_name and end_stage == active_stage_name and end_rem and end_rem > 0:
                        deficit = end_rem
                    else:
                        next_label = f"「{end_stage}」" if (end_stage and end_stage != active_stage_name) else "下一阶段"
                        return RunResult(
                            "stage_done",
                            f"「{active_stage_name or '当前阶段'}」已完成，请手动点击「开始运行」进入{next_label}",
                            rounds_done,
                            prog_end,
                            last_png,
                        )
                else:
                    deficit = remaining_all_stages(prog_end, ctx.targets) if prog_end else None

                if deficit is None or deficit <= 0:
                    self.store.update_today_ledger(ctx.hw_serial, prog=prog_end, all_done=(deficit == 0))
                    finished_cleanly = True
                    return RunResult("done", "任务结束（暂无可继续领取阶段）", rounds_done, prog_end, last_png)

                verify_retries += 1
                if verify_retries > 3:
                    return RunResult(
                        "error",
                        f"已连续补跑 {verify_retries - 1} 次仍剩余 {deficit} 条，请检查网络或手动查看",
                        rounds_done,
                        prog_end,
                        last_png,
                    )
                self.log(f"  [自动补跑] 核验发现还差 {deficit} 条，立即按差额补跑…")
                idx = 0
                planned = deficit
                self.store.update_today_ledger(ctx.hw_serial, prog=prog_end, all_done=False)

            if round_cap > 0 and rounds_done >= round_cap and not stop_evt.is_set():
                return RunResult("custom_done", f"已完成设定的 {rounds_done} 轮", rounds_done, last_prog, last_png)
            return RunResult("stopped", f"任务已停止，本次共完成 {rounds_done} 轮", rounds_done, last_prog, last_png)

        except Exception as exc:
            self.log(f"\n运行异常：{type(exc).__name__}: {exc}")
            return RunResult("error", str(exc), rounds_done, last_prog, last_png)
        finally:
            env.serial = ctx.serial
            if quiet_night:
                try:
                    env.restore_quiet_mode()
                except Exception:
                    pass
            if auto_sleep and finished_cleanly and not stop_evt.is_set():
                try:
                    if env.sleep_screen():
                        self.log("  已发送息屏指令，设备已安全锁回休眠。")
                except Exception:
                    pass


def run_env_selftest(adb: Optional[AdbClient] = None) -> int:
    """运行环境、WinRT OCR 与 5037 ADB 服务连通自检（不依赖 Tk）。"""
    print(f"{APP_NAME} v{APP_VERSION} selftest")
    print(f"Python: {sys.version.split()[0]}")
    print(f"OCR available: {ocr_available()}")
    client = adb or AdbClient()
    print(f"ADB binary: {client.adb_bin}")
    try:
        devs = client.list_online_devices()
        print(f"5037 server online: True, devices={len(devs)}")
        for d in devs:
            print(f"  device: {d}")
    except Exception as exc:
        print(f"5037 server check error: {exc}")
        return 1
    if not ocr_available():
        print(f"OCR error: {last_ocr_error()}")
        return 1
    print("SELFTEST_OK")
    return 0
