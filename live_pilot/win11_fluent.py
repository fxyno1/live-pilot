"""Windows 11 Fluent Design tokens, DWM styling, Segoe Fluent Icons, and
supersampled per-pixel-alpha Flyout caption renderer for Live Pilot.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
from collections import OrderedDict
from dataclasses import dataclass
import os
import sys
import tkinter as tk
from typing import Any, Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageTk

_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_BORDER_COLOR = 34
_DWMWA_CAPTION_COLOR = 35
_DWMWA_TEXT_COLOR = 36
_DWMWCP_ROUND = 2

_WIN_FONTS_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")

FLUENT_GLYPHS: Dict[str, str] = {
    "mic": "\uE720",
    "settings": "\uE713",
    "close": "\uE8BB",
    "stop": "\uE71A",
    "play": "\uE768",
    "send": "\uE724",
    "shield": "\uEA18",
    "collapse": "\uE76B",
    "expand": "\uE76C",
    "success": "\uE73E",
    "info": "\uE946",
    "warning": "\uE7BA",
    "error": "\uEA39",
    "thinking": "\uE895",
    "checked": "\uE73A",
    "unchecked": "\uE739",
    "folder": "\uE8B7",
    "plug": "\uE703",
}

_FALLBACK_GLYPHS: Dict[str, str] = {
    "mic": "麦",
    "settings": "设",
    "close": "✕",
    "stop": "■",
    "play": "▶",
    "send": "↵",
    "shield": "权",
    "collapse": "‹",
    "expand": "›",
    "success": "✓",
    "info": "i",
    "warning": "!",
    "error": "×",
    "thinking": "•",
    "checked": "☑",
    "unchecked": "☐",
    "folder": "📁",
    "plug": "⚡",
}


def detect_icon_font_family() -> Tuple[str, Optional[str]]:
    """Return `(tk_font_family, ttf_path)` for official Win11 Segoe Fluent Icons."""
    if sys.platform == "win32":
        for family, fname in (
            ("Segoe Fluent Icons", "SegoeIcons.ttf"),
            ("Segoe MDL2 Assets", "segmdl2.ttf"),
        ):
            p = os.path.join(_WIN_FONTS_DIR, fname)
            if os.path.isfile(p):
                return family, p
    return "Segoe UI", None


def detect_system_is_dark() -> bool:
    """Read Windows 11 AppsUseLightTheme (0 = Dark, 1 = Light)."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except Exception:
        return False


def _rgb_to_hex(r: int, g: int, b: int) -> str:
    return f"#{max(0, min(255, r)):02X}{max(0, min(255, g)):02X}{max(0, min(255, b)):02X}"


def _hex_to_rgb(hx: str) -> Tuple[int, int, int]:
    s = hx.lstrip("#")
    if len(s) != 6:
        return (0, 103, 192)
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))


def _hex_to_colorref(hx: str) -> int:
    r, g, b = _hex_to_rgb(hx)
    return (b << 16) | (g << 8) | r


def detect_windows_accent_hex(*, dark: bool) -> str:
    """Read Windows DWM accent color with accessible contrast guard."""
    default = "#60CDFF" if dark else "#0067C0"
    if sys.platform != "win32":
        return default
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\DWM") as key:
            raw, _ = winreg.QueryValueEx(key, "AccentColor")
        val = int(raw) & 0xFFFFFFFF
        r = val & 0xFF
        g = (val >> 8) & 0xFF
        b = (val >> 16) & 0xFF
        lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
        if dark:
            # Lift dark accents so they stay legible on #242424
            if lum < 120:
                r = int(r + (255 - r) * 0.42)
                g = int(g + (255 - g) * 0.42)
                b = int(b + (255 - b) * 0.42)
            return _rgb_to_hex(r, g, b)
        # Keep light-mode accent rich enough on #F9F9F9
        if lum > 175:
            return default
        return _rgb_to_hex(r, g, b)
    except Exception:
        return default


@dataclass(frozen=True)
class FluentTheme:
    dark: bool
    accent: str
    surface: str
    surface_border: str
    dwm_border_colorref: int
    window_alpha: float
    input_bg: str
    input_border: str
    input_underline_idle: str
    input_underline_focus: str
    text_primary: str
    text_secondary: str
    text_placeholder: str
    btn_bg: str
    btn_hover: str
    btn_active: str
    btn_fg: str
    btn_muted_fg: str
    mic_active_bg: str
    mic_active_hover: str
    mic_active_fg: str
    stop_bg: str
    stop_hover: str
    stop_fg: str
    stop_hover_fg: str
    resume_bg: str
    resume_hover: str
    resume_fg: str
    admin_bg: str
    admin_hover: str
    admin_fg: str
    close_hover_bg: str
    close_hover_fg: str
    card_bg_rgba: Tuple[int, int, int, int]
    card_border_rgba: Tuple[int, int, int, int]
    card_text_rgba: Tuple[int, int, int, int]
    card_muted_rgba: Tuple[int, int, int, int]
    state_colors: Dict[str, str]
    state_badge_bg: Dict[str, Tuple[int, int, int, int]]
    icon_font: str
    icon_font_path: Optional[str]
    ui_font: str

    def glyph(self, name: str) -> str:
        if self.icon_font_path:
            return FLUENT_GLYPHS.get(name, _FALLBACK_GLYPHS.get(name, ""))
        return _FALLBACK_GLYPHS.get(name, "")


def _blend_over(fg_rgb: Tuple[int, int, int], bg_rgba: Tuple[int, int, int, int], ratio: float) -> Tuple[int, int, int, int]:
    r = int(round(bg_rgba[0] * (1.0 - ratio) + fg_rgb[0] * ratio))
    g = int(round(bg_rgba[1] * (1.0 - ratio) + fg_rgb[1] * ratio))
    b = int(round(bg_rgba[2] * (1.0 - ratio) + fg_rgb[2] * ratio))
    return (r, g, b, 255)


def build_fluent_theme(*, mode: str = "auto") -> FluentTheme:
    """Build authentic Windows 11 Light or Dark Fluent Design theme."""
    if mode == "dark":
        dark = True
    elif mode == "light":
        dark = False
    else:
        dark = detect_system_is_dark()

    accent = detect_windows_accent_hex(dark=dark)
    ar, ag, ab = _hex_to_rgb(accent)
    icon_font, icon_font_path = detect_icon_font_family()
    ui_font = "Microsoft YaHei UI"

    if dark:
        card_bg = (38, 38, 41, 245)
        state_colors = {
            "idle": "#6CCB5F",
            "thinking": accent,
            "hover": accent,
            "located": accent,
            "click": accent,
            "success": "#6CCB5F",
            "waiting": "#FCE100",
            "failed": "#FF99A4",
            "stopped": "#FF99A4",
        }
        state_badge_bg = {
            "idle": _blend_over((108, 203, 95), card_bg, 0.20),
            "thinking": _blend_over((ar, ag, ab), card_bg, 0.22),
            "hover": _blend_over((ar, ag, ab), card_bg, 0.22),
            "located": _blend_over((ar, ag, ab), card_bg, 0.22),
            "click": _blend_over((ar, ag, ab), card_bg, 0.22),
            "success": _blend_over((108, 203, 95), card_bg, 0.20),
            "waiting": _blend_over((252, 225, 0), card_bg, 0.18),
            "failed": _blend_over((255, 153, 164), card_bg, 0.20),
            "stopped": _blend_over((255, 153, 164), card_bg, 0.20),
        }
        return FluentTheme(
            dark=True,
            accent=accent,
            surface="#242426",
            surface_border="#3E3E42",
            dwm_border_colorref=_hex_to_colorref("#424247"),
            window_alpha=0.96,
            input_bg="#2E2E32",
            input_border="#3D3D42",
            input_underline_idle="#6C6C72",
            input_underline_focus=accent,
            text_primary="#F3F3F5",
            text_secondary="#A8A8B0",
            text_placeholder="#868690",
            btn_bg="#242426",
            btn_hover="#333337",
            btn_active="#3D3D42",
            btn_fg="#F3F3F5",
            btn_muted_fg="#B4B4BC",
            mic_active_bg="#442726",
            mic_active_hover="#542E2D",
            mic_active_fg="#FF99A4",
            stop_bg="#442726",
            stop_hover="#C42B1C",
            stop_fg="#FF99A4",
            stop_hover_fg="#FFFFFF",
            resume_bg="#433519",
            resume_hover="#594620",
            resume_fg="#FCE100",
            admin_bg="#433519",
            admin_hover="#594620",
            admin_fg="#FCE100",
            close_hover_bg="#C42B1C",
            close_hover_fg="#FFFFFF",
            card_bg_rgba=(38, 38, 41, 245),
            card_border_rgba=(255, 255, 255, 28),
            card_text_rgba=(244, 244, 246, 255),
            card_muted_rgba=(168, 168, 176, 255),
            state_colors=state_colors,
            state_badge_bg=state_badge_bg,
            icon_font=icon_font,
            icon_font_path=icon_font_path,
            ui_font=ui_font,
        )

    card_bg = (251, 251, 252, 248)
    state_colors = {
        "idle": "#0F7B0F",
        "thinking": accent,
        "hover": accent,
        "located": accent,
        "click": accent,
        "success": "#0F7B0F",
        "waiting": "#9D5D00",
        "failed": "#C42B1C",
        "stopped": "#C42B1C",
    }
    state_badge_bg = {
        "idle": _blend_over((15, 123, 15), card_bg, 0.12),
        "thinking": _blend_over((ar, ag, ab), card_bg, 0.12),
        "hover": _blend_over((ar, ag, ab), card_bg, 0.12),
        "located": _blend_over((ar, ag, ab), card_bg, 0.12),
        "click": _blend_over((ar, ag, ab), card_bg, 0.12),
        "success": _blend_over((15, 123, 15), card_bg, 0.12),
        "waiting": _blend_over((157, 93, 0), card_bg, 0.13),
        "failed": _blend_over((196, 43, 28), card_bg, 0.12),
        "stopped": _blend_over((196, 43, 28), card_bg, 0.12),
    }
    return FluentTheme(
        dark=False,
        accent=accent,
        surface="#F9F9FA",
        surface_border="#E2E2E6",
        dwm_border_colorref=_hex_to_colorref("#DFDFE4"),
        window_alpha=0.97,
        input_bg="#FFFFFF",
        input_border="#E5E5E8",
        input_underline_idle="#8C8C94",
        input_underline_focus=accent,
        text_primary="#1A1A1C",
        text_secondary="#5C5C62",
        text_placeholder="#76767E",
        btn_bg="#F9F9FA",
        btn_hover="#ECECEF",
        btn_active="#E1E1E5",
        btn_fg="#1A1A1C",
        btn_muted_fg="#5C5C62",
        mic_active_bg="#FDE7E9",
        mic_active_hover="#F9D2D6",
        mic_active_fg="#C42B1C",
        stop_bg="#FDE7E9",
        stop_hover="#C42B1C",
        stop_fg="#C42B1C",
        stop_hover_fg="#FFFFFF",
        resume_bg="#FFF4CE",
        resume_hover="#FFE69D",
        resume_fg="#8A5300",
        admin_bg="#FFF4CE",
        admin_hover="#FFE69D",
        admin_fg="#8A5300",
        close_hover_bg="#C42B1C",
        close_hover_fg="#FFFFFF",
        card_bg_rgba=(251, 251, 252, 248),
        card_border_rgba=(0, 0, 0, 24),
        card_text_rgba=(26, 26, 28, 255),
        card_muted_rgba=(92, 92, 98, 255),
        state_colors=state_colors,
        state_badge_bg=state_badge_bg,
        icon_font=icon_font,
        icon_font_path=icon_font_path,
        ui_font=ui_font,
    )


def apply_win11_window_style(hwnd: int, theme: FluentTheme) -> bool:
    """Apply authentic Windows 11 DWM rounded corners, hairline border, and dark/light frame hint."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        dwm = ctypes.windll.dwmapi
        h = ctypes.wintypes.HWND(int(hwnd))
        dark_val = ctypes.c_int(1 if theme.dark else 0)
        dwm.DwmSetWindowAttribute(h, _DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark_val), ctypes.sizeof(dark_val))

        corner = ctypes.c_int(_DWMWCP_ROUND)
        r_corner = dwm.DwmSetWindowAttribute(
            h, _DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), ctypes.sizeof(corner)
        )

        border = ctypes.c_uint32(int(theme.dwm_border_colorref))
        dwm.DwmSetWindowAttribute(h, _DWMWA_BORDER_COLOR, ctypes.byref(border), ctypes.sizeof(border))
        return int(r_corner) == 0
    except Exception:
        return False


def apply_win11_dialog_style(hwnd: int, theme: FluentTheme, *, caption_bg_hex: Optional[str] = None) -> bool:
    """Apply Windows 11 native titlebar matching page canvas + rounded corners for standard dialogs."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        dwm = ctypes.windll.dwmapi
        h = ctypes.wintypes.HWND(int(hwnd))
        dark_val = ctypes.c_int(1 if theme.dark else 0)
        dwm.DwmSetWindowAttribute(h, _DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark_val), ctypes.sizeof(dark_val))
        corner = ctypes.c_int(_DWMWCP_ROUND)
        dwm.DwmSetWindowAttribute(h, _DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), ctypes.sizeof(corner))
        cap_hex = caption_bg_hex or ("#202022" if theme.dark else "#F3F3F5")
        cap_col = ctypes.c_uint32(_hex_to_colorref(cap_hex))
        dwm.DwmSetWindowAttribute(h, _DWMWA_CAPTION_COLOR, ctypes.byref(cap_col), ctypes.sizeof(cap_col))
        txt_col = ctypes.c_uint32(_hex_to_colorref(theme.text_primary))
        dwm.DwmSetWindowAttribute(h, _DWMWA_TEXT_COLOR, ctypes.byref(txt_col), ctypes.sizeof(txt_col))
        return True
    except Exception:
        return False


def make_pilot_app_icon_rgba(theme: Optional[FluentTheme] = None, size: int = 32) -> Image.Image:
    """Render a crisp supersampled Live Pilot icon (white dart on Win11 Fluent accent tile)."""
    th = theme or build_fluent_theme(mode="auto")
    s = 4
    n = size * s
    img = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    ar, ag, ab = _hex_to_rgb(th.accent)
    pad = int(n * 0.06)
    d.rounded_rectangle([pad, pad, n - pad, n - pad], radius=int(n * 0.24), fill=(ar, ag, ab, 255))
    # Minimalist white dart matching Pilot cursor
    dart = [
        (n * 0.30, n * 0.22),
        (n * 0.74, n * 0.56),
        (n * 0.51, n * 0.61),
        (n * 0.38, n * 0.79),
    ]
    d.polygon(dart, fill=(255, 255, 255, 255))
    return img.resize((size, size), Image.Resampling.LANCZOS)


def _load_pil_font(paths: List[str], size_px: int, index: int = 0) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in paths:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size_px, index=index)
            except Exception:
                try:
                    return ImageFont.truetype(p, size_px)
                except Exception:
                    continue
    return ImageFont.load_default()


def _wrap_text_pixels(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int = 4,
) -> List[str]:
    """Pixel-accurate CJK + Latin line wrapper with graceful ellipsis truncation."""
    raw = str(text or "").strip().replace("\r\n", "\n").replace("\r", "\n")
    if not raw:
        return []

    def _w(s: str) -> float:
        if not s:
            return 0.0
        bb = draw.textbbox((0, 0), s, font=font)
        return float(bb[2] - bb[0])

    lines: List[str] = []
    truncated = False
    for para in raw.split("\n"):
        p = para.strip()
        if not p:
            continue
        cur = ""
        i = 0
        n = len(p)
        while i < n:
            ch = p[i]
            # Keep ASCII words/numbers together when possible
            if ch.isascii() and (ch.isalnum() or ch in "._-/:@#"):
                j = i + 1
                while j < n and p[j].isascii() and (p[j].isalnum() or p[j] in "._-/:@#"):
                    j += 1
                token = p[i:j]
                i = j
            else:
                token = ch
                i += 1
            cand = (cur + token) if cur else token.lstrip()
            if _w(cand) <= max_width:
                cur = cand
            else:
                if cur:
                    lines.append(cur.rstrip())
                    if len(lines) >= max_lines:
                        truncated = True
                        break
                    cur = token.lstrip()
                else:
                    # Single token wider than max_width: split by char
                    part = ""
                    for tc in token:
                        if part and _w(part + tc) > max_width:
                            lines.append(part)
                            if len(lines) >= max_lines:
                                truncated = True
                                break
                            part = tc
                        else:
                            part += tc
                    cur = part
                    if truncated:
                        break
                # Ensure newly started line also fits
                while cur and _w(cur) > max_width and len(lines) < max_lines:
                    k = len(cur) - 1
                    while k > 1 and _w(cur[:k]) > max_width:
                        k -= 1
                    lines.append(cur[:k])
                    cur = cur[k:]
                if len(lines) >= max_lines:
                    truncated = True
                    cur = ""
                    break
        if truncated:
            break
        if cur:
            lines.append(cur.rstrip())
            if len(lines) >= max_lines:
                # Check if more non-empty text remains in following paragraphs
                break

    # Detect remaining text after max_lines
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    elif not truncated:
        joined_len = sum(len(l) for l in lines)
        clean_len = len("".join(p.strip() for p in raw.split("\n") if p.strip()))
        if joined_len < clean_len - max(2, len(lines)):
            truncated = True

    if truncated and lines:
        last = lines[-1].rstrip(" .,:;，。、；：")
        while last and _w(last + "…") > max_width:
            last = last[:-1]
        lines[-1] = (last + "…") if last else "…"
    return lines


def _state_glyph_name(state: str) -> str:
    if state in ("success", "idle"):
        return "success"
    if state == "waiting":
        return "warning"
    if state in ("failed", "stopped"):
        return "error"
    if state in ("thinking", "hover", "located", "click"):
        return "thinking"
    return "info"


def render_fluent_caption_rgba(
    text: str,
    *,
    state: str = "idle",
    theme: Optional[FluentTheme] = None,
    dpi_scale: float = 1.0,
    max_width_logical: int = 540,
    ss: int = 2,
) -> Optional[Image.Image]:
    """Render an authentic Windows 11 Fluent Flyout/TeachingTip caption card at 2x SS RGBA.

    Returns a crisp per-pixel alpha PIL RGBA Image (with baked Win11 elevation shadow).
    """
    txt = str(text or "").strip()
    if not txt:
        return None
    th = theme or build_fluent_theme(mode="auto")
    scale = max(1.0, float(dpi_scale))
    s = max(1, int(ss))
    px = lambda v: max(1, int(round(v * scale * s)))

    # Regular Microsoft YaHei UI (NOT bold!) for clean, crisp Win11 readability
    body_font = _load_pil_font(
        [
            os.path.join(_WIN_FONTS_DIR, "msyh.ttc"),
            os.path.join(_WIN_FONTS_DIR, "segoeui.ttf"),
        ],
        size_px=px(13.5),
        index=0,
    )
    icon_paths = [th.icon_font_path] if th.icon_font_path else []
    icon_font = _load_pil_font(
        icon_paths + [os.path.join(_WIN_FONTS_DIR, "segoeui.ttf")],
        size_px=px(12),
    )

    tmp = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)

    badge_d = px(22)
    icon_gap = px(10)
    pad_l = px(14)
    pad_r = px(18)
    pad_y = px(11)
    max_text_w = px(max_width_logical) - pad_l - badge_d - icon_gap - pad_r
    lines = _wrap_text_pixels(td, txt, body_font, max_width=max(px(160), max_text_w), max_lines=4)
    if not lines:
        return None

    line_widths: List[int] = []
    sample_bb = td.textbbox((0, 0), "中文Ag停", font=body_font)
    glyph_h = max(px(14), int(sample_bb[3] - sample_bb[1]))
    line_step = int(round(glyph_h * 1.48))
    for ln in lines:
        bb = td.textbbox((0, 0), ln, font=body_font)
        line_widths.append(int(bb[2] - bb[0]))

    text_block_w = max(line_widths)
    text_block_h = glyph_h if len(lines) == 1 else (glyph_h + line_step * (len(lines) - 1))

    card_w = pad_l + badge_d + icon_gap + text_block_w + pad_r
    card_h = max(px(40), pad_y * 2 + text_block_h)
    radius = px(11)

    # Elevation shadow margin (asymmetric bottom bias, Win11 Flyout style)
    sh_l = px(16)
    sh_t = px(10)
    sh_r = px(16)
    sh_b = px(22)
    hi_w = card_w + sh_l + sh_r
    hi_h = card_h + sh_t + sh_b

    # Layer 1: Key drop shadow + ambient shadow
    canvas = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
    sh_ambient = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
    ImageDraw.Draw(sh_ambient).rounded_rectangle(
        [sh_l, sh_t + px(1), sh_l + card_w, sh_t + card_h + px(1)],
        radius=radius,
        fill=(0, 0, 0, 32 if th.dark else 18),
    )
    sh_ambient = sh_ambient.filter(ImageFilter.GaussianBlur(radius=px(3)))
    canvas = Image.alpha_composite(canvas, sh_ambient)

    sh_key = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
    ImageDraw.Draw(sh_key).rounded_rectangle(
        [sh_l, sh_t + px(5), sh_l + card_w, sh_t + card_h + px(5)],
        radius=radius,
        fill=(0, 0, 0, 72 if th.dark else 34),
    )
    sh_key = sh_key.filter(ImageFilter.GaussianBlur(radius=px(9)))
    canvas = Image.alpha_composite(canvas, sh_key)

    # Layer 2: Card body + crisp 1px Fluent stroke
    card_layer = Image.new("RGBA", (hi_w, hi_h), (0, 0, 0, 0))
    cd = ImageDraw.Draw(card_layer)
    x0, y0, x1, y1 = sh_l, sh_t, sh_l + card_w, sh_t + card_h
    cd.rounded_rectangle(
        [x0, y0, x1, y1],
        radius=radius,
        fill=th.card_bg_rgba,
        outline=th.card_border_rgba,
        width=max(1, s),
    )

    # Layer 3: Semantic Fluent badge disc + official glyph
    st_hex = th.state_colors.get(state, th.accent)
    sr, sg, sb = _hex_to_rgb(st_hex)
    badge_bg = th.state_badge_bg.get(state, (sr, sg, sb, 28))
    bx0 = x0 + pad_l
    if len(lines) == 1:
        by0 = y0 + (card_h - badge_d) // 2
    else:
        by0 = y0 + pad_y + max(0, (glyph_h - badge_d) // 2)
    cd.ellipse([bx0, by0, bx0 + badge_d, by0 + badge_d], fill=badge_bg)

    g_txt = th.glyph(_state_glyph_name(state))
    g_bb = cd.textbbox((0, 0), g_txt, font=icon_font)
    gw = g_bb[2] - g_bb[0]
    gh = g_bb[3] - g_bb[1]
    gx = bx0 + (badge_d - gw) / 2.0 - g_bb[0]
    gy = by0 + (badge_d - gh) / 2.0 - g_bb[1]
    cd.text((gx, gy), g_txt, font=icon_font, fill=(sr, sg, sb, 255))

    # Layer 4: Crisp left-aligned Regular typography
    tx = bx0 + badge_d + icon_gap
    ty = y0 + (card_h - text_block_h) // 2 if len(lines) == 1 else (y0 + pad_y)
    for idx, ln in enumerate(lines):
        ly = ty + idx * line_step
        bb = cd.textbbox((0, 0), ln, font=body_font)
        cd.text((tx - bb[0], ly - sample_bb[1]), ln, font=body_font, fill=th.card_text_rgba)

    canvas = Image.alpha_composite(canvas, card_layer)
    if s > 1:
        canvas = canvas.resize((max(8, hi_w // s), max(8, hi_h // s)), Image.Resampling.LANCZOS)
    return canvas


_ROUNDED_BTN_IMG_CACHE: "OrderedDict[Tuple[Any, ...], Image.Image]" = OrderedDict()
_ROUNDED_BTN_CACHE_MAX = 512


def _parse_hex_rgba(hx: Optional[str], alpha: int = 255) -> Tuple[int, int, int, int]:
    if not hx:
        return (0, 0, 0, 0)
    r, g, b = _hex_to_rgb(hx)
    return (r, g, b, alpha)


def render_rounded_button_image(
    *,
    text: str,
    bg_hex: str,
    fg_hex: str,
    parent_bg_hex: str,
    border_hex: Optional[str] = None,
    bottom_border_hex: Optional[str] = None,
    radius: int = 6,
    padx: int = 12,
    pady: int = 6,
    min_w: int = 0,
    min_h: int = 0,
    font_size_px: int = 13,
    bold: bool = False,
    icon_font_path: Optional[str] = None,
    is_icon: bool = False,
    ss: int = 2,
) -> Image.Image:
    """Render a 2x-supersampled Win11 Fluent rounded button composited cleanly over parent_bg."""
    key = (
        text, bg_hex, fg_hex, parent_bg_hex, border_hex, bottom_border_hex,
        radius, padx, pady, min_w, min_h, font_size_px, bold, icon_font_path, is_icon, ss,
    )
    cached = _ROUNDED_BTN_IMG_CACHE.get(key)
    if cached is not None:
        _ROUNDED_BTN_IMG_CACHE.move_to_end(key)
        return cached

    s = max(1, int(ss))
    if is_icon and icon_font_path:
        font = _load_pil_font([icon_font_path, os.path.join(_WIN_FONTS_DIR, "segoeui.ttf")], size_px=max(8, font_size_px * s))
    else:
        cands = (
            [os.path.join(_WIN_FONTS_DIR, "msyhbd.ttc"), os.path.join(_WIN_FONTS_DIR, "msyh.ttc"), os.path.join(_WIN_FONTS_DIR, "segoeuib.ttf")]
            if bold
            else [os.path.join(_WIN_FONTS_DIR, "msyh.ttc"), os.path.join(_WIN_FONTS_DIR, "segoeui.ttf")]
        )
        font = _load_pil_font(cands, size_px=max(8, font_size_px * s))

    tmp = Image.new("RGBA", (8, 8), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    bb = td.textbbox((0, 0), text or " ", font=font)
    tw = max(1, int(bb[2] - bb[0]))
    th = max(1, int(bb[3] - bb[1]))
    ref_bb = bb if is_icon else td.textbbox((0, 0), "中文Ag", font=font)
    ref_h = max(th, int(ref_bb[3] - ref_bb[1]))

    w_hi = max(min_w * s, tw + padx * 2 * s)
    h_hi = max(min_h * s, ref_h + pady * 2 * s)
    rad_hi = min(radius * s, h_hi // 2, w_hi // 2)

    base = Image.new("RGBA", (w_hi, h_hi), _parse_hex_rgba(parent_bg_hex, 255))
    overlay = Image.new("RGBA", (w_hi, h_hi), (0, 0, 0, 0))
    d = ImageDraw.Draw(overlay)

    # Optional subtle Win11 bottom edge shadow (1px darker lower border)
    if bottom_border_hex and border_hex:
        d.rounded_rectangle(
            [0, 0, w_hi - 1, h_hi - 1],
            radius=rad_hi,
            fill=_parse_hex_rgba(bg_hex, 255),
            outline=_parse_hex_rgba(bottom_border_hex, 255),
            width=max(1, s),
        )
        d.rounded_rectangle(
            [0, 0, w_hi - 1, max(1, h_hi - 1 - s)],
            radius=rad_hi,
            fill=_parse_hex_rgba(bg_hex, 255),
            outline=_parse_hex_rgba(border_hex, 255),
            width=max(1, s),
        )
    elif border_hex:
        d.rounded_rectangle(
            [0, 0, w_hi - 1, h_hi - 1],
            radius=rad_hi,
            fill=_parse_hex_rgba(bg_hex, 255),
            outline=_parse_hex_rgba(border_hex, 255),
            width=max(1, s),
        )
    else:
        d.rounded_rectangle(
            [0, 0, w_hi - 1, h_hi - 1],
            radius=rad_hi,
            fill=_parse_hex_rgba(bg_hex, 255),
        )

    tx = (w_hi - tw) / 2.0 - bb[0]
    ty = (h_hi - th) / 2.0 - bb[1]
    d.text((tx, ty), text, font=font, fill=_parse_hex_rgba(fg_hex, 255))

    comp = Image.alpha_composite(base, overlay)
    out = comp.resize((max(4, w_hi // s), max(4, h_hi // s)), Image.Resampling.LANCZOS).convert("RGB")
    _ROUNDED_BTN_IMG_CACHE[key] = out
    while len(_ROUNDED_BTN_IMG_CACHE) > _ROUNDED_BTN_CACHE_MAX:
        _ROUNDED_BTN_IMG_CACHE.popitem(last=False)
    return out


class FluentButton(tk.Label):
    """Anti-aliased Windows 11 Fluent rounded button with hover/press/disabled states.

    Drop-in compatible with `.configure(text=..., bg=..., fg=..., command=..., state=...)`,
    `.pack(...)`, `.pack_forget()`, and `.winfo_ismapped()`.
    """

    def __init__(
        self,
        master: tk.Misc,
        *,
        text: str = "",
        command: Optional[Callable[[], Any]] = None,
        bg: str = "#FFFFFF",
        hover_bg: Optional[str] = None,
        active_bg: Optional[str] = None,
        fg: str = "#1A1A1C",
        hover_fg: Optional[str] = None,
        disabled_bg: Optional[str] = None,
        disabled_fg: Optional[str] = None,
        border: Optional[str] = None,
        bottom_border: Optional[str] = None,
        parent_bg: Optional[str] = None,
        radius: int = 6,
        padx: int = 12,
        pady: int = 6,
        min_w: int = 0,
        min_h: int = 0,
        font_size_px: int = 13,
        bold: bool = False,
        icon_font_path: Optional[str] = None,
        is_icon: bool = False,
        state_fn: Optional[Callable[[], Tuple[str, str, str, str]]] = None,
        cursor: str = "hand2",
    ) -> None:
        pbg = parent_bg or str(master.cget("bg"))
        super().__init__(master, bg=pbg, bd=0, highlightthickness=0, cursor=cursor)
        self._text = text
        self._command = command
        self._bg = bg
        self._hover_bg = hover_bg or bg
        self._active_bg = active_bg or self._hover_bg
        self._fg = fg
        self._hover_fg = hover_fg or fg
        self._disabled_bg = disabled_bg or bg
        self._disabled_fg = disabled_fg or "#9A9AA2"
        self._border = border
        self._bottom_border = bottom_border
        self._parent_bg = pbg
        self._radius = radius
        self._padx = padx
        self._pady = pady
        self._min_w = min_w
        self._min_h = min_h
        self._font_size_px = font_size_px
        self._bold = bold
        self._icon_font_path = icon_font_path
        self._is_icon = is_icon
        self._state_fn = state_fn
        self._state = "normal"
        self._hovered = False
        self._pressed = False
        self._photo: Optional[ImageTk.PhotoImage] = None

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._redraw()

    def _effective_colors(self) -> Tuple[str, str]:
        if self._state == "disabled":
            return self._disabled_bg, self._disabled_fg
        if self._state_fn is not None:
            bi, bh, fi, fh = self._state_fn()
            if self._pressed:
                return bh, fh
            if self._hovered:
                return bh, fh
            return bi, fi
        if self._pressed:
            return self._active_bg, self._hover_fg
        if self._hovered:
            return self._hover_bg, self._hover_fg
        return self._bg, self._fg

    def _redraw(self) -> None:
        bg_hex, fg_hex = self._effective_colors()
        img = render_rounded_button_image(
            text=self._text,
            bg_hex=bg_hex,
            fg_hex=fg_hex,
            parent_bg_hex=self._parent_bg,
            border_hex=self._border,
            bottom_border_hex=self._bottom_border if not self._pressed else None,
            radius=self._radius,
            padx=self._padx,
            pady=self._pady,
            min_w=self._min_w,
            min_h=self._min_h,
            font_size_px=self._font_size_px,
            bold=self._bold,
            icon_font_path=self._icon_font_path,
            is_icon=self._is_icon,
            ss=2,
        )
        self._photo = ImageTk.PhotoImage(img)
        super().configure(image=self._photo, width=img.width, height=img.height, bg=self._parent_bg)

    def _on_enter(self, _e: Any) -> None:
        if self._state == "disabled":
            return
        self._hovered = True
        self._redraw()

    def _on_leave(self, _e: Any) -> None:
        self._hovered = False
        self._pressed = False
        self._redraw()

    def _on_press(self, _e: Any) -> None:
        if self._state == "disabled":
            return
        self._pressed = True
        self._redraw()

    def _on_release(self, event: Any) -> None:
        was_pressed = self._pressed
        self._pressed = False
        if self._state == "disabled":
            return
        inside = 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height()
        self._hovered = inside
        self._redraw()
        if was_pressed and inside and self._command is not None:
            self._command()

    def configure(self, cnf: Optional[Dict[str, Any]] = None, **kw: Any) -> Any:  # type: ignore[override]
        opts = dict(cnf or {})
        opts.update(kw)
        dirty = False
        if "text" in opts:
            self._text = str(opts.pop("text"))
            dirty = True
        if "command" in opts:
            self._command = opts.pop("command")
        if "bg" in opts:
            self._bg = str(opts.pop("bg"))
            dirty = True
        if "hover_bg" in opts:
            self._hover_bg = str(opts.pop("hover_bg"))
            dirty = True
        if "activebackground" in opts:
            val = str(opts.pop("activebackground"))
            self._active_bg = val
            if "hover_bg" not in kw:
                self._hover_bg = val
            dirty = True
        if "fg" in opts:
            self._fg = str(opts.pop("fg"))
            dirty = True
        if "hover_fg" in opts:
            self._hover_fg = str(opts.pop("hover_fg"))
            dirty = True
        if "activeforeground" in opts:
            self._hover_fg = str(opts.pop("activeforeground"))
            dirty = True
        if "border" in opts:
            self._border = opts.pop("border")
            dirty = True
        if "bottom_border" in opts:
            self._bottom_border = opts.pop("bottom_border")
            dirty = True
        if "parent_bg" in opts:
            self._parent_bg = str(opts.pop("parent_bg"))
            dirty = True
        if "radius" in opts:
            self._radius = int(opts.pop("radius"))
            dirty = True
        if "is_icon" in opts:
            self._is_icon = bool(opts.pop("is_icon"))
            dirty = True
        if "font_size_px" in opts:
            self._font_size_px = int(opts.pop("font_size_px"))
            dirty = True
        if "bold" in opts:
            self._bold = bool(opts.pop("bold"))
            dirty = True
        if "font" in opts:
            opts.pop("font")
        if "state" in opts:
            self._state = str(opts.pop("state"))
            super().configure(cursor="arrow" if self._state == "disabled" else "hand2")
            dirty = True
        res = super().configure(**opts) if opts else None
        if dirty:
            self._redraw()
        return res

    config = configure


def render_rounded_surface_image(
    width: int,
    height: int,
    *,
    bg_hex: str,
    parent_bg_hex: str,
    border_hex: str,
    accent_bottom_hex: Optional[str] = None,
    accent_bottom_px: int = 2,
    radius: int = 6,
    ss: int = 2,
) -> Image.Image:
    """Render a crisp 2x-supersampled rounded surface (for Win11 input boxes or segmented tracks)."""
    s = max(1, int(ss))
    w_hi = max(8, int(width) * s)
    h_hi = max(8, int(height) * s)
    rad_hi = min(radius * s, h_hi // 2, w_hi // 2)
    base = Image.new("RGBA", (w_hi, h_hi), _parse_hex_rgba(parent_bg_hex, 255))
    ov = Image.new("RGBA", (w_hi, h_hi), (0, 0, 0, 0))
    d = ImageDraw.Draw(ov)
    d.rounded_rectangle(
        [0, 0, w_hi - 1, h_hi - 1],
        radius=rad_hi,
        fill=_parse_hex_rgba(bg_hex, 255),
        outline=_parse_hex_rgba(border_hex, 255),
        width=max(1, s),
    )
    if accent_bottom_hex and accent_bottom_px > 0:
        # Clip a crisp bottom accent stripe inside the rounded shape
        mask = Image.new("L", (w_hi, h_hi), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, w_hi - 1, h_hi - 1], radius=rad_hi, fill=255)
        stripe = Image.new("RGBA", (w_hi, h_hi), (0, 0, 0, 0))
        ah = max(1, accent_bottom_px * s)
        ImageDraw.Draw(stripe).rectangle([0, h_hi - ah, w_hi, h_hi], fill=_parse_hex_rgba(accent_bottom_hex, 255))
        stripe.putalpha(Image.composite(stripe.split()[3], Image.new("L", (w_hi, h_hi), 0), mask))
        ov = Image.alpha_composite(ov, stripe)
    comp = Image.alpha_composite(base, ov)
    return comp.resize((max(4, w_hi // s), max(4, h_hi // s)), Image.Resampling.LANCZOS).convert("RGB")

