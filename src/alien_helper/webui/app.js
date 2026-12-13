"use strict";

const MODES = [
  {
    key: "auto", title: "全自动模式", badge: "无人值守",
    steps: [
      "自动连接并解锁无密码锁屏",
      "静音调暗并按档案免开局截图",
      "自动连续运行全部三个阶段",
      "末尾验账后锁回设备并关闭",
    ],
  },
  {
    key: "manual", title: "半自动模式", badge: "每阶段手点",
    steps: [
      "自选范围并手动点击开始运行",
      "每阶段完成后暂停等手动继续",
      "跑完保留界面方便看进度日志",
      "选三阶段并开自启即转全自动",
    ],
  },
];

const SCOPES = [
  ["all", "自动连跑三阶段"],
  ["stage", "仅跑当前阶段"],
  ["custom", "指定轮数"],
];

const TOGGLES = [
  ["unlock", "自动亮屏并划开无密码锁屏"],
  ["quiet", "运行中静音调暗，结束后还原"],
  ["sleep", "全部领完自动息屏锁回设备"],
  ["auto_exit", "跑完后自动关闭本程序"],
  ["startup", "Windows 开机自启（托盘静默运行）"],
];

const $ = (sel) => document.querySelector(sel);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text != null) n.textContent = text;
  return n;
};

let state = null;

/* ── 静态骨架（一次性构建） ───────────────────────────── */
function buildStatic() {
  const modes = $("#modes");
  MODES.forEach((m) => {
    const card = el("button", "mode");
    card.type = "button";
    card.dataset.mode = m.key;
    const head = el("div", "mode__head");
    head.append(el("span", "mode__dot"), el("span", "mode__title", m.title), el("span", "mode__badge", m.badge));
    const ol = el("ul", "mode__steps");
    m.steps.forEach((s, i) => {
      const li = el("li");
      li.append(el("b", null, String(i + 1).padStart(2, "0")), el("span", null, s));
      ol.append(li);
    });
    card.append(head, ol);
    card.addEventListener("click", () => act("set_mode", m.key));
    modes.append(card);
  });

  const seg = $("#seg");
  SCOPES.forEach(([val, label]) => {
    const b = el("button", null, label);
    b.type = "button";
    b.dataset.scope = val;
    b.setAttribute("role", "tab");
    b.addEventListener("click", () => act("set_scope", val));
    b.addEventListener("keydown", (e) => {
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      e.preventDefault();
      const idx = SCOPES.findIndex(([v]) => v === val);
      const next = SCOPES[(idx + (e.key === "ArrowRight" ? 1 : -1) + SCOPES.length) % SCOPES.length][0];
      act("set_scope", next);
      const nextBtn = seg.querySelector(`button[data-scope="${next}"]`);
      if (nextBtn) nextBtn.focus();
    });
    seg.append(b);
  });
  seg.append(el("span", "seg__pill"));

  const rows = $("#rows");
  TOGGLES.forEach(([key, label]) => {
    const row = el("button", "row");
    row.type = "button";
    row.setAttribute("role", "switch");
    row.setAttribute("aria-checked", "false");
    row.dataset.toggle = key;
    row.append(el("span", "row__label", label), el("span", "switch"));
    row.addEventListener("click", () => act("toggle", key));
    rows.append(row);
  });

  document.querySelectorAll("[data-step]").forEach((b) => {
    b.addEventListener("click", () => act("bump", b.dataset.step, Number(b.dataset.dir)));
  });
  document.querySelectorAll("[data-act]").forEach((b) => {
    b.addEventListener("click", () => ACTIONS[b.dataset.act] && ACTIONS[b.dataset.act]());
  });

  $("#btnStart").addEventListener("click", () => (state && state.running ? act("stop") : act("start")));
  $("#devBadge").addEventListener("click", () => act("refresh_device"));

  $("#shotOverlay").addEventListener("click", (e) => {
    if (e.target.id === "shotOverlay") e.currentTarget.hidden = true;
  });
  bindPairUi();
  bindGlassUi();
  window.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    $("#shotOverlay").hidden = true;
    $("#pairOverlay").hidden = true;
    setGlassPopOpen(false);
  });
  window.addEventListener("resize", moveSegPill);
  requestAnimationFrame(moveSegPill);
  bindBackgroundMedia();
}

let lastBgSig = "";
let activeWebUrl = "";

function describeBg(bg) {
  if (!bg || bg.kind === "none") {
    return { btn: "外观调节", tag: "无壁纸", cls: "", desc: "当前未检测到壁纸，显示纯净深色底" };
  }
  const sub = bg.subtype || bg.kind;
  const label = bg.label || "当前壁纸";
  if (bg.kind === "video") {
    return { btn: "外观(视频)", tag: "动态视频", cls: "is-dyn", desc: label };
  }
  if (bg.kind === "web") {
    return { btn: "外观(网页)", tag: "动态网页", cls: "is-dyn", desc: label };
  }
  if (sub === "scene") {
    return {
      btn: "外观(场景)",
      tag: "场景·静态封面",
      cls: "is-warn",
      desc: bg.note ? `${label}（${bg.note}）` : `${label}（场景包仅支持静态封面）`,
    };
  }
  if (sub === "mp4v_fallback") {
    return {
      btn: "外观(封面)",
      tag: "转静态封面",
      cls: "is-warn",
      desc: bg.note ? `${label}（${bg.note}）` : label,
    };
  }
  if (bg.source === "windows") {
    return { btn: "外观(桌面)", tag: "系统壁纸", cls: "", desc: label };
  }
  return { btn: "外观(静态图)", tag: "静态图片", cls: "", desc: label };
}

function updateBgMetaUi(bg) {
  const info = describeBg(bg);
  const btn = $("#btnGlass");
  if (btn) {
    btn.textContent = info.btn;
    btn.title = info.tag + "：" + info.desc;
  }
  const tag = $("#glassBgTag");
  const name = $("#glassBgName");
  if (tag) {
    tag.textContent = info.tag;
    tag.className = "glass-bg-tag" + (info.cls ? " " + info.cls : "");
  }
  if (name) {
    name.textContent = info.desc;
    name.title = info.desc;
  }
}

function bindBackgroundMedia() {
  const amb = $("#bgAmbient");
  const img = $("#bgImg");
  const vid = $("#bgVid");
  const web = $("#bgWeb");
  if (amb) {
    amb.addEventListener("load", () => {
      if (amb.getAttribute("src")) amb.hidden = false;
    });
    amb.addEventListener("error", () => {
      amb.hidden = true;
      amb.removeAttribute("src");
    });
  }
  if (img) {
    img.addEventListener("load", () => {
      if (img.getAttribute("src")) img.hidden = false;
    });
    img.addEventListener("error", () => {
      img.hidden = true;
      img.removeAttribute("src");
    });
  }
  if (vid) {
    const markReadyAndPlay = () => {
      if (!vid.getAttribute("src") || vid.videoWidth <= 0) return;
      vid.classList.add("is-ready");
      if (img) {
        img.hidden = true;
        img.removeAttribute("src");
      }
      if (!document.hidden && vid.paused) {
        vid.play().catch(() => {});
      }
    };
    vid.addEventListener("loadeddata", markReadyAndPlay);
    vid.addEventListener("canplay", markReadyAndPlay);
    vid.addEventListener("playing", markReadyAndPlay);
    vid.addEventListener("error", () => {
      vid.classList.remove("is-ready");
      vid.removeAttribute("src");
    });
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (vid && !vid.paused) vid.pause();
      if (web && !web.hidden && activeWebUrl) {
        web.src = "about:blank";
      }
    } else {
      if (vid && vid.getAttribute("src") && vid.classList.contains("is-ready")) {
        vid.play().catch(() => {});
      }
      if (web && !web.hidden && activeWebUrl && web.getAttribute("src") === "about:blank") {
        web.src = activeWebUrl;
      }
      if (LIVE) pollEvents();
    }
  });
}

function applyBackground(bg) {
  updateBgMetaUi(bg);
  if (!LIVE || !bg || !bg.sig || bg.sig === lastBgSig) return;
  lastBgSig = bg.sig;
  const amb = $("#bgAmbient");
  const img = $("#bgImg");
  const vid = $("#bgVid");
  const web = $("#bgWeb");
  const clearAmb = () => {
    if (amb) {
      amb.hidden = true;
      amb.removeAttribute("src");
    }
  };
  const setAmb = (src) => {
    if (amb && src) {
      amb.hidden = true;
      amb.src = src;
    } else {
      clearAmb();
    }
  };
  const clearImg = () => {
    if (img) {
      img.hidden = true;
      img.removeAttribute("src");
    }
  };
  const clearVid = () => {
    if (vid) {
      try { vid.pause(); } catch (_) {}
      vid.classList.remove("is-ready");
      vid.removeAttribute("src");
      vid.load();
    }
  };
  const clearWeb = () => {
    activeWebUrl = "";
    if (web) {
      web.hidden = true;
      web.src = "about:blank";
    }
  };
  const q = "?v=" + encodeURIComponent(bg.sig);
  if (bg.kind === "web") {
    clearAmb();
    clearVid();
    clearImg();
    if (web) {
      const entry = String(bg.web_entry || "index.html").replace(/^\/+/, "");
      activeWebUrl = "/api/bg-web/" + encodeURI(entry) + q;
      web.hidden = false;
      if (!document.hidden) web.src = activeWebUrl;
    }
  } else if (bg.kind === "video") {
    clearWeb();
    if (bg.has_poster && img) {
      setAmb("/api/bg-poster" + q);
      img.hidden = true;
      img.src = "/api/bg-poster" + q;
    } else {
      clearAmb();
      clearImg();
    }
    if (vid) {
      vid.classList.remove("is-ready");
      vid.muted = true;
      vid.defaultMuted = true;
      vid.src = "/api/bg" + q;
      vid.load();
      if (!document.hidden) {
        vid.play().catch(() => {});
      }
    }
  } else if (bg.kind === "image") {
    clearWeb();
    clearVid();
    setAmb("/api/bg" + q);
    if (img) {
      img.hidden = true;
      img.src = "/api/bg" + q;
    }
  } else {
    clearAmb();
    clearWeb();
    clearVid();
    clearImg();
  }
}

const ACTIONS = {
  refresh: () => act("refresh_device"),
  rescan: () => act("rescan"),
  pair: () => openPair(),
  reset: () => act("reset_ledger"),
  shot: async () => {
    const r = await call("open_shot");
    if (r && r.data_url) {
      $("#shotImg").src = r.data_url;
      $("#shotOverlay").hidden = false;
    }
  },
};

const DEFAULT_GLASS = { enabled: true, opacity: 34, blur: 2, scrim: 18 };
let glassDragging = false;
let localGlass = { ...DEFAULT_GLASS };

function setGlassPopOpen(open) {
  const pop = $("#glassPop");
  const btn = $("#btnGlass");
  if (!pop || !btn) return;
  pop.hidden = !open;
  btn.classList.toggle("is-open", open);
  btn.setAttribute("aria-expanded", String(open));
}

function applyGlassVars(g) {
  const cfg = {
    enabled: g && g.enabled !== undefined ? !!g.enabled : true,
    opacity: Math.max(4, Math.min(85, Number(g && g.opacity != null ? g.opacity : DEFAULT_GLASS.opacity))),
    blur: Math.max(0, Math.min(40, Number(g && g.blur != null ? g.blur : DEFAULT_GLASS.blur))),
    scrim: Math.max(0, Math.min(60, Number(g && g.scrim != null ? g.scrim : DEFAULT_GLASS.scrim))),
  };
  localGlass = cfg;
  const root = document.documentElement;
  root.classList.toggle("no-glass", !cfg.enabled);
  const a = cfg.opacity / 100;
  const aHover = Math.min(0.92, a + 0.1);
  const aWell = Math.min(0.75, a * 0.72 + 0.04);
  root.style.setProperty("--g-alpha", a.toFixed(2));
  root.style.setProperty("--g-alpha-hover", aHover.toFixed(2));
  root.style.setProperty("--g-well-alpha", aWell.toFixed(2));
  root.style.setProperty("--g-blur", cfg.blur + "px");
  root.style.setProperty("--g-scrim", (cfg.scrim / 100).toFixed(2));

  const row = $("#glassEnableRow");
  const sliders = $("#glassSliders");
  if (row) {
    row.classList.toggle("is-on", cfg.enabled);
    row.setAttribute("aria-checked", String(cfg.enabled));
  }
  if (sliders) sliders.classList.toggle("is-disabled", !cfg.enabled);
  if ($("#rngGlassOpacity")) $("#rngGlassOpacity").value = String(cfg.opacity);
  if ($("#rngGlassBlur")) $("#rngGlassBlur").value = String(cfg.blur);
  if ($("#rngGlassScrim")) $("#rngGlassScrim").value = String(cfg.scrim);
  if ($("#valGlassOpacity")) $("#valGlassOpacity").textContent = cfg.opacity + "%";
  if ($("#valGlassBlur")) $("#valGlassBlur").textContent = cfg.blur + "px";
  if ($("#valGlassScrim")) $("#valGlassScrim").textContent = cfg.scrim + "%";
}

function bindGlassUi() {
  const btn = $("#btnGlass");
  const pop = $("#glassPop");
  if (!btn || !pop) return;
  applyGlassVars(DEFAULT_GLASS);

  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    setGlassPopOpen(pop.hidden);
  });
  document.addEventListener("click", (e) => {
    if (pop.hidden) return;
    if (!pop.contains(e.target) && e.target !== btn) {
      setGlassPopOpen(false);
    }
  });

  const readFromInputs = () => ({
    enabled: localGlass.enabled,
    opacity: Number($("#rngGlassOpacity").value),
    blur: Number($("#rngGlassBlur").value),
    scrim: Number($("#rngGlassScrim").value),
  });

  ["#rngGlassOpacity", "#rngGlassBlur", "#rngGlassScrim"].forEach((sel) => {
    const inp = $(sel);
    if (!inp) return;
    inp.addEventListener("pointerdown", () => { glassDragging = true; });
    inp.addEventListener("input", () => {
      glassDragging = true;
      applyGlassVars(readFromInputs());
    });
    inp.addEventListener("change", () => {
      glassDragging = false;
      const next = readFromInputs();
      applyGlassVars(next);
      act("set_glass", next.enabled, next.opacity, next.blur, next.scrim);
    });
    inp.addEventListener("pointerup", () => { glassDragging = false; });
  });

  $("#glassEnableRow").addEventListener("click", () => {
    const next = { ...localGlass, enabled: !localGlass.enabled };
    applyGlassVars(next);
    act("set_glass", next.enabled, next.opacity, next.blur, next.scrim);
  });
  $("#glassReset").addEventListener("click", () => {
    applyGlassVars(DEFAULT_GLASS);
    act("set_glass", DEFAULT_GLASS.enabled, DEFAULT_GLASS.opacity, DEFAULT_GLASS.blur, DEFAULT_GLASS.scrim);
  });
}

/* ── 无线配对浮层 ─────────────────────────────────────── */
function openPair() {
  $("#pairOverlay").hidden = false;
  $("#pairStatus").textContent = "正在扫描局域网无线调试服务…";
  $("#pairStatus").className = "dialog__status";
  setTimeout(() => $("#pairCode").focus(), 60);
  act("wireless_scan");
}

function closePair() {
  $("#pairOverlay").hidden = true;
}

function submitPair(ev) {
  if (ev) ev.preventDefault();
  const code = $("#pairCode").value.trim();
  if (!code) {
    $("#pairStatus").textContent = "请先输入设备上显示的 6 位配对码";
    $("#pairStatus").className = "dialog__status is-err";
    $("#pairCode").focus();
    return;
  }
  act("wireless_pair", code, $("#pairAddr").value.trim(), $("#connAddr").value.trim());
}

function bindPairUi() {
  $("#pairForm").addEventListener("submit", submitPair);
  $("#pairClose").addEventListener("click", closePair);
  $("#pairX").addEventListener("click", closePair);
  $("#pairScan").addEventListener("click", () => act("wireless_scan"));
  $("#pairOverlay").addEventListener("click", (e) => {
    if (e.target.id === "pairOverlay") closePair();
  });
  $("#pairCode").addEventListener("input", (e) => {
    e.target.value = e.target.value.replace(/\D/g, "").slice(0, 6);
  });
}

function renderPair(p) {
  if (!p) return;
  const status = $("#pairStatus");
  status.textContent = p.message || "";
  status.className =
    "dialog__status" + (p.tone === "ok" ? " is-ok" : p.tone === "warn" ? " is-warn" : p.tone === "err" ? " is-err" : "");
  $("#pairForm").classList.toggle("is-busy", !!p.running);
  $("#pairSubmit").disabled = !!p.running;
  $("#pairScan").disabled = !!p.running;
  if (p.tone === "ok" && !p.running && /成功/.test(p.message || "")) {
    setTimeout(closePair, 900);
  }
}

/* ── 状态渲染 ─────────────────────────────────────────── */
function apply(s) {
  if (!s) return;
  state = s;
  if (s.bg) applyBackground(s.bg);
  if (s.glass && !glassDragging) applyGlassVars(s.glass);

  if (s.app && s.app.version) $("#verChip").textContent = "v" + s.app.version;

  const badge = $("#devBadge");
  badge.classList.toggle("is-online", !!(s.device && s.device.connected));
  $("#devText").textContent = (s.device && s.device.text) || "正在扫描设备";

  document.querySelectorAll(".mode").forEach((c) => c.classList.toggle("is-active", c.dataset.mode === s.mode));
  const hint = $("#modeHint");
  hint.textContent = s.hint || "";
  hint.className = "hint" + (s.hint_tone === "ok" ? " is-ok" : s.hint_tone === "warn" ? " is-warn" : "");

  document.querySelectorAll(".seg button").forEach((b) => b.setAttribute("aria-selected", String(b.dataset.scope === s.scope)));
  moveSegPill();

  $("#valRound").textContent = s.round_cap;
  $("#valSeconds").textContent = s.seconds;
  document.querySelector('[data-field="round"]').classList.toggle("is-disabled", !s.round_cap_enabled);

  document.querySelectorAll(".row[data-toggle]").forEach((r) => {
    const on = !!(s.toggles && s.toggles[r.dataset.toggle]);
    r.classList.toggle("is-on", on);
    r.setAttribute("aria-checked", String(on));
  });

  const meta = $("#ledgerMeta");
  meta.textContent = s.ledger ? s.ledger.label : "";
  meta.className = "meta" + (s.ledger && s.ledger.tone === "ok" ? " is-ok" : s.ledger && s.ledger.tone === "live" ? " is-live" : "");

  renderStages(s.stages || []);
  $("#profileText").textContent = s.profile_text || "";

  $("#progText").textContent = (s.progress && s.progress.text) || "待机中";
  $("#progPct").textContent = Math.round(((s.progress && s.progress.pct) || 0) * 100) + "%";
  $("#progFill").style.width = (((s.progress && s.progress.pct) || 0) * 100).toFixed(1) + "%";

  if (s.pair) renderPair(s.pair);
  if (s.pair_addr) {
    const pa = $("#pairAddr");
    const ca = $("#connAddr");
    if (pa && !pa.value && s.pair_addr.pair) pa.value = s.pair_addr.pair;
    if (ca && !ca.value && s.pair_addr.connect) ca.value = s.pair_addr.connect;
  }

  const start = $("#btnStart");
  start.textContent = s.running ? "停止任务" : s.start_label || "开始运行";
  start.classList.toggle("is-stop", !!s.running);
  $("#btnRescan").disabled = !!s.running;
  $("#btnShot").disabled = !s.has_shot;
  if (s.last_summary) $("#lastRun").textContent = s.last_summary;
}

function renderStages(stages) {
  const box = $("#stages");
  if (box.children.length !== stages.length) {
    box.replaceChildren();
    stages.forEach(() => box.append(el("div", "stage")));
  }
  stages.forEach((st, i) => {
    const node = box.children[i];
    if (!node.dataset.built) {
      node.append(el("span", "stage__name"), el("span", "stage__track"), el("span", "stage__count"));
      node.children[1].append(el("span", "stage__fill"));
      node.dataset.built = "1";
    }
    node.className =
      "stage" +
      (st.state === "done" ? " is-done" : st.state === "pending" ? " is-pending" : st.state === "muted" ? " is-muted" : "");
    node.children[0].textContent = st.name;
    node.children[1].firstChild.style.width = Math.round(st.ratio * 100) + "%";
    node.children[2].textContent = st.text;
  });
}

function moveSegPill() {
  const seg = $("#seg");
  const active = seg.querySelector('button[aria-selected="true"]');
  const pill = seg.querySelector(".seg__pill");
  if (!active || !pill) return;
  pill.style.width = active.offsetWidth + "px";
  pill.style.transform = "translateX(" + (active.offsetLeft - 3) + "px)";
}

/* ── 日志 ─────────────────────────────────────────────── */
function appendLog(text, tone) {
  const list = $("#log");
  list.append(el("li", tone === "ok" ? "is-ok" : tone === "err" ? "is-err" : tone === "muted" ? "is-muted" : null, text));
  while (list.children.length > 800) list.firstElementChild.remove();
  list.scrollTop = list.scrollHeight;
  $("#logEmpty").hidden = true;
}

function toast(msg, isErr) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (isErr ? " is-err" : "");
  t.hidden = false;
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.hidden = true), 2400);
}

/* ── IPC：本地 HTTP 接口（/api/state、/api/events、/api/action） ──── */
let LIVE = false;      // 是否连上了 Python 侧接口
let SEQ = 0;           // 已消费到的日志序号

async function call(method, ...args) {
  if (!LIVE) return mockCall(method, ...args);
  try {
    const res = await fetch("/api/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: method, args }),
    });
    const data = await res.json();
    if (data && data.state) apply(data.state);
    if (data && data.error) toast(data.error, true);
    return data;
  } catch (err) {
    toast("接口不可用：" + err, true);
    return null;
  }
}

/* ──────────────────────────────────────────────────────
   预览模式（纯静态托管、无 /api 时启用）：用假数据驱动同一套
   渲染与动效，便于评审视觉效果。
   ────────────────────────────────────────────────────── */
const mock = {
  mode: "auto", scope: "all", round_cap: 9, seconds: 25,
  toggles: { unlock: true, quiet: true, sleep: true, auto_exit: true, startup: true },
  glass: { ...DEFAULT_GLASS },
  running: false, pct: 0, ptext: "待机中", stages: null, shot: false,
};

function mockStages() {
  if (mock.stages) return mock.stages;
  return [
    { name: "阶段一", ratio: 1, text: "9 / 9", state: "done" },
    { name: "阶段二", ratio: 1, text: "3 / 3", state: "done" },
    { name: "加油包", ratio: 0.33, text: "3 / 9", state: "run" },
  ];
}

function mockSnapshot() {
  const full = mock.scope === "all" && mock.toggles.unlock && mock.toggles.sleep
    && mock.toggles.auto_exit && mock.toggles.startup;
  const mode = full ? "auto" : "manual";
  return {
    app: { name: "外星仔全自动助手", version: "2.0.0" },
    device: { connected: true, text: "PA2170  USB  2560×1600  Android 14" },
    mode,
    hint: full ? "已启用全自动模式" : (mock.toggles.startup ? "已开自启，配齐其余全自动开关即切换" : "半自动模式（每阶段完成后手点继续）"),
    hint_tone: full ? "ok" : (mock.toggles.startup ? "warn" : "muted"),
    scope: mock.scope,
    round_cap: mock.round_cap,
    round_cap_enabled: mock.scope === "custom",
    seconds: mock.seconds,
    toggles: { ...mock.toggles },
    glass: { ...mock.glass },
    running: mock.running,
    start_label: full ? "开始全自动运行" : "开始运行",
    progress: { cur: 0, tot: 0, pct: mock.pct, text: mock.ptext },
    stages: mockStages(),
    ledger: { label: "2026-12-13 实时记录", tone: "live" },
    profile_text: "硬件档案：已命中（PA2170  2560×1600）开局免截图",
    has_shot: mock.shot,
    last_summary: "上次运行：阶段一 9/9 | 阶段二 3/3 | 加油包 3/9 | 用时 6 分 12 秒",
  };
}

const MOCK_LOG = [
  "已连接 PA2170（2560×1600, Android 14）",
  "命中设备档案：PA2170 / versionCode 321810000，锁定开局 0 截图",
  "已解锁无密码锁屏，备份亮度 78% 与媒体音量 6",
  "[阶段一] 开始连跑，目标 9 次",
  "[阶段一] 领取 9/9 完成",
  "[阶段二] 领取 3/3 完成",
  "[加油包] 领取 3/9 进行中…",
];

async function mockCall(method, ...args) {
  if (method === "start") {
    if (mock.running) return mockCall("stop");
    mock.running = true; mock.pct = 0; mock.ptext = "准备启动";
    apply(mockSnapshot());
    MOCK_LOG.forEach((line, i) => setTimeout(() => appendLog(line, i >= 4 ? "ok" : null), 260 * (i + 1)));
    let p = 0;
    const timer = setInterval(() => {
      if (!mock.running) { clearInterval(timer); return; }
      p = Math.min(1, p + 0.055);
      mock.pct = p; mock.ptext = "加油包 领取中";
      mock.stages = [
        { name: "阶段一", ratio: 1, text: "9 / 9", state: "done" },
        { name: "阶段二", ratio: 1, text: "3 / 3", state: "done" },
        { name: "加油包", ratio: p, text: Math.round(p * 9) + " / 9", state: p >= 1 ? "done" : "run" },
      ];
      if (p >= 1) {
        mock.running = false; mock.ptext = "今日全部完成，已还原亮度音量并息屏";
        appendLog("[完成] 三阶段全部达成", "ok");
        clearInterval(timer);
      }
      apply(mockSnapshot());
    }, 420);
    return { ok: true, state: mockSnapshot() };
  }
  if (method === "stop") {
    mock.running = false; mock.ptext = "已安全停止"; mock.stages = null;
    apply(mockSnapshot());
    return { ok: true, state: mockSnapshot() };
  }
  if (method === "set_mode") {
    if (args[0] === "auto") {
      mock.scope = "all";
      Object.keys(mock.toggles).forEach((k) => (mock.toggles[k] = true));
    } else {
      mock.scope = "stage"; mock.toggles.auto_exit = false; mock.toggles.startup = false;
    }
  } else if (method === "set_scope") {
    mock.scope = args[0];
  } else if (method === "bump") {
    if (args[0] === "round") mock.round_cap = Math.max(1, Math.min(50, mock.round_cap + args[1]));
    else mock.seconds = Math.max(18, Math.min(45, mock.seconds + args[1]));
  } else if (method === "toggle") {
    mock.toggles[args[0]] = !mock.toggles[args[0]];
    if (args[0] === "startup" && !mock.toggles.startup) mock.toggles.auto_exit = false;
  } else if (method === "set_glass") {
    mock.glass = {
      enabled: !!args[0],
      opacity: Number(args[1] != null ? args[1] : DEFAULT_GLASS.opacity),
      blur: Number(args[2] != null ? args[2] : DEFAULT_GLASS.blur),
      scrim: Number(args[3] != null ? args[3] : DEFAULT_GLASS.scrim),
    };
  } else if (method === "reset_ledger") {
    mock.stages = [{ name: "阶段一", ratio: 0, text: "0 / 9", state: "idle" },
      { name: "阶段二", ratio: 0, text: "0 / 3", state: "idle" },
      { name: "加油包", ratio: 0, text: "0 / 9", state: "idle" }];
    mock.pct = 0; mock.ptext = "待机中";
    appendLog("[账本] 已重置今日账本（预览模式）", "ok");
  } else if (method === "refresh_device" || method === "rescan") {
    appendLog("已刷新设备：PA2170（预览模式）");
    toast("预览模式：设备状态为模拟数据");
  } else if (method === "open_shot") {
    toast("预览模式无截屏数据");
    return { ok: false, state: mockSnapshot() };
  }
  const snap = mockSnapshot();
  apply(snap);
  return { ok: true, state: snap };
}

const act = (method, ...args) => call(method, ...args);

/* Python → JS 事件入口（兼容推送式调用；HTTP 模式下走轮询） */
window.__push = (evt) => {
  if (!evt) return;
  if (evt.type === "log") appendLog(evt.text, evt.tone);
  else if (evt.type === "state") apply(evt.state);
  else if (evt.type === "shot" && state) state.has_shot = true;
};

async function probeApi() {
  try {
    const res = await fetch("/api/state", { cache: "no-store" });
    return res.ok;
  } catch (err) {
    return false;
  }
}

async function pollEvents() {
  if (!LIVE) return;
  try {
    const res = await fetch("/api/events?since=" + SEQ, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    if (typeof data.seq === "number") SEQ = data.seq;
    (data.events || []).forEach((e) => appendLog(e.text, e.tone));
    if (data.state) apply(data.state);
  } catch (err) {
    /* 静默：服务短暂不可用不打断界面 */
  }
}

async function boot() {
  if (boot._done) return;
  boot._done = true;
  buildStatic();
  if (location.search.indexOf("pair=1") >= 0) {
    openPair();   // 调试/截图用：直接展开配对浮层
  }
  if (location.search.indexOf("glass=1") >= 0) {
    setGlassPopOpen(true);   // 调试/截图用：直接展开外观调节面板
  }
  LIVE = await probeApi();
  if (LIVE) {
    await call("get_state");
    await call("refresh_device");
    pollEvents();
    setInterval(pollEvents, 700);
  } else {
    document.title = "外星仔全自动助手（静态预览）";
    await call("get_state");   // 预览模式：直接渲染模拟数据
  }
}

if (document.readyState === "complete") boot();
else window.addEventListener("DOMContentLoaded", boot);
