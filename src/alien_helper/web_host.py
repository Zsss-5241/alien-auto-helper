# -*- coding: utf-8 -*-
"""Web 壳层宿主：把 engine / adb / store 合成 UI 状态快照，并维护增量事件流。

设计约束：
1. 页面不持有业务状态，所有动作返回完整快照 ``{"ok": True, "state": {...}}``；
2. 引擎回调来自工作线程，写入带序号的环形事件缓冲，页面用 ``/api/events?since=``
   拉增量，天然避免“跨线程直接操作 UI”；
3. 与 pywebview 的 js_api 无关——HTTP 接口即可驱动全部交互。
"""

import base64
import os
import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from . import APP_NAME, APP_VERSION
from .adb_client import AdbClient, pick_preferred_serial
from .constants import DEFAULT_STAGE_TARGETS, PHASE_NAMES
from .engine import AutomationEngine, ConnectedContext, RunResult
from .ocr_winrt import all_stages_done, annotate_shot_png, format_progress_summary
from .profiles import StateStore
from .startup import is_startup_enabled, set_startup_enabled
from .wallpaper import BackgroundInfo, resolve_background

TONE_OK_WORDS = ("[完成]", "[阶段完成]", "成功", "[账本]", "建档标定完成")
TONE_ERR_WORDS = ("失败", "错误", "异常", "未发现", "未扫到", "未检测", "超时", "未能")


def _tone_of(msg: str) -> Optional[str]:
    if any(w in msg for w in TONE_ERR_WORDS):
        return "err"
    if any(w in msg for w in TONE_OK_WORDS):
        return "ok"
    return None


class WebHost:
    def __init__(
        self,
        store: Optional[StateStore] = None,
        adb: Optional[AdbClient] = None,
    ) -> None:
        self.store = store or StateStore()
        self.adb = adb or AdbClient()
        self.engine = AutomationEngine(
            self.adb,
            self.store,
            log_cb=self._on_log,
            progress_cb=self._on_progress,
            shot_cb=self._on_shot,
        )
        self.ctx: Optional[ConnectedContext] = None
        self.worker: Optional[threading.Thread] = None
        self.stop_evt = threading.Event()
        self.last_png: bytes = b""
        self.last_cta: Optional[Tuple[int, int]] = None
        self.last_summary: str = ""

        self.scope = "stage"
        self.round_cap = 9
        self.seconds = 25
        self.toggles: Dict[str, bool] = {
            "unlock": True, "quiet": True, "sleep": True, "auto_exit": True, "startup": False,
        }
        self.running = False
        self.prog: Dict[str, Any] = {"cur": 0, "tot": 0, "pct": 0.0, "text": "待机中"}
        self.pair: Dict[str, Any] = {
            "running": False,
            "message": "输入设备「无线调试」里显示的 6 位配对码",
            "tone": "muted",
        }
        self.pair_addr: Dict[str, str] = {"pair": "", "connect": ""}

        # 事件流：seq 递增，(seq, text, tone)
        self._seq = 0
        self._events: "deque[Dict[str, Any]]" = deque(maxlen=400)
        self._lock = threading.Lock()
        self._auto_exit_lock = threading.Lock()
        self._auto_exit_timer: Optional[threading.Timer] = None
        self._auto_exit_delay_override: Optional[float] = None
        self._user_opened_from_tray = False
        self._startup_want_state = False
        self._startup_sync_lock = threading.Lock()
        self._startup_sync_thread: Optional[threading.Thread] = None
        self._bg_lock = threading.Lock()
        self._bg_cache: Optional[BackgroundInfo] = None
        self._bg_checked_at = 0.0
        self._last_logged_bg_sig = ""
        self.bg_mode = "auto"

        # 由外壳注入：隐藏/还原窗口、托盘提示与退出
        self.on_hide_window = None
        self.on_show_window = None
        self.on_minimize = None
        self.on_drag = None
        self.on_quit = None
        self.on_tray_tooltip = None
        self.on_tray_notify = None

        self._load_settings()

    # ---------------------------------------------------------------- 事件流
    def _on_log(self, msg: str) -> None:
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "text": msg, "tone": _tone_of(msg)})

    def get_events(self, since: int = 0) -> Dict[str, Any]:
        with self._lock:
            events = [e for e in self._events if e["seq"] > int(since or 0)]
            seq = self._seq
        return {"ok": True, "seq": seq, "events": events, "state": self.snapshot()}

    def _on_progress(self, cur: int, tot: int, msg: str) -> None:
        pct = (float(cur) / float(tot)) if tot else 0.0
        self.prog = {"cur": int(cur), "tot": int(tot), "pct": max(0.0, min(1.0, pct)), "text": msg}

    def _on_shot(self, png_bytes: bytes, prog: Dict[str, Any], cta_xy) -> None:
        self.last_png = png_bytes
        if cta_xy:
            self.last_cta = (int(cta_xy[0]), int(cta_xy[1]))
        self._on_log("[截图] 已捕获设备画面（可点「查看截屏」）")

    def _notify_tray(self, text: str, notify: bool = False) -> None:
        if callable(self.on_tray_tooltip):
            try:
                self.on_tray_tooltip(text)
            except Exception:
                pass
        if notify and callable(self.on_tray_notify):
            try:
                self.on_tray_notify(APP_NAME, text)
            except Exception:
                pass

    def cancel_auto_exit(self) -> None:
        with self._auto_exit_lock:
            timer = self._auto_exit_timer
            self._auto_exit_timer = None
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass

    def mark_user_opened(self) -> None:
        self._user_opened_from_tray = True
        self.cancel_auto_exit()

    def _schedule_auto_exit(self, seconds: int, msg: str) -> None:
        self.cancel_auto_exit()
        self._on_log("[自动退出] " + msg)
        delay = float(seconds)
        if self._auto_exit_delay_override is not None:
            delay = max(0.01, float(self._auto_exit_delay_override))

        def _fire() -> None:
            with self._auto_exit_lock:
                self._auto_exit_timer = None
            if callable(self.on_quit):
                try:
                    self.on_quit()
                except Exception:
                    pass

        timer = threading.Timer(delay, _fire)
        timer.daemon = True
        with self._auto_exit_lock:
            self._auto_exit_timer = timer
        timer.start()

    def _sync_startup_async(self, want: bool) -> None:
        """在后台线程同步 Windows 启动快捷方式，避免阻塞 HTTP 控制请求。"""
        self._startup_want_state = bool(want)
        if self._startup_sync_thread and self._startup_sync_thread.is_alive():
            return

        def worker():
            while True:
                target = self._startup_want_state
                try:
                    with self._startup_sync_lock:
                        if is_startup_enabled() != target:
                            set_startup_enabled(target)
                            self._on_log(
                                f"[自启] 已{'开启' if target else '关闭'} Windows 开机托盘自启。"
                            )
                except Exception as exc:
                    real = is_startup_enabled()
                    self.toggles["startup"] = real
                    if not real:
                        self.toggles["auto_exit"] = False
                    self._save_settings()
                    self._on_log(f"[自启失败] 更新 Windows 开机自启失败：{exc}")
                    break
                if self._startup_want_state == target:
                    break

        t = threading.Thread(target=worker, daemon=True)
        self._startup_sync_thread = t
        t.start()

    # --------------------------------------------------------------- 设置读写
    def _load_settings(self) -> None:
        s = self.store.settings
        startup_on = is_startup_enabled()
        cap = int(s.get("round_cap", 0) or 0)
        scope = str(s.get("scope_mode") or "")
        if scope not in ("all", "stage", "custom"):
            scope = "custom" if cap > 0 else ("all" if (startup_on or s.get("auto_stages")) else "stage")
        self.scope = scope
        self.round_cap = cap if cap > 0 else 9
        self.seconds = int(float(s.get("watch_seconds", 25.0)))
        self.toggles = {
            "unlock": bool(s.get("auto_unlock", True)),
            "quiet": bool(s.get("quiet_night", True)),
            "sleep": bool(s.get("auto_sleep", True)),
            "auto_exit": bool(s.get("auto_exit", startup_on)),
            "startup": startup_on,
        }
        self._startup_want_state = startup_on
        self.bg_mode = str(s.get("bg_mode") or "auto")
        self.glass = {
            "enabled": bool(s.get("glass_enabled", True)),
            "opacity": max(4, min(85, int(s.get("glass_opacity", 34)))),
            "blur": max(0, min(40, int(s.get("glass_blur", 2)))),
            "scrim": max(0, min(60, int(s.get("glass_scrim", 18)))),
        }

    def _save_settings(self) -> None:
        self.store.update_settings(
            run_mode="auto" if self._is_full_auto() else "manual",
            scope_mode=self.scope,
            round_cap=self.round_cap if self.scope == "custom" else 0,
            auto_stages=(self.scope == "all"),
            auto_unlock=self.toggles["unlock"],
            quiet_night=self.toggles["quiet"],
            auto_sleep=self.toggles["sleep"],
            auto_exit=self.toggles["auto_exit"],
            watch_seconds=float(self.seconds),
            bg_mode=self.bg_mode,
            glass_enabled=bool(self.glass["enabled"]),
            glass_opacity=int(self.glass["opacity"]),
            glass_blur=int(self.glass["blur"]),
            glass_scrim=int(self.glass["scrim"]),
        )

    def _is_full_auto(self) -> bool:
        t = self.toggles
        return (self.scope == "all" and t["unlock"] and t["sleep"] and t["auto_exit"] and t["startup"])

    # ------------------------------------------------------------- 状态快照
    def snapshot(self) -> Dict[str, Any]:
        ctx = self.ctx
        connected = ctx is not None
        if connected:
            transport = ("无线 %s" % ctx.wifi_ip) if ctx.is_wireless else "USB"
            dev_text = "%s  %s  %d×%d  Android %s" % (
                ctx.model, transport, ctx.width, ctx.height, ctx.android_release,
            )
        else:
            dev_text = "未连接设备（点击刷新）"

        if self._is_full_auto():
            mode, hint, tone = "auto", "已启用全自动模式", "ok"
        elif self.toggles["startup"]:
            mode, hint, tone = "manual", "已开自启，配齐其余全自动开关即切换", "warn"
        else:
            mode, hint, tone = "manual", "半自动模式（每阶段完成后手点继续）", "ok"

        if connected:
            if ctx.profile_hit:
                profile_text = "硬件档案：%s（免开局截图）" % (ctx.profile_reason or "已命中")
            else:
                profile_text = "硬件档案：%s（首轮建档后免开局截图）" % (ctx.profile_reason or "未命中")
        else:
            profile_text = "等待设备连接以检查硬件档案（老设备自动免开局截图）"

        bg_info = self.resolve_bg()
        bg_payload = (
            {
                "kind": bg_info.kind,
                "source": bg_info.source,
                "subtype": bg_info.subtype or bg_info.kind,
                "label": bg_info.label,
                "sig": bg_info.sig,
                "has_poster": bool(bg_info.poster_path),
                "web_entry": bg_info.web_entry,
                "note": bg_info.note,
            }
            if bg_info
            else {
                "kind": "none", "source": "none", "subtype": "none",
                "label": "", "sig": "none", "has_poster": False, "web_entry": "", "note": "",
            }
        )
        return {
            "app": {"name": APP_NAME, "version": APP_VERSION},
            "device": {"connected": connected, "text": dev_text},
            "bg": bg_payload,
            "glass": dict(self.glass),
            "mode": mode,
            "hint": hint,
            "hint_tone": tone,
            "scope": self.scope,
            "round_cap": self.round_cap,
            "round_cap_enabled": (self.scope == "custom"),
            "seconds": self.seconds,
            "toggles": dict(self.toggles),
            "running": self.running,
            "start_label": "开始全自动运行" if mode == "auto" else "开始运行",
            "progress": dict(self.prog),
            "stages": self._stage_rows(ctx),
            "ledger": self._ledger_meta(ctx),
            "profile_text": profile_text,
            "has_shot": bool(self.last_png),
            "last_summary": self.last_summary,
            "pair": dict(self.pair),
            "pair_addr": dict(self.pair_addr),
        }

    def _ledger_meta(self, ctx: Optional[ConnectedContext]) -> Dict[str, str]:
        if ctx is None:
            return {"label": "未连接设备", "tone": "muted"}
        ledger = self.store.get_today_ledger(ctx.hw_serial)
        date = ledger.get("date") or ""
        if ledger.get("all_done"):
            return {"label": "%s 全部完成" % date, "tone": "ok"}
        if ledger.get("prog"):
            return {"label": "%s 实时记录" % date, "tone": "live"}
        rounds = int(ledger.get("done_rounds_today") or 0)
        if rounds:
            return {"label": "%s 已跑 %d 轮" % (date, rounds), "tone": "live"}
        return {"label": "%s 尚未运行" % date, "tone": "muted"}

    def _stage_rows(self, ctx: Optional[ConnectedContext]) -> List[Dict[str, Any]]:
        targets = dict(DEFAULT_STAGE_TARGETS)
        if ctx is not None:
            targets.update(ctx.targets or {})

        if ctx is None:
            return [
                {"name": n, "ratio": 0.0, "text": "0 / %d" % targets.get(n, 9), "state": "muted"}
                for n in PHASE_NAMES
            ]

        ledger = self.store.get_today_ledger(ctx.hw_serial)
        prog = ledger.get("prog") or {}
        all_done = bool(ledger.get("all_done"))
        rows = []
        for name in PHASE_NAMES:
            tot = int(targets.get(name, 9))
            info = prog.get(name) or {}
            if all_done or info.get("done"):
                rows.append({"name": name, "ratio": 1.0, "text": "%d / %d" % (tot, tot), "state": "done"})
            elif info.get("locked"):
                rows.append({"name": name, "ratio": 0.0, "text": "待解锁", "state": "muted"})
            elif info.get("cur") is not None:
                cur = max(0, int(info["cur"]))
                rows.append({
                    "name": name,
                    "ratio": min(1.0, cur / max(1, tot)),
                    "text": "%d / %d" % (cur, tot),
                    "state": "run",
                })
            else:
                rows.append({"name": name, "ratio": 0.0, "text": "0 / %d" % tot, "state": "idle"})
        return rows

    # --------------------------------------------------------------- 壁纸背景
    def resolve_bg(self, force: bool = False) -> Optional[BackgroundInfo]:
        now = time.monotonic()
        with self._bg_lock:
            if not force and self._bg_cache is not None and (now - self._bg_checked_at) < 2.0:
                return self._bg_cache
            info = resolve_background(self.bg_mode)
            self._bg_cache = info
            self._bg_checked_at = now
            sig = info.sig if info else ""
            if info and sig != self._last_logged_bg_sig:
                self._last_logged_bg_sig = sig
                if info.kind == "video":
                    self._on_log("[壁纸] 已自动加载动态视频壁纸：%s" % info.label)
                elif info.kind == "web":
                    self._on_log("[壁纸] 已自动加载动态网页壁纸：%s" % info.label)
                elif info.note:
                    self._on_log("[壁纸] %s（%s）" % (info.label, info.note))
            return info

    def get_web_wallpaper_root(self) -> Optional[str]:
        info = self.resolve_bg(force=False)
        if info and info.kind == "web" and os.path.isfile(info.path):
            return os.path.dirname(os.path.abspath(info.path))
        return None

    def get_background_file(self, slot: str = "main") -> Tuple[Optional[str], str]:
        info = self.resolve_bg(force=False)
        if not info:
            return None, "application/octet-stream"
        if slot == "poster":
            if info.poster_path and os.path.isfile(info.poster_path):
                return info.poster_path, info.poster_mime or "image/jpeg"
            return None, "image/jpeg"
        if os.path.isfile(info.path):
            return info.path, info.mime
        return None, info.mime

    def set_bg_mode(self, mode: str) -> Dict[str, Any]:
        if mode in ("auto", "wallpaper_engine", "windows", "none"):
            self.bg_mode = mode
            self._save_settings()
            self.resolve_bg(force=True)
        return self.get_state()

    def set_glass(
        self,
        enabled: Any = True,
        opacity: Any = 34,
        blur: Any = 2,
        scrim: Any = 18,
    ) -> Dict[str, Any]:
        try:
            op = max(4, min(85, int(round(float(opacity)))))
        except (TypeError, ValueError):
            op = 34
        try:
            bl = max(0, min(40, int(round(float(blur)))))
        except (TypeError, ValueError):
            bl = 2
        try:
            sc = max(0, min(60, int(round(float(scrim)))))
        except (TypeError, ValueError):
            sc = 18
        self.glass = {
            "enabled": bool(enabled),
            "opacity": op,
            "blur": bl,
            "scrim": sc,
        }
        self._save_settings()
        return self.get_state()

    # --------------------------------------------------------------- 动作
    def get_state(self) -> Dict[str, Any]:
        return {"ok": True, "state": self.snapshot()}

    def poll_state(self) -> Dict[str, Any]:
        return {"ok": True, "state": self.snapshot()}

    def set_mode(self, mode: str) -> Dict[str, Any]:
        if mode == "auto":
            self.scope = "all"
            self.toggles.update(unlock=True, quiet=True, sleep=True, auto_exit=True, startup=True)
            self._save_settings()
            self._sync_startup_async(True)
        elif mode == "manual":
            self.scope = "stage"
            self.toggles["auto_exit"] = False
            self.toggles["startup"] = False
            self._save_settings()
            self._sync_startup_async(False)
        else:
            self._save_settings()
        return self.get_state()

    def set_scope(self, scope: str) -> Dict[str, Any]:
        if scope in ("all", "stage", "custom"):
            self.scope = scope
            self._save_settings()
        return self.get_state()

    def bump(self, key: str, delta: int) -> Dict[str, Any]:
        delta = int(delta)
        if key == "round":
            self.round_cap = max(1, min(50, self.round_cap + delta))
        elif key == "seconds":
            self.seconds = max(18, min(45, self.seconds + delta))
        self._save_settings()
        return self.get_state()

    def toggle(self, key: str) -> Dict[str, Any]:
        if key not in self.toggles:
            return self.get_state()
        self.toggles[key] = not self.toggles[key]
        if key == "startup":
            if not self.toggles["startup"]:
                self.toggles["auto_exit"] = False
            self._save_settings()
            self._sync_startup_async(self.toggles["startup"])
        else:
            self._save_settings()
        return self.get_state()

    def reset_ledger(self) -> Dict[str, Any]:
        try:
            if self.ctx is not None:
                self.store.clear_today_ledger(self.ctx.hw_serial)
                self._on_log("[账本] 已重置当前设备的今日账本记录。")
            else:
                self.store.data["ledger"].clear()
                self.store.save()
                self._on_log("[账本] 已清空本地账本记录。")
        except Exception as exc:
            return {"ok": False, "error": "重置失败：%s" % exc}
        return self.get_state()

    def show_window(self, from_tray: bool = False) -> Dict[str, Any]:
        """把已有窗口唤到前台（供第二实例/托盘复用同一实例）。"""
        if from_tray:
            self.mark_user_opened()
        if callable(self.on_show_window):
            try:
                self.on_show_window()
            except Exception:
                pass
        return self.get_state()

    def hide_to_tray(self) -> Dict[str, Any]:
        if callable(self.on_hide_window):
            try:
                self.on_hide_window()
            except Exception:
                pass
        return self.get_state()

    def open_shot(self) -> Dict[str, Any]:
        if not self.last_png:
            return {"ok": False, "error": "暂无截屏"}
        annotated = annotate_shot_png(self.last_png, self.last_cta)
        return {
            "ok": True,
            "data_url": "data:image/png;base64," + base64.b64encode(annotated).decode("ascii"),
        }

    def quit_app(self) -> Dict[str, Any]:
        if callable(self.on_quit):
            threading.Thread(target=self.on_quit, daemon=True).start()
        return {"ok": True}

    # --------------------------------------------------------------- 无线配对
    def _set_pair(self, message: str, tone: str = "muted", running: bool = False) -> None:
        self.pair = {"running": running, "message": message, "tone": tone}
        self._on_log("[无线] " + message)

    def wireless_scan(self) -> Dict[str, Any]:
        """扫描局域网 mDNS 无线调试服务，结果写回快照供浮层预填。"""
        if self.pair.get("running"):
            return self.get_state()
        self._set_pair("正在扫描局域网 mDNS 无线调试服务…", "muted", True)

        def work():
            try:
                found = self.adb.mdns_services()
                self.pair_addr = {"pair": found.get("pair", ""), "connect": found.get("connect", "")}
                if self.pair_addr["pair"] or self.pair_addr["connect"]:
                    self._set_pair(
                        "已发现服务：pair %s · connect %s"
                        % (self.pair_addr["pair"] or "-", self.pair_addr["connect"] or "-"),
                        "ok",
                    )
                else:
                    self._set_pair(
                        "未发现无线调试服务：请在设备「开发者选项 → 无线调试」中打开开关并保持同网",
                        "warn",
                    )
            except Exception as exc:
                self._set_pair("扫描失败：%s" % exc, "err")

        threading.Thread(target=work, daemon=True).start()
        return self.get_state()

    def wireless_pair(self, code: str = "", pair_addr: str = "", conn_addr: str = "") -> Dict[str, Any]:
        """执行 adb pair + connect，成功后自动刷新设备档案。"""
        code = str(code or "").strip()
        pair_addr = str(pair_addr or "").strip()
        conn_addr = str(conn_addr or "").strip()
        if not code:
            return {"ok": False, "error": "请先输入设备上显示的 6 位配对码"}
        if self.pair.get("running"):
            return self.get_state()
        self._set_pair("正在执行无线配对…", "muted", True)

        def work():
            try:
                if not pair_addr or not conn_addr:
                    found = self.adb.mdns_services()
                    self.pair_addr = {
                        "pair": pair_addr or found.get("pair", ""),
                        "connect": conn_addr or found.get("connect", ""),
                    }
                    pair_addr_eff = self.pair_addr["pair"]
                    conn_eff = self.pair_addr["connect"]
                else:
                    pair_addr_eff, conn_eff = pair_addr, conn_addr

                if not pair_addr_eff:
                    self._set_pair("配对失败：未发现配对端口，请手动填写设备弹窗里的 IP:端口", "err")
                    return

                ok, out = self.adb.pair_wireless(pair_addr_eff, code)
                if not ok:
                    self._set_pair("配对失败：%s" % (out or "adb pair 未返回成功"), "err")
                    return
                self._on_log("[无线] 配对成功：%s" % pair_addr_eff)

                if not conn_eff:
                    self.pair_addr["connect"] = self.adb.mdns_services().get("connect", "")
                    conn_eff = self.pair_addr["connect"]
                if not conn_eff:
                    self._set_pair("配对成功，但未发现连接端口，请填写连接地址后再试", "warn")
                    return

                ok2, msg2 = self.adb.connect_wireless(conn_eff, timeout=8.0)
                if not ok2:
                    self._set_pair("连接失败：%s" % msg2, "err")
                    return

                try:
                    devs = self.adb.list_online_devices()
                    if devs:
                        ctx = self.engine.inspect_device(pick_preferred_serial(devs))
                        self.ctx = ctx
                        self._on_log("[无线] 已连上 %s（%s×%s）" % (ctx.model, ctx.width, ctx.height))
                except Exception:
                    pass
                self._set_pair("配对并连接成功：%s" % conn_eff, "ok")
            except Exception as exc:
                self._set_pair("配对异常：%s" % exc, "err")

        threading.Thread(target=work, daemon=True).start()
        return self.get_state()

    # --------------------------------------------------------------- 设备
    def refresh_device(self) -> Dict[str, Any]:
        def work():
            try:
                devs = self.adb.list_online_devices()
                if not devs:
                    self.ctx = None
                    self._on_log("未发现已连接设备，请检查 USB 调试或无线配对。")
                else:
                    ctx = self.engine.inspect_device(pick_preferred_serial(devs))
                    self.ctx = ctx
                    self._on_log("已连接 %s（%d×%d, Android %s）" % (
                        ctx.model, ctx.width, ctx.height, ctx.android_release))
                    if ctx.profile_hit:
                        self._on_log("命中设备档案：%s" % (ctx.profile_reason or "已缓存坐标"))
            except Exception as exc:
                self._on_log("扫描失败：%s" % exc)

        threading.Thread(target=work, daemon=True).start()
        return self.get_state()

    def rescan(self) -> Dict[str, Any]:
        """强制打开外星仔主页并截 1 屏，重新校准按钮坐标与三阶段进度档案。"""
        if self.worker is not None and self.worker.is_alive():
            return self.get_state()
        self.cancel_auto_exit()
        self.stop_evt.clear()
        self.running = True
        self.prog = {"cur": 0, "tot": 0, "pct": 0.0, "text": "正在重新建档标定"}
        self._on_log("[建档] 截 1 屏校准按钮坐标并读取实时三阶段进度。")

        def work():
            try:
                ctx = self.ctx or self.engine.connect_best_device(wait_seconds=6.0, stop_evt=self.stop_evt)
                if not ctx:
                    self.ctx = None
                    self.prog["text"] = "未检测到在线设备"
                    self._on_log("未检测到在线设备，请确认 USB 或无线连接。")
                    return
                self.ctx = ctx
                self.engine.launch_target(ctx, stop_evt=self.stop_evt, cold=True)
                if not self.engine.wait_main(ctx, timeout=22.0, stop_evt=self.stop_evt):
                    self.prog["text"] = "未能进入外星仔主页"
                    self._on_log("未能进入外星仔主页，请确认设备已解锁并已登录。")
                    return

                prog, cta, banner, png = self.engine.capture_and_parse(
                    ctx, stop_evt=self.stop_evt, allow_dump=True,
                )
                if not png:
                    try:
                        png = self.adb.screencap_bytes(ctx.serial, timeout=15.0)
                        if png:
                            self._on_shot(png, prog, ctx.cta_xy)
                    except Exception:
                        pass
                if prog:
                    self.store.update_today_ledger(
                        ctx.hw_serial,
                        prog=prog,
                        all_done=(bool(banner) or all_stages_done(prog)),
                    )
                    self._on_log("识别进度：" + format_progress_summary(prog, ctx.targets))
                if cta:
                    self.last_cta = (int(cta["cx"]), int(cta["cy"]))
                    self._on_log("已更新按钮档案坐标：(%s,%s)" % self.last_cta)
                try:
                    self.ctx = self.engine.inspect_device(ctx.serial)
                    if self.ctx.cta_xy:
                        self.last_cta = self.ctx.cta_xy
                except Exception:
                    pass
                self.prog = {"cur": 1, "tot": 1, "pct": 1.0, "text": "建档标定完成"}
            except Exception as exc:
                self.prog["text"] = "建档异常"
                self._on_log("扫描失败：%s" % exc)
            finally:
                self.running = False

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()
        return self.get_state()

    # --------------------------------------------------------------- 运行
    def _handle_run_result(self, res: RunResult, autorun_flow: bool) -> None:
        if res.last_png:
            self.last_png = res.last_png
        self.last_summary = res.summary
        self.prog["text"] = res.summary

        if res.status == "done":
            self.prog["pct"] = 1.0
            self._on_log("[完成] %s" % res.summary)
            self._notify_tray(res.summary, notify=True)
            want_exit = autorun_flow or bool(self.toggles.get("auto_exit"))
            if want_exit and not self._user_opened_from_tray:
                self._schedule_auto_exit(3, "%s，3 秒后自动关闭" % res.summary)
            return

        if res.status == "stage_done":
            self.prog["pct"] = 1.0
            self._on_log("[阶段完成] %s" % res.summary)
            self._notify_tray(res.summary, notify=True)
            return

        if res.status == "custom_done":
            self.prog["pct"] = 1.0
            self._on_log("[完成] %s" % res.summary)
            if bool(self.toggles.get("auto_exit")) and not autorun_flow and not self._user_opened_from_tray:
                self._schedule_auto_exit(3, "%s，3 秒后自动关闭" % res.summary)
            return

        self._on_log("[%s] %s" % (res.status, res.summary))
        if res.status == "no_device" and autorun_flow and not self._user_opened_from_tray:
            self._notify_tray("未发现已连接的设备，15 秒后自动关闭", notify=True)
            self._schedule_auto_exit(15, "未发现设备，即将自动退出")
        elif res.status in ("locked", "error"):
            self._notify_tray(res.summary, notify=True)
            if autorun_flow:
                self.show_window(from_tray=True)

    def start(self, autorun_flow: bool = False) -> Dict[str, Any]:
        if self.worker is not None and self.worker.is_alive():
            return self.get_state()
        self.cancel_auto_exit()
        self._save_settings()
        self.stop_evt.clear()
        self.running = True
        self.prog = {"cur": 0, "tot": 0, "pct": 0.0, "text": "准备启动"}
        round_cap = 0 if autorun_flow else (self.round_cap if self.scope == "custom" else 0)
        auto_stages = True if autorun_flow else (self.scope == "all")

        def work():
            try:
                res = self.engine.run_all(
                    self.ctx,
                    stop_evt=self.stop_evt,
                    force_verify_start=False,
                    round_cap=round_cap,
                    auto_stages=auto_stages,
                )
                try:
                    devs = self.adb.list_online_devices()
                    if devs:
                        self.ctx = self.engine.inspect_device(pick_preferred_serial(devs))
                        if self.ctx.cta_xy:
                            self.last_cta = self.ctx.cta_xy
                except Exception:
                    pass
                self._handle_run_result(res, autorun_flow=autorun_flow)
            except Exception as exc:
                self.prog["text"] = "运行异常"
                self._on_log("运行异常：%s" % exc)
                self._notify_tray("运行异常：%s" % exc, notify=True)
                if autorun_flow:
                    self.show_window(from_tray=True)
            finally:
                self.running = False

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()
        return self.get_state()

    def stop(self) -> Dict[str, Any]:
        self.cancel_auto_exit()
        self.stop_evt.set()
        self.prog["text"] = "正在停止"
        self._on_log("正在请求安全停止任务（还原设备亮度与音量后退出）。")
        return self.get_state()
