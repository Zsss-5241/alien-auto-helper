# -*- coding: utf-8 -*-
"""内存级 Windows WinRT OCR 引擎与图像增强模块（零临时文件读写）。

通过 Pillow 对右上方紫底/渐变白字进度角标执行快速裁剪放大与白字反色二值化，
仅在建档、版本号变化、异常自愈或末尾验收时调用，日常盲跑期间零开销。
"""

import asyncio
import io
import re
import xml.etree.ElementTree as ET
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageOps

from .constants import (
    COUNT_PATTERN,
    CTA_EXCLUDE_WORDS,
    CTA_KEYWORDS,
    DONE_PAGE_WORDS,
    PHASE_NAMES,
    PNG_SIGNATURE,
)

STATUS_WORDS = ("已完成", "待解锁", "未解锁")
BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

_ocr_checked: Optional[bool] = None
_last_ocr_error: str = ""


def ocr_available() -> bool:
    global _ocr_checked, _last_ocr_error
    if _ocr_checked is not None:
        return _ocr_checked
    try:
        from winrt.windows.media.ocr import OcrEngine  # noqa: F401
        langs = list(OcrEngine.available_recognizer_languages)
        _ocr_checked = bool(langs)
        if not _ocr_checked:
            _last_ocr_error = "未检测到 Windows OCR 语言包（请安装中文语言包）"
    except Exception as exc:
        _last_ocr_error = f"{type(exc).__name__}: {exc}"
        _ocr_checked = False
    return _ocr_checked


def last_ocr_error() -> str:
    return _last_ocr_error


def _create_winrt_engine():
    from winrt.windows.globalization import Language
    from winrt.windows.media.ocr import OcrEngine

    for tag in ("zh-Hans-CN", "zh-Hans", "zh-CN"):
        eng = OcrEngine.try_create_from_language(Language(tag))
        if eng:
            return eng
    return OcrEngine.try_create_from_user_profile_languages()


async def _recognize_png_bytes(png_bytes: bytes) -> List[Dict[str, Any]]:
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    idx = png_bytes.find(PNG_SIGNATURE)
    if idx > 0:
        png_bytes = png_bytes[idx:]

    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream)
    writer.write_bytes(png_bytes)
    await writer.store_async()
    await writer.flush_async()
    stream.seek(0)

    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    eng = _create_winrt_engine()
    if not eng:
        return []
    result = await eng.recognize_async(bitmap)

    rows: List[Dict[str, Any]] = []
    for line in result.lines:
        words = list(line.words)
        if not words:
            continue
        x1 = min(w.bounding_rect.x for w in words)
        y1 = min(w.bounding_rect.y for w in words)
        x2 = max(w.bounding_rect.x + w.bounding_rect.width for w in words)
        y2 = max(w.bounding_rect.y + w.bounding_rect.height for w in words)
        rows.append({
            "text": line.text,
            "norm": re.sub(r"\s+", "", line.text),
            "x1": int(x1),
            "y1": int(y1),
            "x2": int(x2),
            "y2": int(y2),
            "cx": int((x1 + x2) / 2),
            "cy": int((y1 + y2) / 2),
        })
    return rows


async def _recognize_rgba_bitmap(rgba_img: Image.Image) -> List[str]:
    """将 Pillow RGBA 图像送入 WinRT OcrEngine，返回识别行文本列表。"""
    from winrt.windows.graphics.imaging import (
        BitmapAlphaMode,
        BitmapPixelFormat,
        SoftwareBitmap,
    )

    eng = _create_winrt_engine()
    if not eng:
        return []
    if rgba_img.mode != "RGBA":
        rgba_img = rgba_img.convert("RGBA")
    # 对于灰度黑白图 R==G==B，RGBA 与 BGRA 字节完全等价
    bmp = SoftwareBitmap.create_copy_from_buffer(
        rgba_img.tobytes(),
        BitmapPixelFormat.BGRA8,
        rgba_img.width,
        rgba_img.height,
        BitmapAlphaMode.PREMULTIPLIED,
    )
    res = await eng.recognize_async(bmp)
    return [line.text for line in res.lines]


def _is_badge_text(norm: str) -> bool:
    return bool(COUNT_PATTERN.search(norm) or any(w in norm for w in STATUS_WORDS))


def find_missing_badge_anchors(rows: List[Dict[str, Any]]) -> List[Tuple[int, int, str]]:
    """找出已识别出阶段标题但漏掉了右侧进度数字角标的阶段位置。"""
    anchors: List[Tuple[int, int, str]] = []
    seen = set()
    for r in rows:
        for name in PHASE_NAMES:
            if r["norm"].startswith(name) and name not in seen:
                seen.add(name)
                anchors.append((r["y1"], r["y2"], name))
                break
    if not anchors:
        return []
    prog = parse_progress_from_rows(rows)
    missing = []
    for y1, y2, name in anchors:
        info = prog.get(name) or {}
        if not info.get("done") and not info.get("locked") and info.get("cur") is None:
            missing.append((y1, y2, name))
    return missing


async def _recognize_missing_badges(png_bytes: bytes, anchors: List[Tuple[int, int, str]]) -> List[Dict[str, Any]]:
    """对漏识别的右上角紫底白字角标（如 0 / 9）做 3x 放大与纯白反色二值化识别。"""
    idx = png_bytes.find(PNG_SIGNATURE)
    if idx > 0:
        png_bytes = png_bytes[idx:]
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    width, height = img.size
    extra_rows: List[Dict[str, Any]] = []

    for y1, y2, _name in anchors:
        h_title = max(24, y2 - y1)
        x0 = int(width * 0.64)
        y0 = max(0, y1 - int(h_title * 2.0))
        y_end = min(height, y1 + int(h_title * 1.1))
        crop = img.crop((x0, y0, width, y_end))
        if crop.width < 4 or crop.height < 4:
            continue

        crop_3x = crop.resize((crop.width * 3, crop.height * 3), Image.Resampling.LANCZOS)
        r_bin, g_bin, b_bin = (
            ch.point(lambda v: 255 if v > 180 else 0) for ch in crop_3x.split()
        )
        white_mask = ImageChops.darker(ImageChops.darker(r_bin, g_bin), b_bin)
        bw_rgba = ImageOps.invert(white_mask).convert("RGBA")

        texts = await _recognize_rgba_bitmap(bw_rgba)
        if not any(_is_badge_text(re.sub(r"\s+", "", t)) for t in texts):
            # 备选：直接识别 3x 彩色图转灰度的反色结果
            gray_inv = ImageOps.invert(crop_3x.convert("L")).convert("RGBA")
            texts.extend(await _recognize_rgba_bitmap(gray_inv))

        for t in texts:
            norm = re.sub(r"\s+", "", t)
            if _is_badge_text(norm):
                extra_rows.append({
                    "text": t,
                    "norm": norm,
                    "x1": x0,
                    "y1": y1,
                    "x2": width,
                    "y2": y2,
                    "cx": (x0 + width) // 2,
                    "cy": (y1 + y2) // 2,
                })
                break
    return extra_rows


def read_png_bytes(png_bytes: bytes) -> List[Dict[str, Any]]:
    """直接从内存 PNG 字节流识别屏幕文本及位置；自动补识漏掉的阶段角标。"""
    if not png_bytes or not ocr_available():
        return []
    try:
        rows = asyncio.run(_recognize_png_bytes(png_bytes))
    except Exception:
        return []
    if not rows:
        return []
    missing = find_missing_badge_anchors(rows)
    if missing:
        try:
            extra = asyncio.run(_recognize_missing_badges(png_bytes, missing))
            if extra:
                rows.extend(extra)
        except Exception:
            pass
    return rows


# ------------------------------------------------------------------ 语义解析（兼容 OCR 与 XML）
def parse_uiautomator_xml(xml: str) -> List[Dict[str, Any]]:
    if not xml or "<hierarchy" not in xml:
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    rows: List[Dict[str, Any]] = []
    for node in root.iter("node"):
        m = BOUNDS_RE.match(node.get("bounds") or "")
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        t = (node.get("text") or node.get("content-desc") or "").strip()
        if not t:
            continue
        rows.append({
            "text": t,
            "norm": re.sub(r"\s+", "", t),
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "cx": (x1 + x2) // 2,
            "cy": (y1 + y2) // 2,
        })
    return rows


def merge_same_line(rows: List[Dict[str, Any]], dy: int = 26, gap: int = 240) -> List[Dict[str, Any]]:
    """拼接同一水平线内被 OCR 拆散的按钮文字片段。"""
    merged: List[Dict[str, Any]] = []
    for r in sorted(rows, key=lambda x: (x["cy"], x["x1"])):
        if merged:
            last = merged[-1]
            if abs(r["cy"] - last["cy"]) <= dy and 0 <= (r["x1"] - last["x2"]) < gap:
                last["norm"] += r["norm"]
                last["text"] += " " + r["text"]
                last["x1"] = min(last["x1"], r["x1"])
                last["x2"] = max(last["x2"], r["x2"])
                last["y1"] = min(last["y1"], r["y1"])
                last["y2"] = max(last["y2"], r["y2"])
                last["cx"] = (last["x1"] + last["x2"]) // 2
                last["cy"] = (last["y1"] + last["y2"]) // 2
                continue
        merged.append(dict(r))
    return merged


def find_cta_row(rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """定位主按钮「点广告 领时长」并返回带 bounding box 的行。"""
    merged = merge_same_line(rows)
    for kw in CTA_KEYWORDS:
        for r in merged:
            n = r["norm"]
            if kw not in n:
                continue
            if any(bad in n for bad in CTA_EXCLUDE_WORDS):
                continue
            if len(n) > 16:
                continue
            return r
    return None


def has_done_banner(rows: List[Dict[str, Any]]) -> Optional[str]:
    for r in rows:
        for w in DONE_PAGE_WORDS:
            if w in r["norm"]:
                return r["text"]
    return None


def parse_progress_from_rows(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """从 OCR 行或 uiautomator 行提取阶段一 / 阶段二 / 加油包的进度状态。"""
    anchors: List[Tuple[int, str]] = []
    for r in rows:
        for name in PHASE_NAMES:
            if r["norm"].startswith(name) and not any(a[1] == name for a in anchors):
                anchors.append((r["y1"], name))
    if not anchors:
        return {}
    anchors.sort()

    out: Dict[str, Dict[str, Any]] = {}
    for i, (y, name) in enumerate(anchors):
        lo = (anchors[i - 1][0] + y) // 2 if i > 0 else -1
        hi = (y + anchors[i + 1][0]) // 2 if i + 1 < len(anchors) else 10**9
        info: Dict[str, Any] = {"done": False, "locked": False, "cur": None, "total": None}
        for r in rows:
            if not (lo <= r["y1"] < hi):
                continue
            n = r["norm"]
            if "已完成" in n:
                info["done"] = True
            if "待解锁" in n or "未解锁" in n:
                info["locked"] = True
            m = COUNT_PATTERN.search(n)
            if m and info["cur"] is None:
                info["cur"], info["total"] = int(m.group(1)), int(m.group(2))
        out[name] = info
    return out


# ------------------------------------------------------------------ 进度计算辅助
def all_stages_done(prog: Dict[str, Any]) -> bool:
    if not prog:
        return False
    return all(bool((prog.get(n) or {}).get("done")) for n in PHASE_NAMES)


def any_stage_locked(prog: Dict[str, Any]) -> bool:
    if not prog:
        return False
    return any(bool((prog.get(n) or {}).get("locked")) for n in PHASE_NAMES)


def extract_targets(prog: Dict[str, Any], base_targets: Dict[str, int]) -> Dict[str, int]:
    merged = dict(base_targets)
    for n in PHASE_NAMES:
        tot = (prog.get(n) or {}).get("total")
        if tot:
            merged[n] = int(tot)
    return merged


def remaining_all_stages(prog: Dict[str, Any], targets: Dict[str, int]) -> Optional[int]:
    if not prog:
        return None
    total_rem = 0
    for n in PHASE_NAMES:
        info = prog.get(n)
        if not info:
            return None
        if info.get("done"):
            continue
        tot = int(info.get("total") or targets.get(n, 0))
        if info.get("cur") is not None:
            total_rem += max(0, tot - int(info["cur"]))
        elif info.get("locked"):
            total_rem += max(0, tot)
        else:
            return None
    return total_rem


def current_stage_remaining(prog: Dict[str, Any], targets: Dict[str, int]) -> Tuple[str, Optional[int]]:
    """返回第一个未完成阶段的名称及该阶段还剩几条。全部完成返回 ("", 0)。"""
    for n in PHASE_NAMES:
        info = prog.get(n)
        if not info or info.get("done"):
            continue
        tot = int(info.get("total") or targets.get(n, 0))
        if info.get("cur") is not None:
            return n, max(0, tot - int(info["cur"]))
        if info.get("locked"):
            return n, 0
        return n, None
    return "", 0


def remaining_current_stage(prog: Dict[str, Any], targets: Dict[str, int]) -> Optional[int]:
    return current_stage_remaining(prog, targets)[1]


def draw_cta_crosshair(
    png_bytes: bytes,
    cta_xy: Optional[Tuple[int, int]],
) -> Image.Image:
    """在截图上叠加识别到的 CTA 按钮定位圆圈与十字准星，返回 RGB 图像。"""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    if cta_xy:
        draw = ImageDraw.Draw(img)
        cx, cy = int(cta_xy[0]), int(cta_xy[1])
        r = 26
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(82, 94, 219), width=5)
        draw.line((cx - r - 12, cy, cx + r + 12, cy), fill=(242, 184, 75), width=3)
        draw.line((cx, cy - r - 12, cx, cy + r + 12), fill=(242, 184, 75), width=3)
    return img


def annotate_shot_png(png_bytes: bytes, cta_xy: Optional[Tuple[int, int]]) -> bytes:
    """生成带 CTA 标定准星叠加层的 PNG 字节流（无坐标时原样返回）。"""
    if not png_bytes or not cta_xy:
        return png_bytes
    img = draw_cta_crosshair(png_bytes, cta_xy)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def format_progress_summary(prog: Dict[str, Any], targets: Dict[str, int]) -> str:
    parts = []
    for n in PHASE_NAMES:
        info = prog.get(n)
        if not info:
            parts.append(f"{n} ?")
            continue
        tot = int(info.get("total") or targets.get(n, 0))
        if info.get("done"):
            cur = info.get("cur") if info.get("cur") is not None else tot
            parts.append(f"{n} {cur}/{tot}✓")
        elif info.get("locked"):
            parts.append(f"{n} 待解锁")
        elif info.get("cur") is not None:
            parts.append(f"{n} {info['cur']}/{tot}(剩{max(0, tot - int(info['cur']))})")
        else:
            parts.append(f"{n} ?")
    return " | ".join(parts)
