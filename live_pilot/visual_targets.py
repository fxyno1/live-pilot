"""Frame-scoped OCR references and explicit conversion of model image points."""
from __future__ import annotations

import io
import json
from collections import Counter
from typing import Any, Optional, Tuple

from PIL import Image, ImageDraw


def encode_jpeg_resized(image_or_frame: Any, *, max_edge: int = 640, quality: int = 58) -> bytes:
    """Encode a PIL Image or frame object to a compact resized RGB JPEG without mutating the source."""
    img = getattr(image_or_frame, "image", image_or_frame)
    if img is None:
        if hasattr(image_or_frame, "get_vlm_jpeg"):
            try:
                return bytes(image_or_frame.get_vlm_jpeg(max_edge=max_edge, quality=quality))
            except TypeError:
                return bytes(image_or_frame.get_vlm_jpeg(max_edge=max_edge))
            except Exception:
                return b""
        return b""
    try:
        rgb = img.convert("RGB") if getattr(img, "mode", "") != "RGB" else img.copy()
        w, h = rgb.size
        if w <= 0 or h <= 0:
            return b""
        edge = max(w, h)
        if max_edge > 0 and edge > max_edge:
            scale = float(max_edge) / float(edge)
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR", 2)
            rgb = rgb.resize((nw, nh), resample)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=int(quality), optimize=True)
        return buf.getvalue()
    except Exception:
        return b""


def annotate_click_crosshair_jpeg(
    vlm_jpeg_bytes: bytes,
    record: Any,
    click_xy: Tuple[int, int],
    *,
    quality: int = 84,
) -> Tuple[bytes, Optional[Tuple[int, int]]]:
    """Draw a high-contrast hollow red crosshair on an in-memory copy of `vlm_jpeg_bytes`.

    Never mutates `record`, `record.frame`, or the original `vlm_jpeg_bytes`.
    Returns `(annotated_jpeg_bytes, (thumb_x, thumb_y))`, or `(vlm_jpeg_bytes, None)` if out of bounds.
    """
    if not vlm_jpeg_bytes or record is None or not click_xy or len(click_xy) != 2:
        return vlm_jpeg_bytes, None
    rw = int(getattr(record, "width", 0) or 0)
    rh = int(getattr(record, "height", 0) or 0)
    ox = int(getattr(record, "origin_x", 0) or 0)
    oy = int(getattr(record, "origin_y", 0) or 0)
    if rw <= 0 or rh <= 0:
        return vlm_jpeg_bytes, None
    try:
        cx, cy = int(click_xy[0]), int(click_xy[1])
    except (TypeError, ValueError):
        return vlm_jpeg_bytes, None
    if not (ox <= cx < ox + rw and oy <= cy < oy + rh):
        return vlm_jpeg_bytes, None
    try:
        with Image.open(io.BytesIO(vlm_jpeg_bytes)) as src:
            img = src.convert("RGB")
        tw, th = img.size
        if tw <= 0 or th <= 0:
            return vlm_jpeg_bytes, None
        tx = max(0, min(tw - 1, int(round((cx - ox) * float(tw) / float(rw)))))
        ty = max(0, min(th - 1, int(round((cy - oy) * float(th) / float(rh)))))

        draw = ImageDraw.Draw(img)
        r = 9
        arm = 15
        gap = 3
        halo = (255, 255, 255)
        red = (239, 68, 68)
        # White outer halo so the crosshair stays crisp over dark backgrounds while leaving center pixel clear
        draw.ellipse((tx - r - 1, ty - r - 1, tx + r + 1, ty + r + 1), outline=halo, width=3)
        for seg in (
            (tx - arm, ty, tx - gap, ty),
            (tx + gap, ty, tx + arm, ty),
            (tx, ty - arm, tx, ty - gap),
            (tx, ty + gap, tx, ty + arm),
        ):
            draw.line(seg, fill=halo, width=4)
        # Vivid red hollow ring + crosshair ticks (center 5x5 remains unobstructed)
        draw.ellipse((tx - r, ty - r, tx + r, ty + r), outline=red, width=2)
        for seg in (
            (tx - arm, ty, tx - gap, ty),
            (tx + gap, ty, tx + arm, ty),
            (tx, ty - arm, tx, ty - gap),
            (tx, ty + gap, tx, ty + arm),
        ):
            draw.line(seg, fill=red, width=2)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=int(quality), optimize=True)
        return buf.getvalue(), (tx, ty)
    except Exception:
        return vlm_jpeg_bytes, None


def overlay_coordinate_grid_jpeg(
    vlm_jpeg_bytes: bytes,
    *,
    step: int = 100,
    quality: int = 86,
) -> bytes:
    """Draw a subtle translucent 0..1000 coordinate ruler grid on an in-memory copy of `vlm_jpeg_bytes`.

    Used ONLY on temporary copies sent to `locate_icon` so VLMs can read precise normalized
    coordinates on wide/high-DPI screens without lateral drift. Never mutates source bytes,
    cached frames, or OCR inputs.
    """
    if not vlm_jpeg_bytes:
        return vlm_jpeg_bytes
    try:
        with Image.open(io.BytesIO(vlm_jpeg_bytes)) as src:
            base = src.convert("RGBA")
        tw, th = base.size
        if tw < 200 or th < 120:
            return vlm_jpeg_bytes
        overlay = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        grid_step = max(50, min(250, int(step)))
        # Adapt step on smaller thumbnails so numeric labels never collide into a solid bar
        if tw < 420 or th < 240:
            grid_step = max(grid_step, 200)
        line_col = (14, 165, 233, 64)
        tick_col = (14, 165, 233, 160)
        bg_pill = (15, 23, 42, 130)
        txt_col = (248, 250, 252, 225)
        for v in range(grid_step, 1000, grid_step):
            gx = max(0, min(tw - 1, int(round(v * tw / 1000.0))))
            gy = max(0, min(th - 1, int(round(v * th / 1000.0))))
            draw.line((gx, 0, gx, th - 1), fill=line_col, width=1)
            draw.line((0, gy, tw - 1, gy), fill=line_col, width=1)
            lbl = str(v)
            # Compact top X ticks + left Y ticks; hairline-only on bottom/right edges so taskbar & bottom corner icons stay clear
            draw.rectangle((max(0, gx - 10), 0, min(tw - 1, gx + 12), 11), fill=bg_pill)
            draw.text((max(1, gx - 8), 1), lbl, fill=txt_col)
            draw.line((gx, max(0, th - 5), gx, th - 1), fill=tick_col, width=2)
            draw.rectangle((0, max(0, gy - 5), 21, min(th - 1, gy + 6)), fill=bg_pill)
            draw.text((2, max(0, gy - 4)), lbl, fill=txt_col)
            draw.line((max(0, tw - 5), gy, tw - 1, gy), fill=tick_col, width=2)
        merged = Image.alpha_composite(base, overlay).convert("RGB")
        buf = io.BytesIO()
        merged.save(buf, format="JPEG", quality=int(quality), optimize=True)
        return buf.getvalue()
    except Exception:
        return vlm_jpeg_bytes


def image_size(record):
    if record is None:
        return None
    cached = getattr(record, "vlm_size", None)
    if isinstance(cached, (tuple, list)) and len(cached) == 2 and cached[0] > 0 and cached[1] > 0:
        return (int(cached[0]), int(cached[1]))
    if not getattr(record, "vlm_jpeg_bytes", None):
        return None
    try:
        with Image.open(io.BytesIO(record.vlm_jpeg_bytes)) as img:
            size = (int(img.size[0]), int(img.size[1]))
        try:
            record.vlm_size = size
        except Exception:
            pass
        return size
    except (OSError, TypeError):
        return None


def _region_tag(record, xy) -> str:
    w = int(getattr(record, "width", 0) or 0)
    h = int(getattr(record, "height", 0) or 0)
    if w <= 0 or h <= 0 or not xy or len(xy) != 2:
        return ""
    u = int(xy[0]) - int(getattr(record, "origin_x", 0) or 0)
    v = int(xy[1]) - int(getattr(record, "origin_y", 0) or 0)
    row = "上" if v < h / 3 else ("中" if v < 2 * h / 3 else "下")
    col = "左" if u < w / 3 else ("中" if u < 2 * w / 3 else "右")
    return row + col


def _nearest_context(elements, idx: int, xy, own_text: str) -> str:
    if not xy or len(xy) != 2:
        return ""
    tx, ty = int(xy[0]), int(xy[1])
    best_dist = float("inf")
    best_txt = ""
    for j, other in enumerate(elements):
        if j == idx:
            continue
        ot = str(other.get("text") or "").strip()
        oxy = other.get("xy")
        if not ot or not oxy or len(oxy) != 2 or ot == own_text:
            continue
        dx = int(oxy[0]) - tx
        dy = int(oxy[1]) - ty
        # Strongly favor same-row neighbors, then nearby vertical context
        dist = (dx * dx + (dy * 2.5) ** 2) ** 0.5
        if dist < best_dist and dist <= 480.0:
            best_dist = dist
            best_txt = ot[:18]
    return best_txt


def target_list(record, limit=42):
    if record is None:
        return []
    raw_els = [
        e for e in ((getattr(record, "ocr_elements", None) or [])[:limit])
        if isinstance(e, dict) and e.get("text") and e.get("xy")
    ]
    counts = Counter(str(e["text"])[:40] for e in raw_els)
    out = []
    for i, e in enumerate(raw_els, 1):
        txt = str(e["text"])[:40]
        item = {"ref": f"{record.frame_id}.{i}", "t": txt, "xy": list(e["xy"])}
        if counts[txt] > 1:
            reg = _region_tag(record, e["xy"])
            if reg:
                item["reg"] = reg
            ctx = _nearest_context(raw_els, i - 1, e["xy"], str(e["text"]).strip())
            if ctx:
                item["ctx"] = ctx
            bbox = e.get("bbox")
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                item["bbox"] = [int(v) for v in bbox]
        out.append(item)
    return out


def frame_hint(record):
    if record is None:
        return ""
    size = image_size(record)
    msg = f"桌面原点({record.origin_x},{record.origin_y})，原图{record.width}×{record.height}。"
    if size:
        msg += f"所见缩略图{size[0]}×{size[1]}，图上取点传 space=image。"
    targets = target_list(record)
    if targets:
        msg += "文字目标优先用 target_ref 传对应 ref，xy 已是桌面坐标（重名项已附 reg/ctx/bbox 供区分）。" + json.dumps(
            targets, ensure_ascii=False, separators=(",", ":"))
    return msg


def _parse_int_coord(val: Any) -> int:
    if isinstance(val, bool) or isinstance(val, float):
        raise ValueError("missing_or_invalid_point")
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s or "." in s:
            raise ValueError("missing_or_invalid_point")
        return int(s)
    raise ValueError("missing_or_invalid_point")


def resolve_click(record: Any, args: dict, *, typing=False) -> dict:
    """Resolve before the usual batch, stale-coordinate, target and input checks.

    Never infer a scale from the magnitude of a coordinate, or auto-pick a
    similarly named target. Only the model selects a specific OCR reference.
    """
    result = dict(args)
    ref = result.pop("target_ref", None)
    space = result.pop("space", None)
    if ref is not None:
        if space not in (None, "desktop"):
            raise ValueError("conflicting_coordinate_space")
        targets = {v["ref"]: v for v in target_list(record)}
        if not isinstance(ref, str) or ref not in targets:
            raise ValueError("stale_or_unknown_target_ref")
        result["x"], result["y"] = targets[ref]["xy"]
        result.setdefault("label", targets[ref]["t"])
        return result
    if space not in (None, "desktop", "image"):
        raise ValueError("invalid_coordinate_space")
    try:
        x = _parse_int_coord(args["x"])
        y = _parse_int_coord(args["y"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("missing_or_invalid_point") from None
    result["x"], result["y"] = x, y
    if space == "image":
        size = image_size(record)
        if not size or not (0 <= x < size[0] and 0 <= y < size[1]):
            raise ValueError("invalid_image_point")
        result["x"] = record.origin_x + int((x + 0.5) * record.width / size[0])
        result["y"] = record.origin_y + int((y + 0.5) * record.height / size[1])
        return result
    if space == "desktop" or record is None:
        return result

    size = image_size(record)
    ox = int(getattr(record, "origin_x", 0) or 0)
    oy = int(getattr(record, "origin_y", 0) or 0)
    rw = int(getattr(record, "width", 0) or 0)
    rh = int(getattr(record, "height", 0) or 0)
    in_desktop = (ox <= x < ox + rw) and (oy <= y < oy + rh) if (rw > 0 and rh > 0) else True
    # Multi-monitor negative/shifted origin guard: unmarked coordinates outside the captured
    # desktop bounds that fall cleanly inside thumbnail [0..size) are likely thumbnail coords!
    if size and not in_desktop and (0 <= x < size[0] and 0 <= y < size[1]):
        raise ValueError("ambiguous_coordinate_space")

    if typing:
        return result

    # For legacy unmarked clicks, ask for a new decision on text-rich scaled frames
    # where a blank point could be a thumbnail coordinate.
    elements = record.ocr_elements or []
    if len(elements) < 5:
        return result
    for e in elements:
        box = e.get("bbox")
        if box and len(box) == 4 and box[0] - 5 <= x <= box[2] + 5 and box[1] - 5 <= y <= box[3] + 5:
            return result
    if not size or size == (rw, rh) or not (0 <= x < size[0] and 0 <= y < size[1]):
        return result
    image = getattr(record.frame, "image", None)
    u, v = x - ox, y - oy
    if image is not None and 0 <= u < rw and 0 <= v < rh:
        patch = image.crop((max(0, u - 12), max(0, v - 12), min(rw, u + 13), min(rh, v + 13)))
        lo, hi = patch.convert("L").getextrema()
        if hi - lo < 10:
            raise ValueError("ambiguous_blank_point")
    return result


def resolve_scroll(record: Any, args: dict) -> dict:
    """Resolve optional `scroll_at` target_ref / (x, y) with explicit coordinate-space conversion.

    - Omitting both `x`/`y` and `target_ref` leaves coordinates unset so caller scrolls window/screen center.
    - `target_ref` maps to that OCR item's exact desktop center.
    - `space="image"` converts thumbnail coordinates into exact desktop pixels.
    - Unmarked `(x, y)` on a scaled VLM thumbnail inside thumbnail bounds raises `ambiguous_coordinate_space`
      instead of silently scrolling the wrong corner on HiDPI (e.g. 2560x1600 / 4K) screens!
    """
    result = dict(args)
    ref = result.get("target_ref")
    has_xy = result.get("x") is not None or result.get("y") is not None
    if ref is not None:
        return resolve_click(record, result, typing=False)
    if not has_xy:
        result.pop("space", None)
        result.pop("target_ref", None)
        return result
    space = result.pop("space", None)
    if space not in (None, "desktop", "image"):
        raise ValueError("invalid_coordinate_space")
    try:
        x = _parse_int_coord(args["x"])
        y = _parse_int_coord(args["y"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("missing_or_invalid_point") from None
    result["x"], result["y"] = x, y
    if space == "image":
        size = image_size(record)
        if not size or not (0 <= x < size[0] and 0 <= y < size[1]):
            raise ValueError("invalid_image_point")
        result["x"] = record.origin_x + int((x + 0.5) * record.width / size[0])
        result["y"] = record.origin_y + int((y + 0.5) * record.height / size[1])
        return result
    if space == "desktop" or record is None:
        return result
    size = image_size(record)
    rw = int(getattr(record, "width", 0) or 0)
    rh = int(getattr(record, "height", 0) or 0)
    if size and rw > 0 and rh > 0 and size != (rw, rh) and (0 <= x < size[0] and 0 <= y < size[1]):
        # Allow unmarked exact OCR desktop hits; otherwise require explicit space on scaled screens!
        for e in (getattr(record, "ocr_elements", None) or ()):
            box = e.get("bbox")
            if box and len(box) == 4 and box[0] - 5 <= x <= box[2] + 5 and box[1] - 5 <= y <= box[3] + 5:
                return result
        raise ValueError("ambiguous_coordinate_space")
    return result


def resolve_drag(record: Any, args: dict) -> dict:
    """Resolve `drag` start/end coordinates with `space='image'` or `space='desktop'`."""
    result = dict(args)
    space = result.pop("space", None)
    if space not in (None, "desktop", "image"):
        raise ValueError("invalid_coordinate_space")
    try:
        x0 = _parse_int_coord(args["x0"])
        y0 = _parse_int_coord(args["y0"])
        x1 = _parse_int_coord(args["x1"])
        y1 = _parse_int_coord(args["y1"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ValueError("missing_or_invalid_point") from None
    result["x0"], result["y0"], result["x1"], result["y1"] = x0, y0, x1, y1
    if space == "image":
        size = image_size(record)
        if not size or not (0 <= x0 < size[0] and 0 <= y0 < size[1] and 0 <= x1 < size[0] and 0 <= y1 < size[1]):
            raise ValueError("invalid_image_point")
        result["x0"] = record.origin_x + int((x0 + 0.5) * record.width / size[0])
        result["y0"] = record.origin_y + int((y0 + 0.5) * record.height / size[1])
        result["x1"] = record.origin_x + int((x1 + 0.5) * record.width / size[0])
        result["y1"] = record.origin_y + int((y1 + 0.5) * record.height / size[1])
        return result
    if space == "desktop" or record is None:
        return result
    size = image_size(record)
    rw = int(getattr(record, "width", 0) or 0)
    rh = int(getattr(record, "height", 0) or 0)
    if size and rw > 0 and rh > 0 and size != (rw, rh):
        if 0 <= x0 < size[0] and 0 <= y0 < size[1] and 0 <= x1 < size[0] and 0 <= y1 < size[1]:
            raise ValueError("ambiguous_coordinate_space")
    return result
