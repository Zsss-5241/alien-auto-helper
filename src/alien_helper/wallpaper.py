# -*- coding: utf-8 -*-
"""自动读取 Windows 桌面壁纸与 Wallpaper Engine 当前壁纸（图片/视频/封面）。

读取策略（无需手工选图，开箱即用）：
1. 通过 Windows 注册表 ``HKCU\\Software\\WallpaperEngine`` / Steam 路径定位
   Wallpaper Engine 的 ``config.json``，提取当前显示器选中的壁纸：
   - 浏览器原生可播放的视频（H.264 / VP8 / VP9 / AV1 / WebM）：返回视频流路径，
     同时附带 ``preview.jpg`` 作为首帧封面；
   - 旧 MPEG-4 Visual (``mp4v``) 等浏览器不支持的视频，或 Scene/Web 类型壁纸：
     自动选用壁纸目录内 ``project.json`` 指定的 ``preview`` 封面图；
2. 若未安装 Wallpaper Engine，或其未开启且用户另外设置了自定义 Windows 桌面壁纸：
   读取系统当前壁纸（``SPI_GETDESKWALLPAPER`` / 注册表 / ``TranscodedWallpaper``）；
3. 若均未找到有效壁纸，返回 ``None``（界面保持纯黑极简底色，不使用默认图片）。
"""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import os
import re
import struct
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from .constants import app_data_dir

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
VIDEO_EXTS = {".mp4", ".webm", ".m4v", ".mov"}
UNSUPPORTED_VIDEO_CODECS = (b"mp4v", b"xvid", b"divx", b"dx50", b"fmp4")
PLAYABLE_VIDEO_CODECS = (b"avc1", b"avc3", b"vp08", b"vp09", b"av01", b"hvc1", b"hev1")

MIME_MAP = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".gif": "image/gif",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/mp4",
    ".webm": "video/webm",
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
}
HTML_EXTS = {".html", ".htm"}


@dataclass
class BackgroundInfo:
    kind: str          # "video" | "web" | "image"
    source: str        # "wallpaper_engine" | "windows" | "builtin"
    label: str
    path: str
    mime: str
    sig: str
    poster_path: str = ""
    poster_mime: str = ""
    note: str = ""
    subtype: str = ""  # "video" | "web" | "scene" | "mp4v_fallback" | "image" | "windows" | "builtin"
    web_entry: str = ""


def _guess_mime(path: str, default: str = "application/octet-stream") -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext in MIME_MAP:
        return MIME_MAP[ext]
    # TranscodedWallpaper 无扩展名，通过文件魔数判断图片类型
    try:
        with open(path, "rb") as f:
            head = f.read(16)
        if head.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if head.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if head.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
            return "image/webp"
        if head.startswith(b"BM"):
            return "image/bmp"
    except OSError:
        pass
    return default


def _file_sig(kind: str, source: str, path: str) -> str:
    try:
        st = os.stat(path)
        return f"{kind}:{source}:{os.path.basename(path)}:{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return f"{kind}:{source}:{path}"


def is_wallpaper_engine_running() -> bool:
    """快速检测 wallpaper32.exe / wallpaper64.exe 是否在运行。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes.wintypes as wt

        th32cs_snapprocess = 0x00000002

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(th32cs_snapprocess, 0)
        if not snap or snap == -1:
            return False
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(pe))
            while ok:
                exe = pe.szExeFile.lower()
                if exe in ("wallpaper32.exe", "wallpaper64.exe"):
                    return True
                ok = k32.Process32NextW(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
    except Exception:
        pass
    return False


def _scan_mp4_codecs(path: str) -> Set[bytes]:
    """扫描 MP4 头部与尾部 moov 原子中的常见视频编码 FourCC（只读少量字节）。"""
    found: Set[bytes] = set()
    try:
        sz = os.path.getsize(path)
        with open(path, "rb") as f:
            head = f.read(min(sz, 131072))
            chunks = [head]
            if sz > 131072:
                tail_len = min(sz, 2 * 1024 * 1024)
                f.seek(sz - tail_len)
                chunks.append(f.read(tail_len))
        blob = b"".join(chunks)
        for tag in PLAYABLE_VIDEO_CODECS + UNSUPPORTED_VIDEO_CODECS:
            if tag in blob:
                found.add(tag)
    except OSError:
        pass
    return found


def is_browser_playable_video(path: str) -> bool:
    """判断视频容器与编码能否在 Chromium <video> 中原生解码。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".webm":
        return True
    if ext not in VIDEO_EXTS:
        return False
    codecs = _scan_mp4_codecs(path)
    if any(c in codecs for c in PLAYABLE_VIDEO_CODECS):
        return True
    if any(c in codecs for c in UNSUPPORTED_VIDEO_CODECS):
        return False
    return True


def find_wallpaper_engine_config() -> Optional[str]:
    """定位本机 Wallpaper Engine 的 config.json 路径。"""
    candidates = []
    if sys.platform == "win32":
        import winreg

        for subkey, value_name in (
            (r"Software\WallpaperEngine", "installPath"),
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as k:
                    val, _ = winreg.QueryValueEx(k, value_name)
                    if val:
                        base = os.path.dirname(str(val)) if str(val).lower().endswith(".exe") else str(val)
                        candidates.append(os.path.join(base, "config.json"))
            except OSError:
                pass

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
                steam_path, _ = winreg.QueryValueEx(k, "SteamPath")
                if steam_path:
                    sp = os.path.normpath(str(steam_path))
                    candidates.append(os.path.join(sp, "steamapps", "common", "wallpaper_engine", "config.json"))
                    vdf = os.path.join(sp, "steamapps", "libraryfolders.vdf")
                    if os.path.isfile(vdf):
                        with open(vdf, "r", encoding="utf-8", errors="ignore") as f:
                            for m in re.finditer(r'"path"\s+"([^"]+)"', f.read()):
                                lib = m.group(1).replace("\\\\", "\\")
                                candidates.append(os.path.join(lib, "steamapps", "common", "wallpaper_engine", "config.json"))
        except OSError:
            pass

    for drive in ("C", "D", "E", "F"):
        for root in (
            rf"{drive}:\Program Files (x86)\Steam",
            rf"{drive}:\Program Files\Steam",
            rf"{drive}:\SteamLibrary",
            rf"{drive}:\Steam",
        ):
            candidates.append(os.path.join(root, "steamapps", "common", "wallpaper_engine", "config.json"))

    seen = set()
    for cand in candidates:
        norm = os.path.normpath(cand)
        if norm.lower() in seen:
            continue
        seen.add(norm.lower())
        if os.path.isfile(norm):
            return norm
    return None


def _pick_selected_wallpaper(data: Dict[str, Any]) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    user_hints = [os.environ.get("USERNAME", "")]
    for k in data.keys():
        if k not in user_hints and not str(k).startswith("?"):
            user_hints.append(k)

    for uname in user_hints:
        if not uname:
            continue
        sec = data.get(uname)
        if not isinstance(sec, dict):
            continue
        sel = ((sec.get("general") or {}).get("wallpaperconfig") or {}).get("selectedwallpapers")
        if not isinstance(sel, dict) or not sel:
            continue
        for mon_key in ["Monitor0"] + sorted(k for k in sel.keys() if k != "Monitor0"):
            entry = sel.get(mon_key)
            if isinstance(entry, dict) and entry.get("file"):
                return os.path.normpath(str(entry["file"]))
    return None


def _read_project_meta(folder: str) -> Dict[str, Any]:
    pj = os.path.join(folder, "project.json")
    if not os.path.isfile(pj):
        return {}
    try:
        with open(pj, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _image_dimensions(path: str) -> Tuple[int, int]:
    """快速读取图片/GIF宽高，过滤掉 160x160 等低分辨率小缩略图。"""
    try:
        from PIL import Image

        with Image.open(path) as im:
            return int(im.width), int(im.height)
    except Exception:
        return 0, 0


def _find_preview_image(folder: str, meta: Dict[str, Any]) -> str:
    candidates = []
    if meta.get("preview"):
        candidates.append(os.path.join(folder, str(meta["preview"])))
    for fn in ("preview.gif", "preview.jpg", "preview.jpeg", "preview.png", "preview.webp"):
        candidates.append(os.path.join(folder, fn))
    for p in candidates:
        norm = os.path.normpath(p)
        if os.path.isfile(norm) and os.path.splitext(norm)[1].lower() in IMAGE_EXTS:
            return norm
    return ""


def _read_pkg_json(f: Any, data_base: int, ents: Dict[str, Tuple[str, int, int]], key: str) -> Optional[Dict[str, Any]]:
    rec = ents.get(key.replace("\\", "/").lstrip("/").lower())
    if not rec or rec[2] <= 0 or rec[2] > 4_000_000:
        return None
    try:
        f.seek(data_base + rec[1])
        data = json.loads(f.read(rec[2]).decode("utf-8-sig", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _prune_bg_cache(cache_dir: str, keep: int = 20) -> None:
    try:
        files = [os.path.join(cache_dir, n) for n in os.listdir(cache_dir)]
        files = [p for p in files if os.path.isfile(p)]
        if len(files) <= keep:
            return
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for stale in files[keep:]:
            try:
                os.remove(stale)
            except OSError:
                pass
    except OSError:
        pass


def _extract_scene_pkg_image(pkg_path: str) -> str:
    """从 Wallpaper Engine scene.pkg 提取主背景高清内嵌纹理（避免使用 1:1 裁剪缩略图）。"""
    if not pkg_path or not os.path.isfile(pkg_path):
        return ""
    try:
        st = os.stat(pkg_path)
        if st.st_size < 32:
            return ""
        with open(pkg_path, "rb") as f:
            raw_vlen = f.read(4)
            if len(raw_vlen) < 4:
                return ""
            ver_len = struct.unpack("<I", raw_vlen)[0]
            if not (4 <= ver_len <= 64):
                return ""
            ver = f.read(ver_len)
            if not ver.startswith(b"PKGV"):
                return ""
            cnt = struct.unpack("<I", f.read(4))[0]
            if not (1 <= cnt <= 20000):
                return ""
            ents: Dict[str, Tuple[str, int, int]] = {}
            ordered: List[Tuple[str, int, int]] = []
            for _ in range(cnt):
                nl = struct.unpack("<I", f.read(4))[0]
                if not (1 <= nl <= 512):
                    return ""
                name = f.read(nl).decode("utf-8", "replace")
                off, sz = struct.unpack("<II", f.read(8))
                norm = name.replace("\\", "/").lstrip("/").lower()
                ents[norm] = (name, off, sz)
                ordered.append((norm, off, sz))
            data_base = f.tell()

            # 1) 优先按 scene.json 里主背景图层引用的贴图顺序检索
            prioritized: List[str] = []
            sc = _read_pkg_json(f, data_base, ents, "scene.json")
            if sc:
                for obj in sc.get("objects") or []:
                    if not isinstance(obj, dict):
                        continue
                    vis = obj.get("visible", True)
                    if vis is False or (isinstance(vis, dict) and vis.get("value") is False):
                        continue
                    model_ref = str(obj.get("image") or "")
                    if not model_ref or "/util/" in model_ref.lower():
                        continue
                    model = _read_pkg_json(f, data_base, ents, model_ref)
                    mat_ref = str((model or {}).get("material") or "")
                    mat = _read_pkg_json(f, data_base, ents, mat_ref) if mat_ref else None
                    for ps in (mat or {}).get("passes") or []:
                        for tex in (ps or {}).get("textures") or []:
                            tkey = ("materials/" + str(tex).replace("\\", "/").lstrip("/") + ".tex").lower()
                            if tkey in ents and tkey not in prioritized:
                                prioritized.append(tkey)

            # 2) 其余非遮罩/粒子贴图按体积降序补充
            others = [
                n for n, _o, _s in sorted(ordered, key=lambda x: x[2], reverse=True)
                if n.startswith("materials/")
                and n.endswith(".tex")
                and "/masks/" not in n
                and "/particle/" not in n
                and "/effects/" not in n
                and n not in prioritized
            ]

            cache_dir = os.path.join(app_data_dir(), "bg_cache")
            os.makedirs(cache_dir, exist_ok=True)
            for key in (prioritized + others)[:24]:
                orig_name, off, sz = ents[key]
                if sz < 512:
                    continue
                f.seek(data_base + off)
                head = f.read(min(sz, 256))
                if not head.startswith(b"TEXV"):
                    continue
                texb = head.find(b"TEXB")
                if texb < 0:
                    continue
                jpg_idx = head.find(b"\xff\xd8\xff", texb + 8)
                png_idx = head.find(b"\x89PNG\r\n\x1a\n", texb + 8)
                if jpg_idx >= 0 and (png_idx < 0 or jpg_idx < png_idx):
                    start_at, ext = jpg_idx, ".jpg"
                elif png_idx >= 0:
                    start_at, ext = png_idx, ".png"
                else:
                    continue

                sig_key = f"{os.path.abspath(pkg_path)}|{st.st_mtime_ns}|{st.st_size}|{orig_name}".encode("utf-8")
                out_path = os.path.join(cache_dir, hashlib.sha1(sig_key).hexdigest()[:16] + ext)
                if os.path.isfile(out_path) and os.path.getsize(out_path) > 0:
                    w, h = _image_dimensions(out_path)
                    if min(w, h) >= 480:
                        return out_path

                f.seek(data_base + off + start_at)
                img_bytes = f.read(sz - start_at)
                try:
                    from PIL import Image

                    with Image.open(io.BytesIO(img_bytes)) as im:
                        w, h = im.size
                    if min(w, h) < 480:
                        continue
                except Exception:
                    continue

                tmp_path = out_path + ".tmp"
                with open(tmp_path, "wb") as out_f:
                    out_f.write(img_bytes)
                os.replace(tmp_path, out_path)
                _prune_bg_cache(cache_dir)
                return out_path
    except Exception:
        return ""
    return ""


def resolve_wallpaper_engine(config_path: Optional[str] = None) -> Optional[BackgroundInfo]:
    """解析 Wallpaper Engine 当前选中壁纸为图片或可播视频。"""
    cfg = config_path or find_wallpaper_engine_config()
    if not cfg or not os.path.isfile(cfg):
        return None
    try:
        with open(cfg, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception:
        return None

    selected = _pick_selected_wallpaper(data)
    if not selected or not os.path.exists(selected):
        return None

    folder = os.path.dirname(selected)
    meta = _read_project_meta(folder)
    title = str(meta.get("title") or os.path.basename(folder) or "Wallpaper Engine")

    target = selected
    if os.path.basename(selected).lower() == "project.json" and meta.get("file"):
        cand = os.path.normpath(os.path.join(folder, str(meta["file"])))
        if os.path.isfile(cand):
            target = cand
    elif os.path.basename(selected).lower().endswith(".pkg") and meta.get("file"):
        cand = os.path.normpath(os.path.join(folder, str(meta["file"])))
        if os.path.isfile(cand):
            target = cand

    ext = os.path.splitext(target)[1].lower()
    wtype = str(meta.get("type") or "").strip().lower()
    poster = _find_preview_image(folder, meta)
    poster_mime = _guess_mime(poster, "image/jpeg") if poster else ""
    # 动态视频/网页加载期间若封面缩略图分辨率极低 (<480px)，不用作底层海报，避免全屏马赛克闪烁
    hi_poster = ""
    hi_poster_mime = ""
    pkg_candidate = target if os.path.splitext(target)[1].lower() == ".pkg" else os.path.join(folder, "scene.pkg")
    extracted = _extract_scene_pkg_image(pkg_candidate)
    if extracted:
        return BackgroundInfo(
            kind="image",
            source="wallpaper_engine",
            label=title,
            path=extracted,
            mime=_guess_mime(extracted, "image/jpeg"),
            sig=_file_sig("image", "we-scene-tex", extracted),
            note="已从 scene 场景包提取高清原图",
            subtype="scene",
        )

    if poster:
        pw, ph = _image_dimensions(poster)
        if min(pw, ph) >= 480:
            hi_poster = poster
            hi_poster_mime = poster_mime

    if (wtype == "web" or ext in HTML_EXTS) and os.path.isfile(target) and ext in HTML_EXTS:
        rel_entry = os.path.relpath(target, folder).replace("\\", "/")
        return BackgroundInfo(
            kind="web",
            source="wallpaper_engine",
            label=title,
            path=target,
            mime="text/html; charset=utf-8",
            sig=_file_sig("web", "we", target),
            poster_path=hi_poster,
            poster_mime=hi_poster_mime,
            subtype="web",
            web_entry=rel_entry,
        )

    if ext in VIDEO_EXTS and os.path.isfile(target):
        if is_browser_playable_video(target):
            return BackgroundInfo(
                kind="video",
                source="wallpaper_engine",
                label=title,
                path=target,
                mime=_guess_mime(target, "video/mp4"),
                sig=_file_sig("video", "we", target),
                poster_path=hi_poster,
                poster_mime=hi_poster_mime,
                subtype="video",
            )
        if poster:
            return BackgroundInfo(
                kind="image",
                source="wallpaper_engine",
                label=title,
                path=poster,
                mime=poster_mime,
                sig=_file_sig("image", "we-preview", poster),
                note="原视频为老编码(mp4v)，浏览器不支持直解，已退回封面图",
                subtype="mp4v_fallback",
            )
        return None

    if ext in IMAGE_EXTS and os.path.isfile(target):
        return BackgroundInfo(
            kind="image",
            source="wallpaper_engine",
            label=title,
            path=target,
            mime=_guess_mime(target, "image/jpeg"),
            sig=_file_sig("image", "we", target),
            subtype="image",
        )

    pkg_candidate = target if os.path.splitext(target)[1].lower() == ".pkg" else os.path.join(folder, "scene.pkg")
    extracted = _extract_scene_pkg_image(pkg_candidate)
    if extracted:
        return BackgroundInfo(
            kind="image",
            source="wallpaper_engine",
            label=title,
            path=extracted,
            mime=_guess_mime(extracted, "image/jpeg"),
            sig=_file_sig("image", "we-scene-tex", extracted),
            note="已从 scene 场景包提取高清原图",
            subtype="scene",
        )

    if poster:
        pw, ph = _image_dimensions(poster)
        low_note = f"封面仅 {pw}×{ph} 分辨率较低，" if (pw > 0 and min(pw, ph) < 480) else ""
        return BackgroundInfo(
            kind="image",
            source="wallpaper_engine",
            label=title,
            path=poster,
            mime=poster_mime,
            sig=_file_sig("image", "we-scene", poster),
            note=f"当前壁纸为 scene 场景包（无视频文件），{low_note}已展示封面图",
            subtype="scene",
        )
    return None


def resolve_windows_wallpaper() -> Optional[BackgroundInfo]:
    """读取 Windows 当前桌面壁纸（静态图片或系统缓存 TranscodedWallpaper）。"""
    if sys.platform != "win32":
        return None

    candidates = []
    try:
        buf = ctypes.create_unicode_buffer(520)
        if ctypes.windll.user32.SystemParametersInfoW(0x0073, 520, buf, 0) and buf.value:
            candidates.append(buf.value)
    except Exception:
        pass

    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
            val, _ = winreg.QueryValueEx(k, "WallPaper")
            if val:
                candidates.append(str(val))
    except OSError:
        pass

    appdata = os.environ.get("APPDATA", "")
    if appdata:
        candidates.append(os.path.join(appdata, "Microsoft", "Windows", "Themes", "TranscodedWallpaper"))

    for cand in candidates:
        norm = os.path.normpath(cand)
        if not os.path.isfile(norm):
            continue
        mime = _guess_mime(norm, "")
        if not mime.startswith("image/"):
            continue
        label = os.path.basename(norm)
        return BackgroundInfo(
            kind="image",
            source="windows",
            label="Windows 桌面壁纸" if label == "TranscodedWallpaper" else label,
            path=norm,
            mime=mime,
            sig=_file_sig("image", "win", norm),
            subtype="windows",
        )
    return None


def _is_default_windows_stock_wallpaper(info: Optional[BackgroundInfo]) -> bool:
    if info is None:
        return True
    p = info.path.replace("/", "\\").lower()
    return "\\windows\\web\\wallpaper\\" in p


def resolve_background(
    mode: str = "auto",
    *,
    builtin_fallback: Optional[str] = None,
    we_config_path: Optional[str] = None,
) -> Optional[BackgroundInfo]:
    """按策略自动解析桌面/Wallpaper Engine 背景；均不可用时返回 None（无默认图）。"""
    mode = (mode or "auto").strip().lower()
    if mode in ("none", "builtin"):
        if mode == "builtin" and builtin_fallback and os.path.isfile(builtin_fallback):
            return BackgroundInfo(
                kind="image",
                source="builtin",
                label="内置背景",
                path=os.path.normpath(builtin_fallback),
                mime=_guess_mime(builtin_fallback, "image/jpeg"),
                sig=_file_sig("image", "builtin", builtin_fallback),
            )
        return None

    if mode == "windows":
        return resolve_windows_wallpaper()

    if mode == "wallpaper_engine":
        return resolve_wallpaper_engine(we_config_path) or resolve_windows_wallpaper()

    # auto: WE 正在运行或 Windows 仍为系统默认壁纸时优先采用 WE；否则采用用户自定义的 Windows 壁纸
    we = resolve_wallpaper_engine(we_config_path)
    win = resolve_windows_wallpaper()
    if we is not None:
        if is_wallpaper_engine_running() or _is_default_windows_stock_wallpaper(win):
            return we
        return win or we
    return win
