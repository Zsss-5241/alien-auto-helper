# -*- coding: utf-8 -*-
"""外星仔全自动助手 —— 桌面控制台与开机静默系统托盘。

采用两栏式桌面工作台结构（左侧控制与策略配置，右侧实时三阶段进度账本与终端日志），
统一遵循 DesignTokens 对比度、矢量图标与全键盘无障碍交互规范。
"""

import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox
from typing import Any, Dict, Optional, Tuple

from PIL import Image, ImageTk

from . import APP_NAME, APP_VERSION
from .adb_client import AdbClient, pick_preferred_serial
from .constants import DEFAULT_STAGE_TARGETS, PHASE_NAMES, app_data_dir, resource_root
from .dpi import enable_dpi_awareness, init_ui_scale, px, scale_layout_metrics
from .engine import AutomationEngine, ConnectedContext, RunResult, run_env_selftest
from .ocr_winrt import draw_cta_crosshair, format_progress_summary
from .profiles import StateStore
from .startup import is_startup_enabled, set_startup_enabled
from .tray import TrayController
from .ui_widgets import (
    DesignTokens as T,
    LinearButton,
    LinearSegmented,
    LinearToggle,
    enable_dark_titlebar,
    get_vector_icon,
)
from .wireless_dialog import WirelessPairDialog


def _install_crash_log() -> None:
    def hook(exc_type, exc, tb):
        import traceback
        try:
            path = os.path.join(app_data_dir(), "_error.txt")
            with open(path, "w", encoding="utf-8") as f:
                f.write("".join(traceback.format_exception(exc_type, exc, tb)))
        except Exception:
            pass

    sys.excepthook = hook
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


class ShotPreviewWindow(tk.Toplevel):
    """按需查看最近一次内存截图与按钮标定框。"""

    def __init__(self, master: tk.Misc, png_bytes: bytes, cta_xy: Optional[Tuple[int, int]]):
        super().__init__(master)
        self.title("最近一次截屏预览")
        self.configure(bg=T.CANVAS)
        enable_dark_titlebar(self)

        img = draw_cta_crosshair(png_bytes, cta_xy)

        max_h = px(680)
        scale = min(1.0, max_h / img.height)
        disp = img.resize(
            (max(1, int(img.width * scale)), max(1, int(img.height * scale))),
            Image.Resampling.LANCZOS,
        )
        self._photo = ImageTk.PhotoImage(disp)
        # 深色模式下使用中性微白描边区分截图边缘（better-ui/surfaces.md）
        frame = tk.Frame(self, bg=T.CANVAS, highlightthickness=1, highlightbackground="#2E323D")
        frame.pack(padx=14, pady=14)
        tk.Label(frame, image=self._photo, bg=T.CANVAS).pack()
        scale_layout_metrics(self)
        self.resizable(False, False)
        self.bind("<Escape>", lambda _e: self.destroy())


class HelperApp(tk.Tk):
    """两栏式桌面工作台主窗体与后台托盘调度器。"""

    def __init__(self, autorun: bool = False):
        super().__init__()
        # 必须先锁定 DPI 缩放（影响 tk scaling 与后续所有位图度量），再构建界面
        self.ui_scale = init_ui_scale(self)
        self.autorun = bool(autorun)
        self.store = StateStore()
        self.adb = AdbClient()
        self.ui_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.ctx: Optional[ConnectedContext] = None
        self.last_png: bytes = b""
        self.last_cta: Optional[Tuple[int, int]] = None
        self.worker: Optional[threading.Thread] = None
        self.stop_evt = threading.Event()
        self._auto_exit_job: Optional[str] = None
        self._pump_job: Optional[str] = None
        self.tray: Optional[TrayController] = None
        self._user_opened_from_tray = False
        self._header_logo: Optional[ImageTk.PhotoImage] = None
        self._startup_want_state: bool = is_startup_enabled()
        self._startup_sync_lock = threading.Lock()
        self._startup_sync_thread: Optional[threading.Thread] = None
        self._stage_bars: Dict[str, Dict[str, Any]] = {}

        self.engine = AutomationEngine(
            self.adb,
            self.store,
            log_cb=self._q_log,
            progress_cb=self._q_progress,
            shot_cb=self._q_shot,
        )

        self.title(f"{APP_NAME} v{APP_VERSION}")
        self.configure(bg=T.CANVAS)
        # 窗口尺寸同样按 DPI 放大，保证字号与版面比例维持在 100% 缩放时的视觉关系
        self.geometry(f"{px(980)}x{px(690)}")
        self.minsize(px(920), px(660))
        self._apply_window_icon()
        enable_dark_titlebar(self)
        self.protocol("WM_DELETE_WINDOW", self._on_window_close)

        self._build_ui()
        scale_layout_metrics(self)
        self._load_settings_into_ui()

        self.tray = TrayController(
            on_show=lambda: self.ui_queue.put(("show_window", None)),
            on_stop=lambda: self.ui_queue.put(("stop_task", None)),
            on_exit=lambda: self.ui_queue.put(("quit_app", None)),
        )
        self.tray.start()

        self._pump_job = self.after(80, self._pump_queue)

        if self.autorun:
            self.withdraw()
            self.tray.set_tooltip("开机静默全自动运行中")
            self.after(200, lambda: self._start_run(autorun_flow=True))
        else:
            self.after(120, self.refresh_device)

    def _apply_window_icon(self) -> None:
        ico = os.path.join(resource_root(), "assets", "app.ico")
        if os.path.isfile(ico):
            try:
                self.iconbitmap(ico)
            except Exception:
                pass
        png = os.path.join(resource_root(), "assets", "tray.png")
        if os.path.isfile(png):
            try:
                im = Image.open(png).convert("RGBA").resize((px(22), px(22)), Image.Resampling.LANCZOS)
                self._header_logo = ImageTk.PhotoImage(im)
            except Exception:
                pass

    # ------------------------------------------------------------------ App Shell Layout
    def _build_ui(self) -> None:
        # 1. 顶部应用工具栏（全宽，底部分割线）
        toolbar = tk.Frame(self, bg=T.SURFACE, height=50)
        toolbar.pack(fill="x", side="top")
        toolbar.pack_propagate(False)

        tb_inner = tk.Frame(toolbar, bg=T.SURFACE)
        tb_inner.pack(fill="both", expand=True, padx=16)

        brand = tk.Frame(tb_inner, bg=T.SURFACE)
        brand.pack(side="left", pady=8)
        if self._header_logo is not None:
            tk.Label(brand, image=self._header_logo, bg=T.SURFACE).pack(side="left", padx=(0, 8))
        tk.Label(brand, text=APP_NAME, bg=T.SURFACE, fg=T.TEXT_PRIMARY, font=T.font(12, bold=True)).pack(side="left")
        tk.Label(
            brand, text=f"v{APP_VERSION}", bg=T.SURFACE_ELEVATED, fg=T.TEXT_SECONDARY,
            font=T.font(8, mono=True), padx=7, pady=2, highlightthickness=1, highlightbackground=T.BORDER,
        ).pack(side="left", padx=(8, 0))

        # 工具栏操作按钮组
        tb_actions = tk.Frame(tb_inner, bg=T.SURFACE)
        tb_actions.pack(side="right", pady=8)
        LinearButton(tb_actions, "缩入托盘", self.hide_to_tray, icon="tray", padx=10, pady=5).pack(side="right", padx=(6, 0))
        self.btn_shot_preview = LinearButton(tb_actions, "查看截屏", self._open_last_shot, icon="image", padx=10, pady=5)
        self.btn_shot_preview.set_enabled(False)
        self.btn_shot_preview.pack(side="right", padx=(6, 0))
        LinearButton(tb_actions, "配对无线", self._open_wireless, icon="wifi", padx=10, pady=5).pack(side="right", padx=(6, 0))
        LinearButton(tb_actions, "刷新设备", self.refresh_device, icon="refresh", padx=10, pady=5).pack(side="right", padx=(10, 0))

        # 顶栏设备状态胶囊
        self.dev_badge = tk.Frame(tb_inner, bg=T.WELL, highlightthickness=1, highlightbackground=T.BORDER)
        self.dev_badge.pack(side="right", pady=9)
        self.lbl_dev_icon = tk.Label(self.dev_badge, bg=T.WELL, image=get_vector_icon("device", T.WARN, 14))
        self.lbl_dev_icon.pack(side="left", padx=(8, 5), pady=4)
        self.lbl_conn = tk.Label(
            self.dev_badge, text="正在扫描设备", bg=T.WELL, fg=T.TEXT_SECONDARY,
            font=T.font(8, bold=True), padx=4,
        )
        self.lbl_conn.pack(side="left", padx=(0, 8), pady=4)

        tk.Frame(self, bg=T.BORDER, height=1).pack(fill="x", side="top")

        # 2. 两栏主工作台（左右对称留白 16px，严禁卡套卡）
        workspace = tk.Frame(self, bg=T.CANVAS)
        workspace.pack(fill="both", expand=True, padx=16, pady=14)
        workspace.columnconfigure(0, weight=47, uniform="col")
        workspace.columnconfigure(1, weight=53, uniform="col")
        workspace.rowconfigure(0, weight=1)

        left_col = tk.Frame(workspace, bg=T.CANVAS)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        right_col = tk.Frame(workspace, bg=T.CANVAS)
        right_col.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        self._build_left_column(left_col)
        self._build_right_column(right_col)

    def _build_left_column(self, parent: tk.Frame) -> None:
        # 区域 A：运行模式卡片（并排对比 4 步工作流程）
        head_m = tk.Frame(parent, bg=T.CANVAS)
        head_m.pack(fill="x", pady=(0, 6))
        tk.Label(head_m, text="工作模式", bg=T.CANVAS, fg=T.TEXT_PRIMARY, font=T.font(10, bold=True)).pack(side="left")
        self.lbl_mode_hint = tk.Label(head_m, text="", bg=T.CANVAS, fg=T.TEXT_MUTED, font=T.font(8))
        self.lbl_mode_hint.pack(side="right")

        self.var_run_mode = tk.StringVar(value="manual")
        mode_grid = tk.Frame(parent, bg=T.CANVAS)
        mode_grid.pack(fill="x", pady=(0, 12))
        mode_grid.columnconfigure(0, weight=1, uniform="mc")
        mode_grid.columnconfigure(1, weight=1, uniform="mc")

        self.card_auto = self._build_mode_card(
            mode_grid,
            col=0,
            mode_val="auto",
            title="全自动模式",
            badge="无人值守",
            steps=[
                ("01", "自动连接并解锁无密码锁屏"),
                ("02", "静音调暗并按档案免开局截图"),
                ("03", "自动连续运行全部三个阶段"),
                ("04", "末尾验账后锁回设备并关闭"),
            ],
        )
        self.card_manual = self._build_mode_card(
            mode_grid,
            col=1,
            mode_val="manual",
            title="半自动模式",
            badge="每阶段手点",
            steps=[
                ("01", "自选范围并手动点击开始运行"),
                ("02", "每阶段完成后暂停等手动继续"),
                ("03", "跑完保留界面方便看进度日志"),
                ("04", "选三阶段并开自启即转全自动"),
            ],
        )

        # 区域 B 底部：主 CTA 操作组（先于主参数区以 side="bottom" 固定，确保永远不被裁剪）
        cta_bar = tk.Frame(parent, bg=T.CANVAS)
        cta_bar.pack(side="bottom", fill="x", pady=(10, 0))
        self.btn_start = LinearButton(
            cta_bar, "开始运行", self._on_click_start_stop,
            variant="primary", icon="play", padx=18, pady=9, font_size=10, bold=True,
        )
        self.btn_start.pack(side="left", fill="x", expand=True)

        self.btn_scan = LinearButton(
            cta_bar, "重新建档", self._on_click_force_scan,
            variant="ghost", icon="scan", padx=14, pady=9, font_size=9,
        )
        self.btn_scan.pack(side="left", padx=(8, 0))

        # 区域 B：执行参数与开关面板（单一 SURFACE 层）
        panel_opt = tk.Frame(parent, bg=T.SURFACE, highlightthickness=1, highlightbackground=T.BORDER)
        panel_opt.pack(fill="both", expand=True)

        # 执行范围与数值控制
        sec_scope = tk.Frame(panel_opt, bg=T.SURFACE)
        sec_scope.pack(fill="x", padx=14, pady=(10, 8))
        tk.Label(sec_scope, text="执行范围与单条等待", bg=T.SURFACE, fg=T.TEXT_SECONDARY, font=T.font(8, bold=True)).pack(
            anchor="w", pady=(0, 6)
        )

        self.var_scope = tk.StringVar(value="stage")
        self.var_round_cap = tk.StringVar(value="9")
        self.var_seconds = tk.StringVar(value="25")

        self.seg_scope = LinearSegmented(
            sec_scope,
            self.var_scope,
            [("all", "自动连跑三阶段"), ("stage", "仅跑当前阶段"), ("custom", "指定轮数")],
            command=self._on_setting_changed,
        )
        self.seg_scope.pack(anchor="w")

        stepper_row = tk.Frame(sec_scope, bg=T.SURFACE)
        stepper_row.pack(fill="x", pady=(8, 0))
        tk.Label(stepper_row, text="轮数上限", bg=T.SURFACE, fg=T.TEXT_MUTED, font=T.font(8)).pack(side="left")
        self.round_stepper = self._stepper(stepper_row, self.var_round_cap, 1, 50, suffix="轮")
        self.round_stepper["frame"].pack(side="left", padx=(6, 16))

        tk.Label(stepper_row, text="等待时长", bg=T.SURFACE, fg=T.TEXT_MUTED, font=T.font(8)).pack(side="left")
        self.sec_stepper = self._stepper(stepper_row, self.var_seconds, 18, 45, suffix="秒")
        self.sec_stepper["frame"].pack(side="left", padx=(6, 0))

        tk.Frame(panel_opt, bg=T.BORDER, height=1).pack(fill="x", padx=14, pady=(2, 6))

        # 5 项精简必需开关（克制紧凑行高，保证所有说明与控件宽松留白）
        self.var_unlock = tk.BooleanVar()
        self.var_quiet = tk.BooleanVar()
        self.var_sleep = tk.BooleanVar()
        self.var_auto_exit = tk.BooleanVar()
        self.var_startup = tk.BooleanVar(value=is_startup_enabled())

        toggles = [
            ("自动亮屏并划开无密码锁屏", self.var_unlock, self._on_setting_changed),
            ("运行中静音调暗，结束后还原", self.var_quiet, self._on_setting_changed),
            ("全部领完自动息屏锁回设备", self.var_sleep, self._on_setting_changed),
            ("跑完后自动关闭本程序", self.var_auto_exit, self._on_setting_changed),
            ("Windows 开机自启（托盘静默运行）", self.var_startup, self._on_toggle_startup),
        ]
        for label_txt, var, cmd in toggles:
            row = tk.Frame(panel_opt, bg=T.SURFACE)
            row.pack(fill="x", padx=14, pady=5)
            tk.Label(row, text=label_txt, bg=T.SURFACE, fg=T.TEXT_PRIMARY, font=T.font(9), anchor="w").pack(
                side="left", fill="x", expand=True
            )
            LinearToggle(row, var, command=cmd, bg=T.SURFACE).pack(side="right", padx=(8, 0))

        tk.Label(
            panel_opt,
            text="在半自动下选回「自动连跑三阶段」并开启下方全部自动化开关与开机自启，即转为全自动。",
            bg=T.SURFACE,
            fg=T.TEXT_MUTED,
            font=T.font(8),
            anchor="w",
            justify="left",
            wraplength=px(400),
        ).pack(side="bottom", fill="x", padx=14, pady=(2, 10))

    def _build_right_column(self, parent: tk.Frame) -> None:
        # 区域 C：核心签名面板 — 今日三阶段任务进度与硬件档案
        ledger_panel = tk.Frame(parent, bg=T.SURFACE, highlightthickness=1, highlightbackground=T.BORDER)
        ledger_panel.pack(fill="x", pady=(0, 12))

        l_head = tk.Frame(ledger_panel, bg=T.SURFACE)
        l_head.pack(fill="x", padx=14, pady=(12, 10))
        tk.Label(l_head, text="今日任务进度", bg=T.SURFACE, fg=T.TEXT_PRIMARY, font=T.font(10, bold=True)).pack(side="left")

        self.lbl_ledger_date = tk.Label(
            l_head, text="尚未运行", bg=T.SURFACE, fg=T.TEXT_MUTED, font=T.font(8, mono=True)
        )
        self.lbl_ledger_date.pack(side="left", padx=(10, 0))

        LinearButton(l_head, "重置账本", self._reset_today_ledger, padx=10, pady=3, font_size=8).pack(side="right")

        # 3 个阶段进度条列表（表格对齐式数字）
        stages_box = tk.Frame(ledger_panel, bg=T.SURFACE)
        stages_box.pack(fill="x", padx=14, pady=(0, 10))

        for name in PHASE_NAMES:
            default_tot = DEFAULT_STAGE_TARGETS.get(name, 9)
            row = tk.Frame(stages_box, bg=T.SURFACE)
            row.pack(fill="x", pady=5)

            lbl_name = tk.Label(row, text=name, bg=T.SURFACE, fg=T.TEXT_PRIMARY, font=T.font(9, bold=True), width=7, anchor="w")
            lbl_name.pack(side="left")

            # 先固定右侧等宽计数列，再让中间进度条填充剩余空间（防止 Canvas 挤占计数标签）
            lbl_count = tk.Label(
                row,
                text=f"0 / {default_tot}",
                bg=T.SURFACE,
                fg=T.TEXT_SECONDARY,
                font=T.font(9, mono=True),
                width=8,
                anchor="e",
            )
            lbl_count.pack(side="right")

            bar_track = tk.Canvas(row, width=120, height=7, bg=T.WELL, highlightthickness=1, highlightbackground=T.BORDER, bd=0)
            bar_track.pack(side="left", fill="x", expand=True, padx=(8, 12))

            entry = {"canvas": bar_track, "count": lbl_count, "ratio": 0.0, "color": T.ACCENT}
            bar_track.bind("<Configure>", lambda _e, n=name: self._draw_stage_bar(n))
            self._stage_bars[name] = entry

        tk.Frame(ledger_panel, bg=T.BORDER, height=1).pack(fill="x", padx=14)

        # 硬件档案指纹摘要行
        prof_row = tk.Frame(ledger_panel, bg=T.SURFACE)
        prof_row.pack(fill="x", padx=14, pady=(8, 10))
        self.lbl_profile_icon = tk.Label(prof_row, bg=T.SURFACE, image=get_vector_icon("scan", T.TEXT_MUTED, 14))
        self.lbl_profile_icon.pack(side="left", padx=(0, 6))
        self.lbl_profile = tk.Label(
            prof_row,
            text="等待设备连接以检查硬件档案（老设备自动免开局截图）",
            bg=T.SURFACE,
            fg=T.TEXT_SECONDARY,
            font=T.font(8),
            anchor="w",
        )
        self.lbl_profile.pack(side="left", fill="x", expand=True)

        # 区域 D：实时状态与终端日志流
        term_panel = tk.Frame(parent, bg=T.SURFACE, highlightthickness=1, highlightbackground=T.BORDER)
        term_panel.pack(fill="both", expand=True)

        t_head = tk.Frame(term_panel, bg=T.SURFACE)
        t_head.pack(fill="x", padx=14, pady=(10, 6))
        tk.Label(t_head, text="执行状态与日志", bg=T.SURFACE, fg=T.TEXT_PRIMARY, font=T.font(9, bold=True)).pack(side="left")
        self.lbl_prog_pct = tk.Label(t_head, text="0%", bg=T.SURFACE, fg=T.TEXT_MUTED, font=T.font(8, bold=True, mono=True))
        self.lbl_prog_pct.pack(side="right")
        self.lbl_prog = tk.Label(t_head, text="待机中", bg=T.SURFACE, fg=T.TEXT_SECONDARY, font=T.font(8))
        self.lbl_prog.pack(side="right", padx=(0, 8))

        self.prog_canvas = tk.Canvas(term_panel, height=4, bg=T.WELL, highlightthickness=0, bd=0)
        self.prog_canvas.pack(fill="x", padx=14, pady=(0, 8))
        self._prog_pct = 0.0
        self.prog_canvas.bind("<Configure>", lambda _e: self._draw_progress())

        # 日志终端区（用留白边距区分，不再做额外嵌套细线边框）
        self.txt_log = tk.Text(
            term_panel,
            bg=T.WELL,
            fg=T.TEXT_SECONDARY,
            insertbackground=T.TEXT_PRIMARY,
            font=T.font(9, mono=True),
            relief="flat",
            bd=0,
            wrap="word",
            state="disabled",
            padx=12,
            pady=10,
        )
        self.txt_log.pack(fill="both", expand=True, padx=14, pady=(0, 14))

    def _build_mode_card(
        self,
        parent: tk.Misc,
        *,
        col: int,
        mode_val: str,
        title: str,
        badge: str,
        steps: list,
    ) -> Dict[str, Any]:
        padx = (0, 5) if col == 0 else (5, 0)
        frame = tk.Frame(
            parent,
            bg=T.SURFACE,
            highlightthickness=1,
            highlightbackground=T.BORDER,
            highlightcolor=T.FOCUS_RING,
            cursor="hand2",
            takefocus=1,
        )
        frame.grid(row=0, column=col, sticky="nsew", padx=padx)

        head = tk.Frame(frame, bg=T.SURFACE, cursor="hand2")
        head.pack(fill="x", padx=10, pady=(10, 6))

        lbl_icon = tk.Label(head, bg=T.SURFACE, cursor="hand2")
        lbl_icon.pack(side="left", padx=(0, 6))
        lbl_title = tk.Label(head, text=title, bg=T.SURFACE, fg=T.TEXT_PRIMARY, font=T.font(9, bold=True), cursor="hand2")
        lbl_title.pack(side="left")
        lbl_badge = tk.Label(
            head, text=badge, bg=T.SURFACE_ELEVATED, fg=T.TEXT_SECONDARY, font=T.font(8),
            padx=6, pady=1, cursor="hand2",
        )
        lbl_badge.pack(side="right")

        step_widgets = []
        body = tk.Frame(frame, bg=T.SURFACE, cursor="hand2")
        body.pack(fill="x", padx=10, pady=(0, 10))
        for num, desc in steps:
            row = tk.Frame(body, bg=T.SURFACE, cursor="hand2")
            row.pack(fill="x", pady=1)
            l_num = tk.Label(
                row, text=num, bg=T.SURFACE, fg=T.ACCENT_TEXT,
                font=T.font(8, bold=True, mono=True), width=3, anchor="w", cursor="hand2",
            )
            l_num.pack(side="left")
            l_desc = tk.Label(
                row, text=desc, bg=T.SURFACE, fg=T.TEXT_SECONDARY,
                font=T.font(8), anchor="w", cursor="hand2",
            )
            l_desc.pack(side="left", fill="x", expand=True)
            step_widgets.append((row, l_num, l_desc))

        targets = [frame, head, lbl_icon, lbl_title, lbl_badge, body] + [w for triple in step_widgets for w in triple]
        for w in targets:
            w.bind("<Button-1>", lambda _e, m=mode_val: self._select_mode(m))
        frame.bind("<Return>", lambda _e, m=mode_val: self._select_mode(m))
        frame.bind("<space>", lambda _e, m=mode_val: self._select_mode(m))
        frame.bind("<FocusIn>", lambda _e, f=frame: f.configure(highlightbackground=T.FOCUS_RING))
        frame.bind("<FocusOut>", lambda _e: self._refresh_mode_visuals())

        return {
            "frame": frame, "head": head, "icon": lbl_icon, "title": lbl_title,
            "badge": lbl_badge, "body": body, "steps": step_widgets,
        }

    def _stepper(
        self,
        parent: tk.Misc,
        var: tk.StringVar,
        min_v: int,
        max_v: int,
        suffix: str = "",
    ) -> Dict[str, Any]:
        frame = tk.Frame(parent, bg=T.WELL, highlightthickness=1, highlightbackground=T.BORDER)
        btn_minus = tk.Label(
            frame, text="−", bg=T.SURFACE_ELEVATED, fg=T.TEXT_SECONDARY,
            font=T.font(9, bold=True), padx=7, pady=2, cursor="hand2", takefocus=1,
        )
        btn_minus.pack(side="left")
        lbl_val = tk.Label(
            frame, textvariable=var, bg=T.WELL, fg=T.TEXT_PRIMARY,
            font=T.font(9, bold=True, mono=True), width=3, anchor="center",
        )
        lbl_val.pack(side="left")
        btn_plus = tk.Label(
            frame, text="+", bg=T.SURFACE_ELEVATED, fg=T.TEXT_SECONDARY,
            font=T.font(9, bold=True), padx=7, pady=2, cursor="hand2", takefocus=1,
        )
        btn_plus.pack(side="left")
        if suffix:
            tk.Label(frame, text=suffix, bg=T.WELL, fg=T.TEXT_MUTED, font=T.font(8), padx=5).pack(side="left")

        state = {"enabled": True}

        def step(delta: int) -> str:
            if not state["enabled"]:
                return "break"
            try:
                cur = int(var.get() or min_v)
            except ValueError:
                cur = min_v
            var.set(str(max(min_v, min(max_v, cur + delta))))
            self._on_setting_changed()
            return "break"

        btn_minus.bind("<Button-1>", lambda _e: step(-1))
        btn_minus.bind("<Return>", lambda _e: step(-1))
        btn_minus.bind("<space>", lambda _e: step(-1))
        btn_plus.bind("<Button-1>", lambda _e: step(1))
        btn_plus.bind("<Return>", lambda _e: step(1))
        btn_plus.bind("<space>", lambda _e: step(1))

        def set_enabled(on: bool) -> None:
            state["enabled"] = bool(on)
            lbl_val.configure(fg=T.TEXT_PRIMARY if on else T.TEXT_MUTED)
            for b in (btn_minus, btn_plus):
                b.configure(
                    fg=T.TEXT_SECONDARY if on else T.TEXT_MUTED,
                    cursor="hand2" if on else "arrow",
                    takefocus=1 if on else 0,
                )

        return {"frame": frame, "set_enabled": set_enabled}

    # ------------------------------------------------------------------ rendering helpers
    def _draw_progress(self) -> None:
        c = self.prog_canvas
        c.delete("all")
        w = max(1, c.winfo_width())
        h = max(2, c.winfo_height())
        fill_w = int(w * max(0.0, min(1.0, self._prog_pct)))
        if fill_w > 0:
            c.create_rectangle(0, 0, fill_w, h, fill=T.ACCENT, outline="")

    def _draw_stage_bar(self, stage_name: str) -> None:
        entry = self._stage_bars.get(stage_name)
        if not entry:
            return
        c: tk.Canvas = entry["canvas"]
        c.delete("all")
        w = max(1, c.winfo_width())
        h = max(2, c.winfo_height())
        fill_w = int(w * max(0.0, min(1.0, float(entry["ratio"]))))
        if fill_w > 0:
            c.create_rectangle(0, 0, fill_w, h, fill=entry["color"], outline="")

    def _render_stage_ledger(self, hw_serial: Optional[str], targets: Optional[Dict[str, int]] = None) -> None:
        t_map = dict(DEFAULT_STAGE_TARGETS)
        if targets:
            t_map.update(targets)

        if not hw_serial:
            self.lbl_ledger_date.configure(text="未连接设备", fg=T.TEXT_MUTED)
            for name in PHASE_NAMES:
                entry = self._stage_bars[name]
                entry["ratio"] = 0.0
                entry["color"] = T.BORDER_STRONG
                entry["count"].configure(text=f"0 / {t_map.get(name, 9)}", fg=T.TEXT_MUTED)
                self._draw_stage_bar(name)
            return

        ledger = self.store.get_today_ledger(hw_serial)
        d_str = ledger.get("date") or ""
        prog = ledger.get("prog") or {}
        if ledger.get("all_done"):
            self.lbl_ledger_date.configure(text=f"{d_str} 全部完成", fg=T.OK)
        elif prog:
            self.lbl_ledger_date.configure(text=f"{d_str} 实时记录", fg=T.ACCENT_TEXT)
        elif ledger.get("done_rounds_today"):
            self.lbl_ledger_date.configure(text=f"{d_str} 已跑 {ledger['done_rounds_today']} 轮", fg=T.ACCENT_TEXT)
        else:
            self.lbl_ledger_date.configure(text=f"{d_str} 尚未运行", fg=T.TEXT_MUTED)

        done_rounds = int(ledger.get("done_rounds_today") or 0)
        rem_rounds = done_rounds
        for name in PHASE_NAMES:
            entry = self._stage_bars[name]
            tot = int((prog.get(name) or {}).get("total") or t_map.get(name, 9))
            info = prog.get(name) or {}

            if ledger.get("all_done") or info.get("done"):
                entry["ratio"] = 1.0
                entry["color"] = T.OK
                entry["count"].configure(text="已完成", fg=T.OK)
            elif info.get("locked"):
                entry["ratio"] = 0.0
                entry["color"] = T.BORDER_STRONG
                entry["count"].configure(text="待解锁", fg=T.TEXT_MUTED)
            elif info.get("cur") is not None:
                cur = int(info["cur"])
                entry["ratio"] = min(1.0, cur / max(1, tot))
                entry["color"] = T.ACCENT
                entry["count"].configure(text=f"{cur} / {tot}", fg=T.TEXT_PRIMARY)
            elif not prog and rem_rounds > 0:
                est_cur = min(tot, rem_rounds)
                rem_rounds = max(0, rem_rounds - est_cur)
                done_est = est_cur >= tot
                entry["ratio"] = min(1.0, est_cur / max(1, tot))
                entry["color"] = T.OK if done_est else T.ACCENT
                entry["count"].configure(text=f"{est_cur} / {tot}", fg=T.OK if done_est else T.TEXT_PRIMARY)
            else:
                entry["ratio"] = 0.0
                entry["color"] = T.BORDER_STRONG
                entry["count"].configure(text=f"0 / {tot}", fg=T.TEXT_SECONDARY)
            self._draw_stage_bar(name)

    # ------------------------------------------------------------------ mode & settings sync
    def _is_full_auto_satisfied(self) -> bool:
        return (
            self.var_scope.get() == "all"
            and bool(self.var_unlock.get())
            and bool(self.var_sleep.get())
            and bool(self.var_auto_exit.get())
            and bool(self.var_startup.get())
        )

    def _refresh_mode_visuals(self) -> None:
        mode = self.var_run_mode.get()
        is_auto = (mode == "auto")

        for key, card in (("auto", self.card_auto), ("manual", self.card_manual)):
            active = (key == mode)
            bg = T.SURFACE_ACTIVE if active else T.SURFACE
            bd = T.BORDER_ACTIVE if active else T.BORDER
            card["frame"].configure(bg=bg, highlightbackground=bd)
            card["head"].configure(bg=bg)
            card["body"].configure(bg=bg)
            icon_photo = get_vector_icon("check" if active else "play", T.ACCENT_TEXT if active else T.TEXT_MUTED, 13)
            card["_icon_photo"] = icon_photo
            card["icon"].configure(bg=bg, image=icon_photo)
            card["title"].configure(bg=bg, fg=T.TEXT_PRIMARY if active else T.TEXT_SECONDARY)
            card["badge"].configure(
                bg=T.ACCENT_SOFT if active else T.SURFACE_ELEVATED,
                fg=T.ACCENT_TEXT if active else T.TEXT_MUTED,
            )
            for row, l_num, l_desc in card["steps"]:
                row.configure(bg=bg)
                l_num.configure(bg=bg, fg=T.ACCENT_TEXT if active else T.TEXT_MUTED)
                l_desc.configure(bg=bg, fg=T.TEXT_SECONDARY if active else T.TEXT_MUTED)

        self.round_stepper["set_enabled"](self.var_scope.get() == "custom")
        if not (self.worker and self.worker.is_alive()):
            if is_auto:
                self.btn_start.set_style(text="开始全自动运行", variant="primary", icon="play")
                self.lbl_mode_hint.configure(text="已启用全自动模式", fg=T.OK)
            else:
                self.btn_start.set_style(text="开始运行", variant="primary", icon="play")
                if bool(self.var_startup.get()):
                    self.lbl_mode_hint.configure(text="已开自启，配齐其余全自动开关即切换", fg=T.WARN)
                else:
                    self.lbl_mode_hint.configure(text="半自动模式（每阶段完成后手点继续）", fg=T.TEXT_MUTED)

    def _sync_startup_async(self, want: bool) -> None:
        """在后台线程同步 Windows 启动快捷方式，避免主线程阻塞。"""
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
                            self.ui_queue.put((
                                "log",
                                f"[自启] 已{'开启' if target else '关闭'} Windows 开机托盘自启。\n",
                            ))
                except Exception as exc:
                    self.ui_queue.put(("startup_sync_err", (is_startup_enabled(), str(exc))))
                    break
                if self._startup_want_state == target:
                    break

        t = threading.Thread(target=worker, daemon=True)
        self._startup_sync_thread = t
        t.start()

    def _select_mode(self, mode: str) -> str:
        self.var_run_mode.set(mode)
        if mode == "auto":
            self.var_scope.set("all")
            self.var_unlock.set(True)
            self.var_quiet.set(True)
            self.var_sleep.set(True)
            self.var_auto_exit.set(True)
            self.var_startup.set(True)
            want_startup = True
        else:
            self.var_scope.set("stage")
            self.var_auto_exit.set(False)
            self.var_startup.set(False)
            want_startup = False

        self._save_ui_settings()
        self._refresh_mode_visuals()
        self._sync_startup_async(want_startup)
        return "break"

    def _on_setting_changed(self) -> None:
        if self._is_full_auto_satisfied():
            self.var_run_mode.set("auto")
        else:
            self.var_run_mode.set("manual")
        self._save_ui_settings()
        self._refresh_mode_visuals()

    def _load_settings_into_ui(self) -> None:
        s = self.store.settings
        startup_on = is_startup_enabled()
        cap = int(s.get("round_cap", 0) or 0)
        scope = str(s.get("scope_mode") or "")
        if scope not in ("all", "stage", "custom"):
            scope = "custom" if cap > 0 else ("all" if (startup_on or s.get("auto_stages")) else "stage")
        if self.autorun:
            scope = "all"

        self.var_scope.set(scope)
        self.var_round_cap.set(str(cap if cap > 0 else 9))
        self.var_seconds.set(str(int(float(s.get("watch_seconds", 25.0)))))

        self.var_unlock.set(bool(s.get("auto_unlock", True)))
        self.var_quiet.set(bool(s.get("quiet_night", True)))
        self.var_sleep.set(bool(s.get("auto_sleep", True)))
        self.var_auto_exit.set(bool(s.get("auto_exit", startup_on)))
        self.var_startup.set(startup_on)

        if self.autorun or self._is_full_auto_satisfied():
            self.var_run_mode.set("auto")
        else:
            self.var_run_mode.set("manual")
        self._refresh_mode_visuals()
        self._render_stage_ledger(None)

    def _save_ui_settings(self) -> None:
        try:
            sec = max(12.0, float(self.var_seconds.get() or 25.0))
        except ValueError:
            sec = 25.0
        try:
            cap = max(1, int(self.var_round_cap.get() or 9))
        except ValueError:
            cap = 9
        scope = self.var_scope.get()
        round_cap = cap if scope == "custom" else 0
        self.store.update_settings(
            run_mode=self.var_run_mode.get(),
            scope_mode=scope,
            round_cap=round_cap,
            auto_stages=(scope == "all"),
            auto_unlock=bool(self.var_unlock.get()),
            quiet_night=bool(self.var_quiet.get()),
            auto_sleep=bool(self.var_sleep.get()),
            auto_exit=bool(self.var_auto_exit.get()),
            watch_seconds=sec,
        )

    def _on_toggle_startup(self) -> None:
        want = bool(self.var_startup.get())
        self._on_setting_changed()
        self._sync_startup_async(want)

    # ------------------------------------------------------------------ queue dispatch
    def _q_log(self, msg: str) -> None:
        self.ui_queue.put(("log", msg + "\n"))

    def _q_progress(self, cur: int, tot: int, msg: str) -> None:
        self.ui_queue.put(("progress", (cur, tot, msg)))

    def _q_shot(self, png_bytes: bytes, prog: Dict[str, Any], cta_xy: Optional[Tuple[int, int]]) -> None:
        self.ui_queue.put(("shot", (png_bytes, prog, cta_xy)))

    def _append_log(self, text: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", text)
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _pump_queue(self) -> None:
        while not self.ui_queue.empty():
            kind, payload = self.ui_queue.get_nowait()
            if kind == "log":
                self._append_log(payload)
            elif kind == "progress":
                cur, tot, msg = payload
                pct = min(1.0, cur / max(1, tot))
                self._prog_pct = pct
                self._draw_progress()
                self.lbl_prog.configure(text=msg)
                self.lbl_prog_pct.configure(text=f"{int(pct * 100)}%")
                if self.ctx:
                    self._render_stage_ledger(self.ctx.hw_serial, self.ctx.targets)
                if self.tray:
                    self.tray.set_tooltip(msg)
            elif kind == "shot":
                png_bytes, _prog, cta_xy = payload
                self.last_png = png_bytes
                self.last_cta = cta_xy
                self.btn_shot_preview.set_enabled(True)
            elif kind == "device_updated":
                self._render_device_status(payload)
            elif kind == "run_finished":
                res, autorun_flow = payload
                self._on_run_finished(res, autorun_flow)
            elif kind == "startup_sync_err":
                real_on, err_msg = payload
                self.var_startup.set(bool(real_on))
                self._on_setting_changed()
                messagebox.showwarning(APP_NAME, f"设置开机自启失败：{err_msg}")
            elif kind == "show_window":
                self._show_from_tray()
            elif kind == "stop_task":
                self._stop_worker()
            elif kind == "quit_app":
                self.quit_app()
                return
        self._pump_job = self.after(80, self._pump_queue)

    # ------------------------------------------------------------------ device & actions
    def _render_device_status(self, ctx: Optional[ConnectedContext]) -> None:
        self.ctx = ctx
        if not ctx:
            self.lbl_dev_icon.configure(image=get_vector_icon("device", T.ERR_TEXT, 14))
            self.lbl_conn.configure(text="未检测到设备（请插线或配对无线）", fg=T.ERR_TEXT)
            self.lbl_profile_icon.configure(image=get_vector_icon("scan", T.TEXT_MUTED, 14))
            self.lbl_profile.configure(text="未连接设备，无法读取硬件档案", fg=T.TEXT_MUTED)
            self._render_stage_ledger(None)
            return

        kind = "无线" if ctx.is_wireless else "USB"
        self.lbl_dev_icon.configure(image=get_vector_icon("device", T.OK, 14))
        self.lbl_conn.configure(
            text=f"{ctx.model}  {kind}  {ctx.width}×{ctx.height}  Android {ctx.android_release}",
            fg=T.TEXT_PRIMARY,
        )
        if ctx.profile_hit and ctx.cta_xy:
            self.lbl_profile_icon.configure(image=get_vector_icon("check", T.OK, 14))
            self.lbl_profile.configure(
                text=f"已命中硬件档案（坐标 {ctx.cta_xy[0]},{ctx.cta_xy[1]}），开局自动免截图盲跑",
                fg=T.OK,
            )
        else:
            self.lbl_profile_icon.configure(image=get_vector_icon("scan", T.WARN, 14))
            self.lbl_profile.configure(
                text=f"{ctx.profile_reason or '尚未建立点击档案'}，首次运行将自动截 1 屏建档",
                fg=T.WARN,
            )

        self._render_stage_ledger(ctx.hw_serial, ctx.targets)

    def refresh_device(self) -> None:
        self.lbl_dev_icon.configure(image=get_vector_icon("refresh", T.WARN, 14))
        self.lbl_conn.configure(text="正在扫描设备连接", fg=T.TEXT_SECONDARY)

        def work():
            ctx = self.engine.connect_best_device(wait_seconds=6.0)
            self.ui_queue.put(("device_updated", ctx))

        threading.Thread(target=work, daemon=True).start()

    def _reset_today_ledger(self) -> None:
        if self.ctx:
            self.store.clear_today_ledger(self.ctx.hw_serial)
            self._append_log("[账本] 已重置当前设备的今日账本记录。\n")
            self._render_stage_ledger(self.ctx.hw_serial, self.ctx.targets)
        else:
            self.store.data["ledger"].clear()
            self.store.save()
            self._render_stage_ledger(None)
            self._append_log("[账本] 已清空本地账本记录。\n")

    def _open_wireless(self) -> None:
        WirelessPairDialog(self, self.adb, on_connected=lambda _s: self.refresh_device())

    def _open_last_shot(self) -> None:
        if not self.last_png:
            messagebox.showinfo(APP_NAME, "还没有截图，可点击「重新建档」。")
            return
        ShotPreviewWindow(self, self.last_png, self.last_cta)

    def _on_click_force_scan(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        self._cancel_auto_exit()
        self.btn_scan.set_enabled(False)
        self._append_log("\n[建档] 截 1 屏校准按钮坐标并读取实时三阶段进度。\n")

        def work():
            try:
                ctx = self.ctx or self.engine.connect_best_device(wait_seconds=6.0)
                if not ctx:
                    self._q_log("未检测到在线设备，请确认 USB 或无线连接。")
                    self.ui_queue.put(("device_updated", None))
                    return
                self.engine.launch_target(ctx, cold=True)
                if not self.engine.wait_main(ctx, timeout=22.0):
                    self._q_log("未能进入外星仔主页，请确认设备已解锁并已登录。")
                    self.ui_queue.put(("device_updated", ctx))
                    return
                prog, cta, banner, png = self.engine.capture_and_parse(ctx, allow_dump=True)
                if not png:
                    try:
                        png = self.adb.screencap_bytes(ctx.serial, timeout=15.0)
                        if png:
                            self._q_shot(png, prog, ctx.cta_xy)
                    except Exception:
                        pass
                if prog:
                    self.store.update_today_ledger(
                        ctx.hw_serial,
                        prog=prog,
                        all_done=(bool(banner) or all(bool((prog.get(n) or {}).get("done")) for n in prog)),
                    )
                    self._q_log("识别进度：" + format_progress_summary(prog, ctx.targets))
                if cta:
                    self._q_log(f"已更新按钮档案坐标：({cta['cx']},{cta['cy']})")
                self.ui_queue.put(("device_updated", ctx))
            except Exception as exc:
                self._q_log(f"扫描失败：{exc}")
            finally:
                self.after(0, lambda: self.btn_scan.set_enabled(True))

        threading.Thread(target=work, daemon=True).start()

    def _on_click_start_stop(self) -> None:
        if self.worker and self.worker.is_alive():
            self._stop_worker()
        else:
            self._start_run(autorun_flow=False)

    def _stop_worker(self) -> None:
        self._cancel_auto_exit()
        self.stop_evt.set()
        self._append_log("\n正在请求安全停止任务（还原设备亮度与音量后退出）。\n")
        self.lbl_prog.configure(text="正在停止")

    def _start_run(self, autorun_flow: bool = False) -> None:
        if self.worker and self.worker.is_alive():
            return
        self._cancel_auto_exit()
        self._save_ui_settings()
        scope = "all" if autorun_flow else self.var_scope.get()
        auto_stages = (scope == "all")
        round_cap = int(self.store.settings.get("round_cap", 0)) if scope == "custom" else 0
        self.stop_evt.clear()
        self.btn_start.set_style(text="停止任务", variant="danger", icon="stop")
        self.btn_scan.set_enabled(False)
        self._prog_pct = 0.0
        self._draw_progress()
        self.lbl_prog_pct.configure(text="0%")
        self.lbl_prog.configure(text="准备启动")

        def work():
            res = self.engine.run_all(
                self.ctx,
                stop_evt=self.stop_evt,
                force_verify_start=False,
                round_cap=round_cap,
                auto_stages=auto_stages,
            )
            ctx_latest = self.ctx
            try:
                devs = self.adb.list_online_devices()
                if devs:
                    ctx_latest = self.engine.inspect_device(pick_preferred_serial(devs))
            except Exception:
                pass
            if ctx_latest is not None:
                self.ui_queue.put(("device_updated", ctx_latest))
            self.ui_queue.put(("run_finished", (res, autorun_flow)))

        t = threading.Thread(target=work, daemon=True)
        self.worker = t
        t.start()

    def _on_run_finished(self, res: RunResult, autorun_flow: bool) -> None:
        self._refresh_mode_visuals()
        self.btn_scan.set_enabled(True)
        if res.last_png:
            self.last_png = res.last_png
            self.btn_shot_preview.set_enabled(True)
        if self.ctx:
            self._render_stage_ledger(self.ctx.hw_serial, self.ctx.targets)

        if res.status == "done":
            self._prog_pct = 1.0
            self._draw_progress()
            self.lbl_prog_pct.configure(text="100%")
            self.lbl_prog.configure(text=res.summary)
            self._append_log(f"\n[完成] {res.summary}\n")
            if self.tray:
                self.tray.set_tooltip(res.summary)
                self.tray.notify(APP_NAME, res.summary)
            want_exit = autorun_flow or bool(self.var_auto_exit.get())
            if want_exit and not self._user_opened_from_tray:
                self._schedule_auto_exit(3, f"{res.summary}，3 秒后自动关闭")
            return

        if res.status == "stage_done":
            self._prog_pct = 1.0
            self._draw_progress()
            self.lbl_prog_pct.configure(text="100%")
            self.lbl_prog.configure(text=res.summary)
            self._append_log(f"\n[阶段完成] {res.summary}\n")
            if self.tray:
                self.tray.set_tooltip(res.summary)
                self.tray.notify(APP_NAME, res.summary)
            return

        if res.status == "custom_done":
            self._prog_pct = 1.0
            self._draw_progress()
            self.lbl_prog_pct.configure(text="100%")
            self.lbl_prog.configure(text=res.summary)
            self._append_log(f"\n[完成] {res.summary}\n")
            if bool(self.var_auto_exit.get()) and not autorun_flow and not self._user_opened_from_tray:
                self._schedule_auto_exit(3, f"{res.summary}，3 秒后自动关闭")
            return

        self.lbl_prog.configure(text=res.summary)
        self._append_log(f"\n[{res.status}] {res.summary}\n")
        if res.status == "no_device" and autorun_flow and not self._user_opened_from_tray:
            if self.tray:
                self.tray.notify(APP_NAME, "未发现已连接的设备，15 秒后自动关闭")
            self._schedule_auto_exit(15, "未发现设备，即将自动退出")
        elif res.status in ("locked", "error"):
            if self.tray:
                self.tray.notify(APP_NAME, res.summary)
            if autorun_flow:
                self._show_from_tray()

    def _schedule_auto_exit(self, seconds: int, msg: str) -> None:
        self._cancel_auto_exit()
        self._append_log(f"[自动退出] {msg}\n")
        self._auto_exit_job = self.after(seconds * 1000, self.quit_app)

    def _cancel_auto_exit(self) -> None:
        if self._auto_exit_job is not None:
            try:
                self.after_cancel(self._auto_exit_job)
            except Exception:
                pass
            self._auto_exit_job = None

    # ------------------------------------------------------------------ window & tray lifecycle
    def hide_to_tray(self) -> None:
        self._user_opened_from_tray = False
        self.withdraw()
        if self.tray:
            self.tray.notify(APP_NAME, "已最小化到系统托盘，后台继续运行")

    def _show_from_tray(self) -> None:
        self._user_opened_from_tray = True
        self._cancel_auto_exit()
        self.deiconify()
        enable_dark_titlebar(self)
        self.lift()
        self.focus_force()

    def _on_window_close(self) -> None:
        if self.worker and self.worker.is_alive():
            choice = messagebox.askyesnocancel(
                APP_NAME,
                "自动化任务正在运行。\n点「是」最小化到右下角托盘继续后台跑，\n点「否」停止任务并退出程序。",
            )
            if choice is True:
                self.hide_to_tray()
                return
            if choice is None:
                return
        self.quit_app()

    def quit_app(self, _wait_deadline: Optional[float] = None) -> None:
        self._cancel_auto_exit()
        self.stop_evt.set()
        busy = (self.worker and self.worker.is_alive()) or (
            self._startup_sync_thread and self._startup_sync_thread.is_alive()
        )
        if busy:
            deadline = _wait_deadline if _wait_deadline is not None else (time.time() + 4.0)
            if time.time() < deadline:
                self.after(150, lambda d=deadline: self.quit_app(_wait_deadline=d))
                return
        if self.tray:
            self.tray.stop()
        if self._pump_job is not None:
            try:
                self.after_cancel(self._pump_job)
            except Exception:
                pass
            self._pump_job = None
        try:
            self.adb.kill_server()
        except Exception:
            pass
        try:
            self.destroy()
        except Exception:
            pass


def run_selftest() -> int:
    """运行环境、OCR 与 5037 ADB 服务连通自检。"""
    return run_env_selftest(AdbClient())


def main(argv: Optional[list] = None) -> int:
    # 必须在 Tk() 之前声明 DPI 感知，否则 Windows 会整窗位图拉伸，字形发糊
    dpi_mode = enable_dpi_awareness()
    _install_crash_log()
    args = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in args:
        print(f"DPI awareness: {dpi_mode}")
        return run_selftest()
    autorun = "--autorun" in args
    app = HelperApp(autorun=autorun)
    app.mainloop()
    return 0
