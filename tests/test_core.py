# -*- coding: utf-8 -*-
"""外星仔全自动助手 —— 核心模块与端到端状态机单元测试。"""

import base64
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from alien_helper.adb_client import AdbClient, pick_preferred_serial  # noqa: E402
from alien_helper.constants import DEFAULT_STAGE_TARGETS  # noqa: E402
from alien_helper.device_env import DeviceEnvController  # noqa: E402
from alien_helper.dpi import _scale_distance, enable_dpi_awareness  # noqa: E402
from alien_helper.engine import AutomationEngine, RunResult  # noqa: E402
from alien_helper.ocr_winrt import (  # noqa: E402
    all_stages_done,
    find_cta_row,
    find_missing_badge_anchors,
    parse_progress_from_rows,
    remaining_all_stages,
)
from alien_helper.profiles import StateStore  # noqa: E402
from alien_helper.ui_widgets import DesignTokens, wcag_contrast_ratio  # noqa: E402
from alien_helper.wallpaper import (  # noqa: E402
    BackgroundInfo,
    resolve_background,
    resolve_wallpaper_engine,
)
from alien_helper.web_host import WebHost  # noqa: E402
from alien_helper.webserve import start_server  # noqa: E402


class TestProfilesAndLedger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(os.path.join(self.tmp.name, "state.json"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_hardware_profile_and_version_invalidation(self):
        self.store.save_profile(
            "HW12345",
            1600,
            2560,
            model="PA2170",
            version_code="321810000",
            cta_xy=(800, 2100),
            cta_box=[650, 2050, 950, 2150],
            wifi_ip="192.168.1.104",
        )
        ok, _ = self.store.is_profile_ready("HW12345", 1600, 2560, "321810000")
        self.assertTrue(ok)

        # 横竖屏切换会命中独立 key，防止点错坐标
        ok_land, _ = self.store.is_profile_ready("HW12345", 2560, 1600, "321810000")
        self.assertFalse(ok_land)

        # App 升级 versionCode 变化时自动要求重新标定
        ok_ver, msg = self.store.is_profile_ready("HW12345", 1600, 2560, "321900000")
        self.assertFalse(ok_ver)
        self.assertIn("变更", msg)

        ip, _ = self.store.find_any_wifi_hint("HW12345")
        self.assertEqual(ip, "192.168.1.104")

        # 确认默认设置不再暴露 zero_start_shot / keep_alive（引擎内置锁定）
        self.assertNotIn("zero_start_shot", self.store.settings)
        self.assertNotIn("keep_alive", self.store.settings)
        self.assertEqual(self.store.settings["run_mode"], "manual")
        self.assertFalse(self.store.settings["auto_exit"])
        # WCAG 2.0 AA (>= 4.5:1) 对比度校验（better-colors / ui-ux-pro-max）
        self.assertGreaterEqual(wcag_contrast_ratio(DesignTokens.TEXT_PRIMARY, DesignTokens.SURFACE), 4.5)
        self.assertGreaterEqual(wcag_contrast_ratio(DesignTokens.TEXT_SECONDARY, DesignTokens.SURFACE), 4.5)
        self.assertGreaterEqual(wcag_contrast_ratio(DesignTokens.TEXT_MUTED, DesignTokens.SURFACE), 4.5)
        self.assertGreaterEqual(wcag_contrast_ratio("#FFFFFF", DesignTokens.ACCENT), 4.5)
        self.assertGreaterEqual(wcag_contrast_ratio("#FFFFFF", DesignTokens.ERR), 4.5)
        self.assertGreaterEqual(wcag_contrast_ratio(DesignTokens.OK, DesignTokens.SURFACE), 4.5)

    def test_today_ledger_rollover_and_estimation(self):
        self.store.update_today_ledger("HW12345", all_done=True, date_str="2026-12-12")
        # 跨天后自动归零
        today_entry = self.store.get_today_ledger("HW12345", date_str="2026-12-13")
        self.assertFalse(today_entry["all_done"])
        self.assertEqual(self.store.estimate_remaining_from_ledger(today_entry, DEFAULT_STAGE_TARGETS), 21)

        # 同天续跑扣除已跑轮数
        partial = self.store.update_today_ledger("HW12345", add_rounds=9, date_str="2026-12-13")
        self.assertEqual(self.store.estimate_remaining_from_ledger(partial, DEFAULT_STAGE_TARGETS), 12)


class TestAdbSocketProtocol(unittest.TestCase):
    def test_pick_preferred_serial_usb_first(self):
        devs = ["192.168.1.104:41234", "adb-400C._adb-tls-connect._tcp", "USB998877"]
        self.assertEqual(pick_preferred_serial(devs), "USB998877")
        self.assertEqual(pick_preferred_serial(["192.168.1.104:41234"]), "192.168.1.104:41234")

    def test_5037_smart_socket_devices_and_shell(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        port = srv.getsockname()[1]

        srv.settimeout(0.2)
        stop_srv = threading.Event()

        def handle_loop():
            while not stop_srv.is_set():
                try:
                    conn, _ = srv.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn:
                    while True:
                        hdr = conn.recv(4)
                        if not hdr:
                            break
                        ln = int(hdr.decode(), 16)
                        cmd = conn.recv(ln).decode()
                        if cmd == "host:devices":
                            conn.sendall(b"OKAY")
                            body = b"TESTUSB01\tdevice\n"
                            conn.sendall(f"{len(body):04x}".encode() + body)
                            break
                        elif cmd.startswith("host:transport:"):
                            conn.sendall(b"OKAY")
                        elif cmd.startswith("shell:"):
                            conn.sendall(b"OKAY")
                            conn.sendall(b"ok\r\n")
                            break

        t = threading.Thread(target=handle_loop, daemon=True)
        t.start()
        try:
            client = AdbClient(host="127.0.0.1", port=port)
            self.assertEqual(client.list_online_devices(), ["TESTUSB01"])
            self.assertEqual(client.shell("TESTUSB01", "echo ok"), "ok")
        finally:
            stop_srv.set()
            srv.close()


class TestOcrParsing(unittest.TestCase):
    @staticmethod
    def _row(text, x1, y1, x2, y2):
        return {
            "text": text,
            "norm": text.replace(" ", ""),
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "cx": (x1 + x2) // 2, "cy": (y1 + y2) // 2,
        }

    def test_progress_cta_and_missing_badges(self):
        rows = [
            self._row("阶段一", 100, 300, 260, 340),
            self._row("已完成", 900, 290, 1050, 330),
            self._row("阶段二", 100, 620, 260, 660),
            self._row("2/3", 920, 610, 1030, 650),
            self._row("加油包", 100, 940, 260, 980),
            # 漏识别紫底 0/9 角标
            self._row("点广告", 350, 1180, 480, 1240),
            self._row("领时长", 500, 1180, 660, 1240),
        ]
        missing = find_missing_badge_anchors(rows)
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0][2], "加油包")

        cta = find_cta_row(rows)
        self.assertIsNotNone(cta)
        self.assertEqual(cta["cx"], 505)

        rows.append(self._row("0/9", 920, 940, 1040, 975))
        prog = parse_progress_from_rows(rows)
        self.assertTrue(prog["阶段一"]["done"])
        self.assertEqual(prog["阶段二"]["cur"], 2)
        self.assertEqual(remaining_all_stages(prog, DEFAULT_STAGE_TARGETS), 10)
        self.assertFalse(all_stages_done(prog))


class _MockAdb:
    def __init__(self):
        self.cmds = []
        self.awake = False
        self.keyguard = True
        self.brightness = 200
        self.brightness_mode = 1
        self.volume = 9
        self.ad_active = False

    def ensure_server(self):
        return None

    def mdns_services(self):
        return {}

    def connect_wireless(self, *_args, **_kwargs):
        return False, ""

    def list_online_devices(self):
        return ["MOCKUSB01"]

    def read_hardware_serial(self, _serial):
        return "MOCKHW01"

    def read_wm_size(self, _serial):
        return 1600, 2560

    def read_wifi_ip(self, _serial):
        return "192.168.1.99"

    def read_package_version_code(self, _serial, _pkg):
        return "321810000"

    def shell(self, _serial, cmd, timeout=15.0):
        self.cmds.append(cmd)
        if cmd == "dumpsys power":
            return f"mWakefulness={'Awake' if self.awake else 'Asleep'}"
        if cmd == "dumpsys window policy":
            return f"showing={'true' if self.keyguard else 'false'}"
        if "keyevent 224" in cmd:
            self.awake = True
            return ""
        if cmd == "wm dismiss-keyguard":
            # 模拟国产系统拦截 wm dismiss-keyguard，触发上滑解锁
            return ""
        if cmd.startswith("input swipe"):
            self.keyguard = False
            return ""
        if "keyevent 223" in cmd:
            self.awake = False
            return ""
        if cmd == "settings get system screen_brightness":
            return str(self.brightness)
        if cmd == "settings get system screen_brightness_mode":
            return str(self.brightness_mode)
        if cmd.startswith("settings put system screen_brightness "):
            self.brightness = int(cmd.split()[-1])
            return ""
        if cmd.startswith("settings put system screen_brightness_mode "):
            self.brightness_mode = int(cmd.split()[-1])
            return ""
        if cmd == "cmd media_session volume --stream 3 --get":
            return f"[V] volume is {self.volume} in range [0..15]"
        if cmd.startswith("cmd media_session volume --stream 3 --set "):
            self.volume = int(cmd.split()[-1])
            return ""
        if cmd == "dumpsys window":
            if self.ad_active:
                return "mCurrentFocus=Window{123 com.etalien.booster/com.qq.e.ads.PortraitADActivity}"
            return "mCurrentFocus=Window{123 com.etalien.booster/com.etalien.booster.ui.MainActivity}"
        if cmd.startswith("input tap "):
            self.ad_active = True
            return ""
        if "keyevent 4" in cmd:
            self.ad_active = False
            return ""
        return "ok"


class TestEnvAndEngine(unittest.TestCase):
    def test_unlock_quiet_restore_and_sleep(self):
        adb = _MockAdb()
        env = DeviceEnvController(adb, "MOCKUSB01")
        ok, msg = env.wake_and_unlock()
        self.assertTrue(ok)
        self.assertIn("滑动解锁", msg)
        self.assertTrue(any("input swipe 800 2099 800 640" in c for c in adb.cmds))

        env.apply_quiet_mode(dim_brightness=12)
        self.assertEqual(adb.brightness, 12)
        self.assertEqual(adb.volume, 0)

        env.restore_quiet_mode()
        self.assertEqual(adb.brightness, 200)
        self.assertEqual(adb.brightness_mode, 1)
        self.assertEqual(adb.volume, 9)

        self.assertTrue(env.sleep_screen())
        self.assertFalse(adb.awake)

    def test_zero_start_shot_and_final_verify(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            store = StateStore(os.path.join(tmp.name, "state.json"))
            store.update_settings(
                watch_seconds=0.05,
                settle_seconds=0.01,
                clear_recents=False,
                zero_jitter_px=4,
                watch_jitter_s=0.0,
            )
            store.save_profile(
                "MOCKHW01", 1600, 2560,
                version_code="321810000",
                dump_supported=False,
                cta_xy=(800, 2100),
                cta_box=[700, 2060, 900, 2140],
                targets={"阶段一": 1, "阶段二": 0, "加油包": 0},
            )
            adb = _MockAdb()
            adb.awake = True
            adb.keyguard = False
            engine = AutomationEngine(adb, store)

            # 末尾唯一 1 次截屏返回已完成状态
            from unittest.mock import patch
            with patch.object(
                engine,
                "capture_and_parse",
                return_value=(
                    {
                        "阶段一": {"done": True, "locked": False, "cur": 1, "total": 1},
                        "阶段二": {"done": True, "locked": False, "cur": 0, "total": 0},
                        "加油包": {"done": True, "locked": False, "cur": 0, "total": 0},
                    },
                    None,
                    None,
                    b"FAKEPNG",
                ),
            ) as mock_cap, patch("time.sleep", return_value=None):
                ctx = engine.inspect_device("MOCKUSB01")
                res = engine.run_all(ctx, stop_evt=threading.Event())

            self.assertEqual(res.status, "done")
            self.assertEqual(res.rounds_run, 1)
            # 确认开局 0 截图，整个流程只在最后验账调了 1 次 capture_and_parse
            self.assertEqual(mock_cap.call_count, 1)
            # 确认结束后自动还原亮度/音量并息屏
            self.assertEqual(adb.brightness, 200)
            self.assertEqual(adb.volume, 9)
            self.assertFalse(adb.awake)
            # 确认写入今日账本
            self.assertTrue(store.get_today_ledger("MOCKHW01")["all_done"])
        finally:
            tmp.cleanup()

    def test_semi_auto_single_stage_pause(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            store = StateStore(os.path.join(tmp.name, "state.json"))
            store.update_settings(
                watch_seconds=0.05,
                settle_seconds=0.01,
                clear_recents=False,
                zero_jitter_px=4,
                watch_jitter_s=0.0,
            )
            store.save_profile(
                "MOCKHW01", 1600, 2560,
                version_code="321810000",
                dump_supported=False,
                cta_xy=(800, 2100),
                cta_box=[700, 2060, 900, 2140],
                targets={"阶段一": 1, "阶段二": 3, "加油包": 9},
            )
            adb = _MockAdb()
            adb.awake = True
            adb.keyguard = False
            engine = AutomationEngine(adb, store)

            from unittest.mock import patch
            with patch.object(
                engine,
                "capture_and_parse",
                return_value=(
                    {
                        "阶段一": {"done": True, "locked": False, "cur": 1, "total": 1},
                        "阶段二": {"done": False, "locked": False, "cur": 0, "total": 3},
                        "加油包": {"done": False, "locked": True, "cur": None, "total": None},
                    },
                    None,
                    None,
                    b"FAKEPNG",
                ),
            ) as mock_cap, patch("time.sleep", return_value=None):
                ctx = engine.inspect_device("MOCKUSB01")
                res = engine.run_all(ctx, stop_evt=threading.Event(), auto_stages=False)

            self.assertEqual(res.status, "stage_done")
            self.assertEqual(res.rounds_run, 1)
            self.assertIn("阶段一", res.summary)
            self.assertEqual(mock_cap.call_count, 1)
            # 阶段之间暂停时不息屏，但需还原亮度音量
            self.assertEqual(adb.brightness, 200)
            self.assertEqual(adb.volume, 9)
            self.assertTrue(adb.awake)
            self.assertFalse(store.get_today_ledger("MOCKHW01")["all_done"])
        finally:
            tmp.cleanup()


class TestWebHostAndApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = StateStore(os.path.join(self.tmp.name, "state.json"))
        self.adb = _MockAdb()
        self.adb.awake = True
        self.adb.keyguard = False
        self.startup_patch = patch("alien_helper.web_host.is_startup_enabled", return_value=False)
        self.set_startup_patch = patch("alien_helper.web_host.set_startup_enabled")
        self.startup_patch.start()
        self.mock_set_startup = self.set_startup_patch.start()

    def tearDown(self):
        self.startup_patch.stop()
        self.set_startup_patch.stop()
        self.tmp.cleanup()

    @staticmethod
    def _fake_png(width: int = 200, height: int = 200) -> bytes:
        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (width, height), (20, 24, 34)).save(buf, format="PNG")
        return buf.getvalue()

    def _wait_worker(self, host: WebHost, timeout: float = 3.0) -> None:
        if host.worker is not None:
            host.worker.join(timeout)

    def test_autorun_auto_exit_tray_and_error_reveal(self):
        host = WebHost(store=self.store, adb=self.adb)
        host._auto_exit_delay_override = 0.02
        quit_evt = threading.Event()
        show_calls = []
        notifies = []
        host.on_quit = quit_evt.set
        host.on_show_window = lambda: show_calls.append(True)
        host.on_tray_notify = lambda title, msg: notifies.append((title, msg))

        # 即便用户此前选了单阶段，--autorun 也必须强制 auto_stages=True 且完成后退出
        host.set_scope("stage")
        seen_args = []

        def fake_run_all(ctx, *, stop_evt, force_verify_start=False, round_cap=0, auto_stages=True):
            seen_args.append((round_cap, auto_stages))
            return RunResult("done", "三阶段已完成", 2, {}, self._fake_png())

        with patch.object(host.engine, "run_all", side_effect=fake_run_all):
            host.start(autorun_flow=True)
            self._wait_worker(host)

        self.assertEqual(seen_args, [(0, True)])
        self.assertTrue(quit_evt.wait(1.0))
        self.assertTrue(any("三阶段已完成" in msg for _, msg in notifies))

        # 打开托盘面板后（_user_opened_from_tray=True），即使开了 auto_exit 也不再强制关闭
        quit_evt.clear()
        host.toggles["auto_exit"] = True
        host.show_window(from_tray=True)
        with patch.object(host.engine, "run_all", side_effect=fake_run_all):
            host.start(autorun_flow=False)
            self._wait_worker(host)
        self.assertFalse(quit_evt.wait(0.08))

        # --autorun 遇到异常时需弹出控制面板窗口
        def fake_err(*_a, **_kw):
            return RunResult("error", "模拟解锁失败")

        with patch.object(host.engine, "run_all", side_effect=fake_err):
            host.start(autorun_flow=True)
            self._wait_worker(host)
        self.assertGreaterEqual(len(show_calls), 2)

    def test_rescan_and_cta_annotated_shot(self):
        host = WebHost(store=self.store, adb=self.adb)
        png = self._fake_png(240, 240)

        def fake_cap(ctx, stop_evt=None, allow_dump=True):
            ctx.cta_xy = (120, 140)
            ctx.cta_box = [80, 120, 160, 160]
            ctx.profile_hit = True
            self.store.save_profile(
                ctx.hw_serial, ctx.width, ctx.height, version_code=ctx.version_code,
                cta_xy=ctx.cta_xy, cta_box=ctx.cta_box,
            )
            prog = {
                "阶段一": {"done": True, "locked": False, "cur": 9, "total": 9},
                "阶段二": {"done": False, "locked": False, "cur": 1, "total": 3},
                "加油包": {"done": False, "locked": True, "cur": None, "total": None},
            }
            host._on_shot(png, prog, ctx.cta_xy)
            return prog, {"cx": 120, "cy": 140}, None, png

        with patch.object(host.engine, "launch_target", return_value=True), \
             patch.object(host.engine, "wait_main", return_value=True), \
             patch.object(host.engine, "capture_and_parse", side_effect=fake_cap):
            host.rescan()
            self._wait_worker(host)

        self.assertEqual(host.last_cta, (120, 140))
        shot_resp = host.open_shot()
        self.assertTrue(shot_resp["ok"])
        prefix = "data:image/png;base64,"
        self.assertTrue(shot_resp["data_url"].startswith(prefix))
        raw = base64.b64decode(shot_resp["data_url"][len(prefix):])
        from PIL import Image

        im = Image.open(io.BytesIO(raw)).convert("RGB")
        # 验证准星中心点已绘制黄色十字线 (242, 184, 75)
        px_rgb = im.getpixel((120, 140))
        self.assertGreater(px_rgb[0], 200)
        self.assertLess(px_rgb[2], 120)

    def test_async_startup_sync_and_http_and_css_contrast(self):
        started = threading.Event()
        release = threading.Event()

        def slow_startup(_enable):
            started.set()
            release.wait(1.0)

        self.mock_set_startup.side_effect = slow_startup
        host = WebHost(store=self.store, adb=self.adb)
        t0 = time.monotonic()
        resp = host.set_mode("auto")
        elapsed = time.monotonic() - t0
        # 切换全自动必须立即返回，不能阻塞等待 PowerShell
        self.assertLess(elapsed, 0.25)
        self.assertEqual(resp["state"]["mode"], "auto")
        self.assertEqual(resp["state"]["hint_tone"], "ok")
        self.assertTrue(started.wait(0.5))
        release.set()
        if host._startup_sync_thread:
            host._startup_sync_thread.join(1.0)
        # 切回半自动也必须保持与全自动一致的绿色提示语态
        resp_m = host.set_mode("manual")
        self.assertEqual(resp_m["state"]["hint_tone"], "ok")
        host.set_mode("auto")
        if host._startup_sync_thread:
            host._startup_sync_thread.join(1.0)

        # HTTP 接口集成验证
        webui_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "alien_helper", "webui"))
        srv, url = start_server(webui_dir, host, port=43950)
        try:
            with urllib.request.urlopen(url.replace("/index.html", "/api/state"), timeout=3.0) as r:
                data = json.loads(r.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertEqual(data["state"]["mode"], "auto")

            req = urllib.request.Request(
                url.replace("/index.html", "/api/action"),
                data=json.dumps({"name": "set_scope", "args": ["custom"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0) as r:
                act_data = json.loads(r.read().decode("utf-8"))
            self.assertTrue(act_data["ok"])
            self.assertEqual(act_data["state"]["scope"], "custom")
        finally:
            srv.shutdown()
            srv.server_close()

        # WebUI CSS WCAG AA (>= 4.5:1) 与 DPI 助手校验
        with open(os.path.join(webui_dir, "styles.css"), "r", encoding="utf-8") as f:
            css = f.read()
        colors = dict(re.findall(r"(--[a-z0-9-]+):\s*(#[0-9a-fA-F]{6})", css))
        for fg_key in ("--fg", "--fg-2", "--fg-3"):
            for bg_key in ("--surface", "--surface-2"):
                self.assertGreaterEqual(wcag_contrast_ratio(colors[fg_key], colors[bg_key]), 4.5)
        self.assertGreaterEqual(wcag_contrast_ratio("#FFFFFF", colors["--accent"]), 4.5)
        self.assertIn("object-fit: contain", css)
        self.assertRegex(css, r"\.hint\s*\{[^}]*color:\s*var\(--ok\)")
        self.assertIn(enable_dpi_awareness(), ("per-monitor-v2", "per-monitor", "system", "unaware", "non-windows"))
        self.assertEqual(_scale_distance("10 20", 1.25), (12, 25))

    def test_wallpaper_resolution_and_range_streaming(self):
        # 1) H.264 视频壁纸应返回 video + preview 海报图
        ws = os.path.join(self.tmp.name, "we_h264")
        os.makedirs(ws, exist_ok=True)
        vid_h264 = os.path.join(ws, "clip.mp4")
        with open(vid_h264, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42moovavc1")
        poster = os.path.join(ws, "preview.jpg")
        with open(poster, "wb") as f:
            f.write(self._fake_png(512, 512))
        with open(os.path.join(ws, "project.json"), "w", encoding="utf-8") as f:
            json.dump({"title": "测试动态壁纸", "type": "video", "file": "clip.mp4", "preview": "preview.jpg"}, f)

        cfg_path = os.path.join(self.tmp.name, "config.json")
        user_key = os.environ.get("USERNAME") or "Admin"
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({user_key: {"general": {"wallpaperconfig": {"selectedwallpapers": {"Monitor0": {"file": vid_h264}}}}}}, f)

        info_v = resolve_wallpaper_engine(cfg_path)
        self.assertIsNotNone(info_v)
        self.assertEqual(info_v.kind, "video")
        self.assertEqual(info_v.poster_path, os.path.normpath(poster))
        self.assertEqual(info_v.label, "测试动态壁纸")

        # 2) mp4v 编码不支持浏览器直出时，应自动降级到 preview 封面图
        vid_mp4v = os.path.join(ws, "old.mp4")
        with open(vid_mp4v, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42moovmp4v")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({user_key: {"general": {"wallpaperconfig": {"selectedwallpapers": {"Monitor0": {"file": vid_mp4v}}}}}}, f)
        info_fallback = resolve_wallpaper_engine(cfg_path)
        self.assertIsNotNone(info_fallback)
        self.assertEqual(info_fallback.kind, "image")
        self.assertEqual(info_fallback.subtype, "mp4v_fallback")
        self.assertEqual(info_fallback.path, os.path.normpath(poster))

        # 2b) 极低分辨率 (<480px) 缩略图不得作为视频加载海报，避免全屏马赛克闪烁
        with open(poster, "wb") as f:
            f.write(self._fake_png(160, 160))
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({user_key: {"general": {"wallpaperconfig": {"selectedwallpapers": {"Monitor0": {"file": vid_h264}}}}}}, f)
        info_low = resolve_wallpaper_engine(cfg_path)
        self.assertIsNotNone(info_low)
        self.assertEqual(info_low.kind, "video")
        self.assertEqual(info_low.poster_path, "")

        # 2c) Web 网页包壁纸 (type: "web") 应返回 kind="web" 且 web_entry 为 index.html
        ws_web = os.path.join(self.tmp.name, "we_web")
        os.makedirs(os.path.join(ws_web, "assets"), exist_ok=True)
        html_entry = os.path.join(ws_web, "index.html")
        with open(html_entry, "w", encoding="utf-8") as f:
            f.write("<html><body><script src='assets/app.js'></script></body></html>")
        with open(os.path.join(ws_web, "assets", "app.js"), "w", encoding="utf-8") as f:
            f.write("window.__weReady = true;")
        with open(os.path.join(ws_web, "project.json"), "w", encoding="utf-8") as f:
            json.dump({"title": "网页动态壁纸", "type": "web", "file": "index.html"}, f)
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({user_key: {"general": {"wallpaperconfig": {"selectedwallpapers": {"Monitor0": {"file": html_entry}}}}}}, f)
        info_web = resolve_wallpaper_engine(cfg_path)
        self.assertIsNotNone(info_web)
        self.assertEqual(info_web.kind, "web")
        self.assertEqual(info_web.subtype, "web")
        self.assertEqual(info_web.web_entry, "index.html")

        # 2d) scene.pkg 场景包优先提取内部高清贴图 (16:9)，不退用 1:1 低分辨率封面
        import struct

        ws_scene = os.path.join(self.tmp.name, "we_scene_pkg")
        os.makedirs(ws_scene, exist_ok=True)
        with open(os.path.join(ws_scene, "preview.jpg"), "wb") as f:
            f.write(self._fake_png(512, 512))
        with open(os.path.join(ws_scene, "project.json"), "w", encoding="utf-8") as f:
            json.dump({"title": "测试场景包", "type": "Scene", "file": "scene.json", "preview": "preview.jpg"}, f)
        tex_png = self._fake_png(960, 540)
        tex_blob = b"TEXV0005\x00TEXI0001\x00" + (b"\x00" * 24) + b"TEXB0004\x00" + (b"\x00" * 16) + tex_png
        pkg_files = [
            ("scene.json", json.dumps({"objects": [{"visible": True, "image": "models/bg.json"}]}).encode("utf-8")),
            ("models/bg.json", json.dumps({"material": "materials/bg.json"}).encode("utf-8")),
            ("materials/bg.json", json.dumps({"passes": [{"textures": ["bg"]}]}).encode("utf-8")),
            ("materials/bg.tex", tex_blob),
        ]
        scene_pkg = os.path.join(ws_scene, "scene.pkg")
        with open(scene_pkg, "wb") as f:
            f.write(struct.pack("<I", 8) + b"PKGV0022" + struct.pack("<I", len(pkg_files)))
            off = 0
            for pname, pdata in pkg_files:
                nb = pname.encode("utf-8")
                f.write(struct.pack("<I", len(nb)) + nb + struct.pack("<II", off, len(pdata)))
                off += len(pdata)
            for _pname, pdata in pkg_files:
                f.write(pdata)
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({user_key: {"general": {"wallpaperconfig": {"selectedwallpapers": {"Monitor0": {"file": scene_pkg}}}}}}, f)
        info_scene = resolve_wallpaper_engine(cfg_path)
        self.assertIsNotNone(info_scene)
        self.assertEqual(info_scene.kind, "image")
        self.assertEqual(info_scene.subtype, "scene")
        self.assertIn("提取高清原图", info_scene.note)
        from PIL import Image as _PilImg

        with _PilImg.open(info_scene.path) as ext_im:
            self.assertEqual(ext_im.size, (960, 540))

        # 3) WE 未运行且用户设置了自定义 Windows 壁纸时，auto 优先采用自定义桌面壁纸
        custom_win = BackgroundInfo("image", "windows", "my.jpg", poster, "image/jpeg", "sig_win")
        with patch("alien_helper.wallpaper.is_wallpaper_engine_running", return_value=False), \
             patch("alien_helper.wallpaper.resolve_windows_wallpaper", return_value=custom_win):
            picked = resolve_background("auto", we_config_path=cfg_path)
            self.assertEqual(picked.source, "windows")
        with patch("alien_helper.wallpaper.is_wallpaper_engine_running", return_value=True), \
             patch("alien_helper.wallpaper.resolve_windows_wallpaper", return_value=custom_win):
            picked2 = resolve_background("auto", we_config_path=cfg_path)
            self.assertEqual(picked2.source, "wallpaper_engine")

        # 3b) 无任何壁纸可用时，默认返回 None（不携带默认图）
        with patch("alien_helper.wallpaper.resolve_wallpaper_engine", return_value=None), \
             patch("alien_helper.wallpaper.resolve_windows_wallpaper", return_value=None):
            self.assertIsNone(resolve_background("auto"))
            host_none = WebHost(store=self.store, adb=self.adb)
            self.assertEqual(host_none.snapshot()["bg"]["kind"], "none")
            self.assertEqual(host_none.snapshot()["glass"], {"enabled": True, "opacity": 34, "blur": 2, "scrim": 18})
            resp_g = host_none.set_glass(True, 18, 12, 10)
            self.assertEqual(resp_g["state"]["glass"], {"enabled": True, "opacity": 18, "blur": 12, "scrim": 10})
            reloaded = WebHost(store=StateStore(self.store.path), adb=self.adb)
            self.assertEqual(reloaded.snapshot()["glass"]["opacity"], 18)

        # 4) /api/bg 与 HTTP 206 Range 分片读取校验
        blob_path = os.path.join(self.tmp.name, "range.bin")
        with open(blob_path, "wb") as f:
            f.write(b"0123456789")
        host = WebHost(store=self.store, adb=self.adb)
        webui_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src", "alien_helper", "webui"))
        with patch.object(host, "get_background_file", return_value=(blob_path, "video/mp4")):
            srv, url = start_server(webui_dir, host, port=43960)
            try:
                bg_url = url.replace("/index.html", "/api/bg")
                req = urllib.request.Request(bg_url, headers={"Range": "bytes=2-5"})
                with urllib.request.urlopen(req, timeout=3.0) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.headers.get("Content-Range"), "bytes 2-5/10")
                    self.assertEqual(r.read(), b"2345")

                req_sfx = urllib.request.Request(bg_url, headers={"Range": "bytes=-3"})
                with urllib.request.urlopen(req_sfx, timeout=3.0) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.read(), b"789")

                # /favicon.ico 路由与 Win32 窗口图标加载校验
                with urllib.request.urlopen(url.replace("/index.html", "/favicon.ico?v=2"), timeout=3.0) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn("icon", (r.headers.get("Content-Type") or "").lower())
                    ico_bytes = r.read()
                    self.assertGreater(len(ico_bytes), 1000)
                with open(os.path.join(webui_dir, "index.html"), "r", encoding="utf-8") as f:
                    self.assertIn('href="/favicon.ico', f.read())
                from alien_helper.web_desktop import _load_window_icons
                h_big, h_sml = _load_window_icons()
                self.assertTrue(bool(h_big and h_sml))

                # /api/bg-web/* 静态挂载与路径越权防护校验
                with patch.object(host, "get_web_wallpaper_root", return_value=ws_web):
                    with urllib.request.urlopen(url.replace("/index.html", "/api/bg-web/assets/app.js"), timeout=3.0) as r:
                        self.assertEqual(r.status, 200)
                        self.assertIn(b"__weReady", r.read())
                    with self.assertRaises(urllib.error.HTTPError) as ctx_err:
                        urllib.request.urlopen(url.replace("/index.html", "/api/bg-web/../outside.txt"), timeout=3.0)
                    self.assertIn(ctx_err.exception.code, (403, 404))
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
