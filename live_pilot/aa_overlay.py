"""
Per-pixel alpha anti-aliased rendering engine for Live Pilot P2 (Path A).

Upgrades the white triangle pointer, soft shadow, coral-red hand-drawn
stroke circles, and pill captions from jagged 1-bit Tk colorkey (`#010203`) transparency to
4x-supersampled PIL RGBA + Win32 `UpdateLayeredWindow` (`ULW_ALPHA`), while preserving:
- Fixed cursor hotspot and overlay layout
- Click-through (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`)
- Screenshot exclusion (`WDA_EXCLUDEFROMCAPTURE`)
- Automatic graceful fallback to Tk Canvas whenever layered-window APIs are unavailable.
"""

from __future__ import annotations

from collections import OrderedDict
import ctypes
import ctypes.wintypes
import math
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .pilot_cursor_engine import render_pilot_cursor_rgba

_ULW_ALPHA = 0x00000002
_AC_SRC_OVER = 0x00
_AC_SRC_ALPHA = 0x01
_WS_EX_LAYERED = 0x00080000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_GWL_EXSTYLE = -20
_WDA_EXCLUDEFROMCAPTURE = 0x00000011


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.wintypes.DWORD),
        ("biWidth", ctypes.wintypes.LONG),
        ("biHeight", ctypes.wintypes.LONG),
        ("biPlanes", ctypes.wintypes.WORD),
        ("biBitCount", ctypes.wintypes.WORD),
        ("biCompression", ctypes.wintypes.DWORD),
        ("biSizeImage", ctypes.wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.wintypes.LONG),
        ("biYPelsPerMeter", ctypes.wintypes.LONG),
        ("biClrUsed", ctypes.wintypes.DWORD),
        ("biClrImportant", ctypes.wintypes.DWORD),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


_CURSOR_BGRA_CACHE: "OrderedDict[Tuple[float, float, Optional[float], float, int], Tuple[bytes, Tuple[int, int], Tuple[int, int]]]" = OrderedDict()
_CURSOR_CACHE_MAX = 384
_ANN_STATIC_CACHE: Dict[Tuple[Any, ...], Tuple[bytes, Tuple[int, int], Tuple[int, int]]] = {}


def render_aa_cursor_rgba(
    *,
    angle_rad: float = 0.0,
    scale: float = 1.0,
    click_ring_prog: Optional[float] = None,
    press_amount: float = 0.0,
    ss: int = 4,
) -> Tuple[Image.Image, Tuple[int, int]]:
    """Render Live Pilot's supersampled per-pixel alpha triangle cursor with soft shadow and click feedback.

    Returns `(rgba_image, hotspot_xy)` where `hotspot_xy` aligns the arrow tip to exact screen coords.
    """
    return render_pilot_cursor_rgba(
        angle_rad=angle_rad,
        scale=scale,
        click_ring_prog=click_ring_prog,
        press_amount=press_amount,
        ss=ss,
    )


def render_aa_cursor_bgra_cached(
    *,
    angle_rad: float = 0.0,
    scale: float = 1.0,
    click_ring_prog: Optional[float] = None,
    press_amount: float = 0.0,
    ss: int = 4,
) -> Tuple[bytes, Tuple[int, int], Tuple[int, int]]:
    """Quantized LRU cache for AA cursor premultiplied BGRA sprites (eliminates per-frame re-rasterization)."""
    q_angle = round(float(angle_rad) / 0.02) * 0.02
    q_scale = round(float(scale) / 0.02) * 0.02
    q_ring = None if click_ring_prog is None else round(max(0.0, min(1.0, float(click_ring_prog))) / 0.04) * 0.04
    q_press = round(max(0.0, min(1.0, float(press_amount))) / 0.05) * 0.05
    key = (round(q_angle, 3), round(q_scale, 3), None if q_ring is None else round(q_ring, 3), round(q_press, 3), int(ss))
    hit = _CURSOR_BGRA_CACHE.get(key)
    if hit is not None:
        _CURSOR_BGRA_CACHE.move_to_end(key)
        return hit
    img, hot = render_aa_cursor_rgba(
        angle_rad=key[0],
        scale=key[1],
        click_ring_prog=key[2],
        press_amount=key[3],
        ss=key[4],
    )
    entry = (_rgba_to_premultiplied_bgra(img), img.size, hot)
    _CURSOR_BGRA_CACHE[key] = entry
    while len(_CURSOR_BGRA_CACHE) > _CURSOR_CACHE_MAX:
        _CURSOR_BGRA_CACHE.popitem(last=False)
    return entry


def render_aa_annotation_rgba(
    points: Sequence[Tuple[float, float]],
    *,
    color_hex: str = "#F0543E",
    width: float = 4.0,
    ss: int = 2,
    fast_anim: bool = False,
) -> Tuple[Optional[Image.Image], Tuple[int, int]]:
    """Render an anti-aliased coral-red hand-drawn stroke onto a tight RGBA sprite with origin offset.

    When `fast_anim=True` (intermediate animation frames), uses lightweight offset shadow + BILINEAR
    downsample to stay comfortably inside a 60 FPS (16.67 ms) live presentation budget; final resting
    frames use full GaussianBlur + LANCZOS and are cached statically.
    """
    if len(points) < 2:
        return None, (0, 0)
    rgb = (240, 84, 62)
    h = color_hex.lstrip("#")
    if len(h) == 6:
        try:
            rgb = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except Exception:
            pass
    pad = int(round(width * 2.5 + 8))
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    ox = int(math.floor(min(xs))) - pad
    oy = int(math.floor(min(ys))) - pad
    w = max(16, int(math.ceil(max(xs))) - ox + pad)
    h_px = max(16, int(math.ceil(max(ys))) - oy + pad)

    eff_ss = 1 if fast_anim else max(1, int(ss))
    hi = Image.new("RGBA", (w * eff_ss, h_px * eff_ss), (0, 0, 0, 0))
    pts_hi = [((p[0] - ox) * eff_ss, (p[1] - oy) * eff_ss) for p in points]

    if fast_anim:
        # Single-pass offset shadow avoids expensive full-bbox GaussianBlur during 60 FPS stroke draw
        d = ImageDraw.Draw(hi)
        d.line(
            [(x, y + 1.5) for x, y in pts_hi],
            fill=(0, 0, 0, 75),
            width=max(2, int(round(width + 1.6))),
            joint="curve",
        )
    else:
        sh = Image.new("RGBA", hi.size, (0, 0, 0, 0))
        ImageDraw.Draw(sh).line(
            [(x, y + 1.5 * eff_ss) for x, y in pts_hi],
            fill=(0, 0, 0, 90),
            width=max(2, int(round((width + 1.5) * eff_ss))),
            joint="curve",
        )
        sh = sh.filter(ImageFilter.GaussianBlur(radius=1.4 * eff_ss))
        hi = Image.alpha_composite(hi, sh)
        d = ImageDraw.Draw(hi)

    d.line(pts_hi, fill=(*rgb, 245), width=max(2, int(round(width * eff_ss))), joint="curve")
    cap_r = max(1.0, width * eff_ss * 0.48)
    for ex, ey in (pts_hi[0], pts_hi[-1]):
        d.ellipse([ex - cap_r, ey - cap_r, ex + cap_r, ey + cap_r], fill=(*rgb, 245))

    if eff_ss == 1:
        return hi, (ox, oy)
    return hi.resize((w, h_px), Image.Resampling.LANCZOS), (ox, oy)


def render_aa_pill_label_rgba(
    text: str,
    *,
    bg_hex: str = "#F0543E",
    font_size: int = 13,
    ss: int = 2,
) -> Tuple[Optional[Image.Image], Tuple[int, int]]:
    """Render an anti-aliased rounded pill label sprite with crisp white text."""
    txt = str(text or "").strip()
    if not txt:
        return None, (0, 0)
    rgb = (240, 84, 62)
    h = bg_hex.lstrip("#")
    if len(h) == 6:
        try:
            rgb = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except Exception:
            pass
    try:
        font = ImageFont.truetype("msyhbd.ttc", font_size * ss)
    except Exception:
        try:
            font = ImageFont.truetype("segoeui.ttf", font_size * ss)
        except Exception:
            font = ImageFont.load_default()
    tmp = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    bb = td.textbbox((0, 0), txt, font=font)
    tw = max(12, bb[2] - bb[0])
    th = max(10, bb[3] - bb[1])
    pad_x = 10 * ss
    pad_y = 5 * ss
    w = tw + pad_x * 2
    h_px = th + pad_y * 2
    hi = Image.new("RGBA", (w + 6 * ss, h_px + 6 * ss), (0, 0, 0, 0))
    sh = Image.new("RGBA", hi.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle(
        [3 * ss, 4 * ss, 3 * ss + w, 4 * ss + h_px],
        radius=h_px // 2,
        fill=(0, 0, 0, 95),
    )
    sh = sh.filter(ImageFilter.GaussianBlur(radius=1.2 * ss))
    hi = Image.alpha_composite(hi, sh)
    d = ImageDraw.Draw(hi)
    d.rounded_rectangle(
        [3 * ss, 2 * ss, 3 * ss + w, 2 * ss + h_px],
        radius=h_px // 2,
        fill=(*rgb, 245),
        outline=(255, 255, 255, 240),
        width=max(1, ss),
    )
    d.text((3 * ss + pad_x - bb[0], 2 * ss + pad_y - bb[1]), txt, font=font, fill=(255, 255, 255, 255))
    out = hi.resize((max(8, hi.width // ss), max(8, hi.height // ss)), Image.Resampling.LANCZOS)
    return out, (0, 0)


def _rgba_to_premultiplied_bgra(img: Image.Image) -> bytes:
    import numpy as np
    arr = np.asarray(img.convert("RGBA"), dtype=np.uint16)
    alpha = arr[:, :, 3:4]
    rgb = (arr[:, :, :3] * alpha + 127) // 255
    bgra = np.empty_like(arr, dtype=np.uint8)
    bgra[:, :, 0] = rgb[:, :, 2].astype(np.uint8)
    bgra[:, :, 1] = rgb[:, :, 1].astype(np.uint8)
    bgra[:, :, 2] = rgb[:, :, 0].astype(np.uint8)
    bgra[:, :, 3] = arr[:, :, 3].astype(np.uint8)
    return bgra.tobytes()


class LayeredAlphaSpriteWindow:
    """Click-through, capture-excluded Win32 layered popup pushed with `UpdateLayeredWindow(ULW_ALPHA)`."""

    def __init__(self, root_hwnd: int = 0) -> None:
        self._hwnd = 0
        self._ok = False
        self._last_size = (0, 0)
        self._capture_excluded = False
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_bmp = None
        self._bits = None
        self._dib_size = (0, 0)
        if sys.platform != "win32":
            return
        try:
            import tkinter as tk
            self._u32 = ctypes.windll.user32
            self._gdi32 = ctypes.windll.gdi32
            # Use a lightweight Tk Toplevel owned as a tool popup for reliable message pumping
            self._win = tk.Toplevel()
            self._win.withdraw()
            self._win.overrideredirect(True)
            self._win.attributes("-topmost", True)
            self._win.update_idletasks()
            self._hwnd = int(self._u32.GetParent(self._win.winfo_id()) or self._win.winfo_id())
            style = int(self._u32.GetWindowLongW(self._hwnd, _GWL_EXSTYLE))
            self._u32.SetWindowLongW(
                self._hwnd,
                _GWL_EXSTYLE,
                style | _WS_EX_LAYERED | _WS_EX_TRANSPARENT | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE,
            )
            from .screen_agent import register_overlay_hwnd
            # Keep AA pointer visible to user screenshots/recordings; auto-excluded during internal capture_screen().
            self._capture_excluded = register_overlay_hwnd(self._hwnd, default_visible=True)
            self._ok = bool(self._hwnd)
        except Exception:
            self._ok = False

    @property
    def capture_excluded(self) -> bool:
        return self._capture_excluded

    def _release_dib(self) -> None:
        if getattr(self, "_hdc_mem", None):
            try:
                if self._old_bmp:
                    self._gdi32.SelectObject(self._hdc_mem, self._old_bmp)
            except Exception:
                pass
            if self._hbmp:
                try:
                    self._gdi32.DeleteObject(self._hbmp)
                except Exception:
                    pass
            try:
                self._gdi32.DeleteDC(self._hdc_mem)
            except Exception:
                pass
        if getattr(self, "_hdc_screen", None):
            try:
                self._u32.ReleaseDC(None, self._hdc_screen)
            except Exception:
                pass
        self._hdc_screen = None
        self._hdc_mem = None
        self._hbmp = None
        self._old_bmp = None
        self._bits = None
        self._dib_size = (0, 0)

    def _ensure_dib(self, w: int, h: int) -> bool:
        if self._dib_size == (w, h) and self._hbmp and self._bits and self._bits.value and self._hdc_mem and self._hdc_screen:
            return True
        self._release_dib()
        hdc_screen = self._u32.GetDC(None)
        if not hdc_screen:
            return False
        hdc_mem = self._gdi32.CreateCompatibleDC(hdc_screen)
        if not hdc_mem:
            self._u32.ReleaseDC(None, hdc_screen)
            return False
        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bits = ctypes.c_void_p()
        hbmp = self._gdi32.CreateDIBSection(hdc_mem, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            self._gdi32.DeleteDC(hdc_mem)
            self._u32.ReleaseDC(None, hdc_screen)
            return False
        old_bmp = self._gdi32.SelectObject(hdc_mem, hbmp)
        self._hdc_screen = hdc_screen
        self._hdc_mem = hdc_mem
        self._hbmp = hbmp
        self._old_bmp = old_bmp
        self._bits = bits
        self._dib_size = (w, h)
        return True

    @property
    def available(self) -> bool:
        return self._ok and bool(self._hwnd)

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def update_bgra(
        self,
        bgra: bytes,
        w: int,
        h: int,
        screen_x: int,
        screen_y: int,
        *,
        alpha: int = 255,
    ) -> bool:
        """Fast path pushing pre-multiplied BGRA bytes via cached DIBSection + `UpdateLayeredWindow(ULW_ALPHA)`."""
        if not self.available or w <= 0 or h <= 0 or not bgra or len(bgra) != w * h * 4:
            return False
        try:
            if not self._ensure_dib(w, h):
                return False
            ctypes.memmove(self._bits.value, bgra, len(bgra))
            pt_dst = ctypes.wintypes.POINT(int(screen_x), int(screen_y))
            sz = ctypes.wintypes.SIZE(w, h)
            pt_src = ctypes.wintypes.POINT(0, 0)
            a_byte = max(0, min(255, int(alpha)))
            blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, a_byte, _AC_SRC_ALPHA)
            ok = bool(self._u32.UpdateLayeredWindow(
                ctypes.wintypes.HWND(self._hwnd),
                self._hdc_screen,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._hdc_mem,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                _ULW_ALPHA,
            ))
            if ok and hasattr(self, "_win") and self._win is not None:
                try:
                    if not self._win.winfo_viewable():
                        self._win.deiconify()
                except Exception:
                    pass
            self._last_size = (w, h)
            return ok
        except Exception:
            self._release_dib()
            return False

    def update(self, img: Image.Image, screen_x: int, screen_y: int, *, alpha: int = 255) -> bool:
        if not self.available:
            return False
        w, h = img.size
        if w <= 0 or h <= 0:
            return False
        return self.update_bgra(_rgba_to_premultiplied_bgra(img), w, h, screen_x, screen_y, alpha=alpha)

    def hide(self) -> None:
        if not self.available:
            return
        try:
            self._win.withdraw()
        except Exception:
            pass

    def close(self) -> None:
        self._ok = False
        try:
            from .screen_agent import unregister_overlay_hwnd
            unregister_overlay_hwnd(self._hwnd)
        except Exception:
            pass
        self._release_dib()
        try:
            if hasattr(self, "_win") and self._win is not None:
                self._win.destroy()
        except Exception:
            pass

    def __del__(self) -> None:
        try:
            self._release_dib()
        except Exception:
            pass


def benchmark_aa_render(out_dir: str, *, frames: int = 60) -> Dict[str, Any]:
    """Generate light/dark before-vs-after AA comparison images and measure 60fps render frame times."""
    from pathlib import Path
    from .drawing_annotations import build_hand_drawn_ellipse_points

    out_p = Path(out_dir)
    out_p.mkdir(parents=True, exist_ok=True)
    frame_ms: List[float] = []
    for i in range(frames):
        ang = math.sin(i * 0.25) * 0.35
        ring = (i % 20) / 20.0
        t0 = time.perf_counter()
        cur_img, _hot = render_aa_cursor_rgba(angle_rad=ang, scale=1.25, click_ring_prog=ring, ss=4)
        frame_ms.append((time.perf_counter() - t0) * 1000.0)

    pts = build_hand_drawn_ellipse_points(60, 60, 260, 120)
    t_ann = time.perf_counter()
    ann_img, _orig = render_aa_annotation_rgba(pts, color_hex="#F0543E", width=4.0, ss=2)
    ann_ms = round((time.perf_counter() - t_ann) * 1000.0, 2)

    # Render side-by-side comparison PNGs on light & dark backgrounds (1x colorkey sim vs 4x AA)
    for theme, bg in (("light", (245, 247, 250, 255)), ("dark", (24, 28, 36, 255))):
        sheet = Image.new("RGBA", (720, 220), bg)
        # Left: 1x un-antialiased colorkey simulation
        old_cur, _ = render_aa_cursor_rgba(angle_rad=0.18, scale=1.5, click_ring_prog=0.45, ss=1)
        old_ann, _ = render_aa_annotation_rgba(build_hand_drawn_ellipse_points(20, 30, 180, 90), ss=1)
        sheet.alpha_composite(old_cur, (30, 40))
        if old_ann:
            sheet.alpha_composite(old_ann, (110, 40))
        # Right: 4x supersampled AA + soft drop shadow
        new_cur, _ = render_aa_cursor_rgba(angle_rad=0.18, scale=1.5, click_ring_prog=0.45, ss=4)
        new_ann, _ = render_aa_annotation_rgba(build_hand_drawn_ellipse_points(20, 30, 180, 90), ss=2)
        sheet.alpha_composite(new_cur, (390, 40))
        if new_ann:
            sheet.alpha_composite(new_ann, (470, 40))
        d = ImageDraw.Draw(sheet)
        fg = (20, 24, 32, 255) if theme == "light" else (235, 240, 248, 255)
        d.text((24, 14), "BEFORE (1x colorkey-like)", fill=fg)
        d.text((384, 14), "AFTER (4x AA + drop shadow + ULW_ALPHA)", fill=fg)
        sheet.convert("RGB").save(out_p / f"p2_aa_compare_{theme}.png")

    frame_ms_sorted = sorted(frame_ms)
    p50 = round(frame_ms_sorted[len(frame_ms_sorted) // 2], 2)
    p95 = round(frame_ms_sorted[int(len(frame_ms_sorted) * 0.95)], 2)
    dropped_60fps = sum(1 for m in frame_ms if m > 16.67)
    return {
        "frames": frames,
        "cursor_render_p50_ms": p50,
        "cursor_render_p95_ms": p95,
        "max_theoretical_fps": round(1000.0 / max(0.1, p50), 1),
        "dropped_60fps_frames": dropped_60fps,
        "annotation_render_ms": ann_ms,
        "light_compare_png": str(out_p / "p2_aa_compare_light.png"),
        "dark_compare_png": str(out_p / "p2_aa_compare_dark.png"),
    }
