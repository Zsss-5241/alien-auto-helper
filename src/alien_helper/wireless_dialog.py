# -*- coding: utf-8 -*-
"""无线调试配对弹窗（统一 DesignTokens、无障碍焦点环与矢量图标）。"""

import threading
import tkinter as tk
from tkinter import messagebox
from typing import Callable, Optional

from .adb_client import AdbClient
from .dpi import px, scale_layout_metrics
from .ui_widgets import DesignTokens as T, LinearButton, enable_dark_titlebar


class WirelessPairDialog(tk.Toplevel):
    """极简高对比无线调试配对浮窗。"""

    def __init__(self, master: tk.Misc, adb: AdbClient, on_connected: Optional[Callable[[str], None]] = None):
        super().__init__(master)
        self.adb = adb
        self.on_connected = on_connected
        self.title("无线调试配对")
        self.configure(bg=T.CANVAS)
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()

        self.update_idletasks()
        # 映射后再挂深色标题栏，避免未创建 HWND 时属性设置失败导致标题栏发白
        enable_dark_titlebar(self)
        w, h = px(520), px(390)
        x = master.winfo_rootx() + max(0, (master.winfo_width() - w) // 2)
        y = master.winfo_rooty() + max(0, (master.winfo_height() - h) // 2)
        self.geometry(f"{w}x{h}+{x}+{y}")

        card = tk.Frame(self, bg=T.SURFACE, highlightthickness=1, highlightbackground=T.BORDER)
        card.pack(fill="both", expand=True, padx=16, pady=16)

        tk.Label(card, text="无线调试配对", bg=T.SURFACE, fg=T.TEXT_PRIMARY,
                 font=T.font(12, bold=True), anchor="w").pack(fill="x", padx=18, pady=(16, 4))
        tk.Label(
            card,
            text="在设备「开发者选项 → 无线调试 → 使用配对码配对设备」中查看 6 位配对码，端口默认自动发现。",
            bg=T.SURFACE, fg=T.TEXT_MUTED, font=T.font(8), anchor="w", wraplength=px(445), justify="left",
        ).pack(fill="x", padx=18, pady=(0, 12))

        form = tk.Frame(card, bg=T.SURFACE)
        form.pack(fill="x", padx=18)

        self.var_code = tk.StringVar()
        self.var_pair = tk.StringVar()
        self.var_conn = tk.StringVar()

        entries = []
        for row_idx, (label, var, width) in enumerate([
            ("6 位配对码 *", self.var_code, 16),
            ("配对地址 IP:端口（留空自动发现）", self.var_pair, 32),
            ("连接地址 IP:端口（留空自动发现）", self.var_conn, 32),
        ]):
            tk.Label(form, text=label, bg=T.SURFACE, fg=T.TEXT_SECONDARY,
                     font=T.font(8)).grid(row=row_idx * 2, column=0, sticky="w", pady=(4, 2))
            ent = tk.Entry(
                form, textvariable=var, width=width, font=T.font(10, mono=True),
                bg=T.WELL, fg=T.TEXT_PRIMARY, insertbackground=T.TEXT_PRIMARY, relief="flat",
                highlightthickness=1, highlightbackground=T.BORDER_STRONG, highlightcolor=T.FOCUS_RING,
            )
            ent.grid(row=row_idx * 2 + 1, column=0, sticky="w", pady=(0, 6), ipady=4)
            entries.append(ent)

        if entries:
            entries[0].focus_set()

        self.lbl_status = tk.Label(card, text="", bg=T.SURFACE, fg=T.TEXT_MUTED,
                                   font=T.font(8), anchor="w", wraplength=px(445), justify="left")
        self.lbl_status.pack(fill="x", padx=18, pady=(6, 0))

        bar = tk.Frame(card, bg=T.SURFACE)
        bar.pack(side="bottom", fill="x", padx=18, pady=16)

        self.btn_pair = LinearButton(
            bar, "配对并连接", self._start, variant="primary", icon="wifi", padx=14, pady=6, bold=True
        )
        self.btn_pair.pack(side="left")

        LinearButton(
            bar, "扫描 mDNS 连接", self._quick_connect, variant="ghost", icon="refresh", padx=12, pady=6
        ).pack(side="left", padx=(8, 0))
        LinearButton(bar, "关闭", self.destroy, variant="ghost", padx=12, pady=6).pack(side="right")

        scale_layout_metrics(self)
        self.bind("<Escape>", lambda _e: self.destroy())

    def _set_status(self, text: str, ok: bool = False) -> None:
        color = T.OK if ok else (T.ERR_TEXT if "失败" in text or "未扫到" in text else T.TEXT_SECONDARY)
        self.lbl_status.configure(text=text, fg=color)

    def _quick_connect(self) -> None:
        self.btn_pair.set_enabled(False)
        self._set_status("正在扫描局域网 mDNS 无线调试服务…")

        def work():
            conn = self.var_conn.get().strip() or self.adb.mdns_services().get("connect", "")
            if not conn:
                self.after(0, lambda: (self.btn_pair.set_enabled(True),
                                       self._set_status("未扫到连接端口（若尚未配对，请填写配对码后重试）")))
                return
            ok, msg = self.adb.connect_wireless(conn, timeout=8.0)
            devs = self.adb.list_online_devices() if ok else []
            if ok and devs:
                self.after(0, lambda: self._finish_ok(devs[0], f"已无线连上 {conn}"))
            else:
                self.after(0, lambda: (self.btn_pair.set_enabled(True),
                                       self._set_status(f"连接失败：{msg}")))

        threading.Thread(target=work, daemon=True).start()

    def _start(self) -> None:
        code = self.var_code.get().strip()
        if not code:
            messagebox.showwarning("无线配对", "请先输入设备上显示的 6 位配对码。")
            return
        self.btn_pair.set_enabled(False)
        self._set_status("正在执行无线配对…")

        def work():
            pair_addr = self.var_pair.get().strip()
            conn_addr = self.var_conn.get().strip()
            if not pair_addr or not conn_addr:
                found = self.adb.mdns_services()
                pair_addr = pair_addr or found.get("pair", "")
                conn_addr = conn_addr or found.get("connect", "")
            if not pair_addr:
                self.after(0, lambda: (self.btn_pair.set_enabled(True),
                                       self._set_status("配对失败：未发现配对端口，请手动填写设备弹窗显示的 IP:端口")))
                return
            ok, out = self.adb.pair_wireless(pair_addr, code)
            if not ok:
                self.after(0, lambda: (self.btn_pair.set_enabled(True),
                                       self._set_status(f"配对失败：{out}")))
                return
            if not conn_addr:
                conn_addr = self.adb.mdns_services().get("connect", "")
            if not conn_addr:
                self.after(0, lambda: (self.btn_pair.set_enabled(True),
                                       self._set_status("配对成功，但未发现连接端口，请填写连接地址后再点连接")))
                return
            ok2, msg2 = self.adb.connect_wireless(conn_addr, timeout=8.0)
            devs = self.adb.list_online_devices() if ok2 else []
            if ok2 and devs:
                self.after(0, lambda: self._finish_ok(devs[0], f"配对并连接成功：{conn_addr}"))
            else:
                self.after(0, lambda: (self.btn_pair.set_enabled(True),
                                       self._set_status(f"连接失败：{msg2}")))

        threading.Thread(target=work, daemon=True).start()

    def _finish_ok(self, serial: str, msg: str) -> None:
        self._set_status(msg, ok=True)
        if self.on_connected:
            self.on_connected(serial)
        self.after(700, self.destroy)
