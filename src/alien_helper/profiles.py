# -*- coding: utf-8 -*-
"""设备硬件档案（序列号 + 分辨率 + 版本指纹）、今日本地账本与用户偏好持久化。"""

import datetime
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from .constants import DEFAULT_STAGE_TARGETS, PHASE_NAMES, app_data_dir


def today_str() -> str:
    return datetime.date.today().strftime("%Y-%m-%d")


def default_settings() -> Dict[str, Any]:
    return {
        "run_mode": "manual",
        "scope_mode": "stage",  # "all" | "stage" | "custom"
        "round_cap": 0,
        "watch_seconds": 25.0,
        "settle_seconds": 2.0,
        "clear_recents": True,
        "auto_stages": False,
        "auto_unlock": True,
        "quiet_night": True,
        "auto_sleep": True,
        "auto_exit": False,
        "zero_jitter_px": 10,
        "watch_jitter_s": 2.5,
        "glass_enabled": True,
        "glass_opacity": 34,
        "glass_blur": 2,
        "glass_scrim": 18,
    }


def _empty_store() -> Dict[str, Any]:
    return {
        "schema": 1,
        "settings": default_settings(),
        "profiles": {},
        "ledger": {},
    }


class StateStore:
    """管理本地 JSON 持久化：用户偏好、设备坐标档案与每日执行账本。"""

    def __init__(self, path: Optional[str] = None):
        self.path = path or os.path.join(app_data_dir(), "state.json")
        self.data: Dict[str, Any] = _empty_store()
        self.load()

    def load(self) -> None:
        if not os.path.isfile(self.path):
            self.data = _empty_store()
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("invalid store root")
            merged = _empty_store()
            merged["settings"].update(raw.get("settings") or {})
            merged["profiles"] = dict(raw.get("profiles") or {})
            merged["ledger"] = dict(raw.get("ledger") or {})
            self.data = merged
        except Exception:
            self.data = _empty_store()

    def save(self) -> None:
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ------------------------------------------------------------------ settings
    @property
    def settings(self) -> Dict[str, Any]:
        return self.data["settings"]

    def update_settings(self, **kwargs: Any) -> None:
        self.data["settings"].update(kwargs)
        self.save()

    # ------------------------------------------------------------------ device hardware profiles
    @staticmethod
    def profile_key(hw_serial: str, width: int, height: int) -> str:
        return f"{hw_serial}@{width}x{height}"

    def get_profile(self, hw_serial: str, width: int, height: int) -> Optional[Dict[str, Any]]:
        key = self.profile_key(hw_serial, width, height)
        prof = self.data["profiles"].get(key)
        return dict(prof) if isinstance(prof, dict) else None

    def find_any_wifi_hint(self, hw_serial: str) -> Tuple[str, int]:
        """查找同硬件设备最近一次记住的无线 IP 与端口。"""
        prefix = f"{hw_serial}@"
        best_ts = ""
        best_ip, best_port = "", 0
        for k, prof in self.data["profiles"].items():
            if not k.startswith(prefix) or not isinstance(prof, dict):
                continue
            ts = str(prof.get("updated_at") or "")
            ip = str(prof.get("wifi_ip") or "")
            port = int(prof.get("wifi_port") or 0)
            if ip and ts >= best_ts:
                best_ts = ts
                best_ip, best_port = ip, port
        return best_ip, best_port

    def is_profile_ready(
        self,
        hw_serial: str,
        width: int,
        height: int,
        version_code: str,
    ) -> Tuple[bool, str]:
        """判断当前设备是否可直接免开局截图盲跑。返回 (是否命中, 原因)。"""
        prof = self.get_profile(hw_serial, width, height)
        if not prof:
            return False, "首次识别此设备或当前屏幕方向"
        if not prof.get("cta_box") and not prof.get("cta_xy"):
            return False, "尚未建立点击档案"
        saved_ver = str(prof.get("version_code") or "")
        if version_code and saved_ver and saved_ver != version_code:
            return False, f"外星仔版本已变更 ({saved_ver} → {version_code})，需重新标定"
        return True, "命中设备硬件档案与版本号"

    def save_profile(
        self,
        hw_serial: str,
        width: int,
        height: int,
        *,
        model: str = "",
        android_release: str = "",
        version_code: str = "",
        dump_supported: Optional[bool] = None,
        cta_xy: Optional[Tuple[int, int]] = None,
        cta_box: Optional[List[int]] = None,
        targets: Optional[Dict[str, int]] = None,
        wifi_ip: str = "",
        wifi_port: int = 0,
    ) -> Dict[str, Any]:
        key = self.profile_key(hw_serial, width, height)
        prof = dict(self.data["profiles"].get(key) or {})
        prof["hw_serial"] = hw_serial
        prof["size"] = f"{width}x{height}"
        if model:
            prof["model"] = model
        if android_release:
            prof["android_release"] = android_release
        if version_code:
            prof["version_code"] = version_code
        if dump_supported is not None:
            prof["dump_supported"] = bool(dump_supported)
        if cta_xy is not None:
            prof["cta_xy"] = [int(cta_xy[0]), int(cta_xy[1])]
        if cta_box is not None and len(cta_box) == 4:
            prof["cta_box"] = [int(v) for v in cta_box]
        if targets:
            prof["targets"] = {k: int(targets[k]) for k in PHASE_NAMES if k in targets}
        if wifi_ip:
            prof["wifi_ip"] = wifi_ip
        if wifi_port:
            prof["wifi_port"] = int(wifi_port)
        prof["updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.data["profiles"][key] = prof
        self.save()
        return prof

    def invalidate_cta(self, hw_serial: str, width: int, height: int) -> None:
        key = self.profile_key(hw_serial, width, height)
        prof = self.data["profiles"].get(key)
        if isinstance(prof, dict):
            prof.pop("cta_xy", None)
            prof.pop("cta_box", None)
            self.save()

    # ------------------------------------------------------------------ today's local ledger
    def get_today_ledger(self, hw_serial: str, date_str: Optional[str] = None) -> Dict[str, Any]:
        d = date_str or today_str()
        entry = self.data["ledger"].get(hw_serial)
        if not isinstance(entry, dict) or entry.get("date") != d:
            return {
                "date": d,
                "all_done": False,
                "prog": {},
                "done_rounds_today": 0,
                "updated_at": "",
            }
        return dict(entry)

    def update_today_ledger(
        self,
        hw_serial: str,
        *,
        all_done: Optional[bool] = None,
        prog: Optional[Dict[str, Any]] = None,
        add_rounds: int = 0,
        date_str: Optional[str] = None,
    ) -> Dict[str, Any]:
        d = date_str or today_str()
        entry = self.get_today_ledger(hw_serial, date_str=d)
        if all_done is not None:
            entry["all_done"] = bool(all_done)
        if prog is not None:
            entry["prog"] = prog
        if add_rounds:
            entry["done_rounds_today"] = max(0, int(entry.get("done_rounds_today", 0)) + int(add_rounds))
        entry["updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.data["ledger"][hw_serial] = entry
        self.save()
        return entry

    def clear_today_ledger(self, hw_serial: str) -> None:
        if hw_serial in self.data["ledger"]:
            self.data["ledger"].pop(hw_serial, None)
            self.save()

    @staticmethod
    def estimate_current_stage_from_ledger(
        ledger: Dict[str, Any],
        targets: Optional[Dict[str, int]] = None,
    ) -> Tuple[str, int]:
        """估算当前所处阶段名称与该阶段剩余条数（用于半自动单阶段停顿）。"""
        t_map = dict(DEFAULT_STAGE_TARGETS)
        if targets:
            t_map.update(targets)
        if ledger.get("all_done"):
            return "", 0
        prog = ledger.get("prog") or {}
        if prog:
            for n in PHASE_NAMES:
                info = prog.get(n)
                if not info or info.get("done"):
                    continue
                tot = int(info.get("total") or t_map.get(n, 0))
                if info.get("cur") is not None:
                    rem = max(0, tot - int(info["cur"]))
                    if rem > 0:
                        return n, rem
                    continue
                if info.get("locked"):
                    return n, max(1, tot)
                return n, max(1, tot)
        done_today = int(ledger.get("done_rounds_today") or 0)
        consumed = 0
        for n in PHASE_NAMES:
            tot = int(t_map.get(n, 0))
            if tot <= 0:
                continue
            if done_today < consumed + tot:
                return n, (consumed + tot) - done_today
            consumed += tot
        return "", 0

    @staticmethod
    def estimate_remaining_from_ledger(
        ledger: Dict[str, Any],
        targets: Optional[Dict[str, int]] = None,
    ) -> int:
        """结合今日账本估算今天还剩几条（若无精确进度则按总额扣除今日已跑条数）。"""
        t_map = dict(DEFAULT_STAGE_TARGETS)
        if targets:
            t_map.update(targets)
        if ledger.get("all_done"):
            return 0
        prog = ledger.get("prog") or {}
        if prog:
            total_rem = 0
            readable = True
            for n in PHASE_NAMES:
                info = prog.get(n)
                if not info:
                    readable = False
                    break
                if info.get("done"):
                    continue
                tot = int(info.get("total") or t_map.get(n, 0))
                if info.get("cur") is not None:
                    total_rem += max(0, tot - int(info["cur"]))
                elif info.get("locked"):
                    total_rem += tot
                else:
                    readable = False
                    break
            if readable:
                return total_rem
        total_day = sum(int(t_map.get(n, 0)) for n in PHASE_NAMES)
        done_today = int(ledger.get("done_rounds_today") or 0)
        return max(1, total_day - done_today)
