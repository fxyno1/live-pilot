"""
Independent colored `Pilot` pointer overlay, click-through target highlight box,
and in-app real-time target preview panel (v0.3).

Key guarantees:
- NEVER steals focus (`WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`).
- NEVER intercepts mouse clicks (`WS_EX_TRANSPARENT | WS_EX_LAYERED` click-through).
- Excluded from screen capture / OCR (`WDA_EXCLUDEFROMCAPTURE = 0x11` on Win10 2004+/Win11).
- Non-blocking smooth pointer trajectory scaled by distance (60..220 ms), immediately
  yields/parks if user moves their mouse or cancels.
- Clearly distinguishes states (`idle`, `pointing`, `moving`, `pending_click`, `selecting`,
  `opening`, `waiting`, `paused_yield`, `success`, `failed`, `stopped`).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import io
import math
import tkinter as tk
from typing import Callable, Optional, Tuple

from PIL import Image, ImageDraw, ImageTk

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WDA_EXCLUDEFROMCAPTURE = 0x00000011
SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
HWND_TOPMOST = ctypes.wintypes.HWND(-1)
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040


def _move_window_physical(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    """Position overlay in physical virtual-screen pixels (supports negative multi-monitor origins, zero focus steal)."""
    if _user32 is None or not hwnd:
        return
    _user32.SetWindowPos.argtypes = [
        ctypes.wintypes.HWND,
        ctypes.wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    _user32.SetWindowPos.restype = ctypes.wintypes.BOOL
    _user32.SetWindowPos(
        ctypes.wintypes.HWND(hwnd),
        HWND_TOPMOST,
        int(x),
        int(y),
        int(w),
        int(h),
        SWP_NOACTIVATE | SWP_SHOWWINDOW,
    )

STATE_COLORS = {
    "idle": "#0d9488",          # teal
    "pointing": "#0ea5e9",      # bright sky blue (point-only / "在哪")
    "moving": "#0284c7",        # blue
    "hover": "#0ea5e9",
    "pending_click": "#6366f1", # indigo pre-click landing feedback
    "selecting": "#0891b2",
    "opening": "#0f766e",
    "waiting": "#d97706",       # amber
    "paused_yield": "#f59e0b",  # amber-orange (user takeover yield)
    "success": "#16a34a",       # green (executed)
    "failed": "#dc2626",        # red
    "stopped": "#dc2626",       # red
}

_TRANSP_KEY = "#01fe01"


def _apply_click_through_exstyle(hwnd: int) -> None:
    if _user32 is None or not hwnd:
        return
    ex = int(_user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
    _user32.SetWindowLongW(
        hwnd,
        GWL_EXSTYLE,
        ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
    )
    try:
        from .screen_agent import register_overlay_hwnd
        register_overlay_hwnd(hwnd, default_visible=True)
    except Exception:
        pass


class PilotOverlay:
    """Click-through, non-activating, OCR-excluded floating colored「Pilot」pointer + target highlight frame."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_planned_move: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        self.master = master
        self.on_planned_move = on_planned_move
        self.top: Optional[tk.Toplevel] = None
        self.canvas: Optional[tk.Canvas] = None
        self._hwnd: int = 0
        self._box_top: Optional[tk.Toplevel] = None
        self._box_canvas: Optional[tk.Canvas] = None
        self._box_hwnd: int = 0
        self._visible = False
        self._box_visible = False
        self._cur_xy: Optional[Tuple[int, int]] = None
        self._anim_after_id: Optional[str] = None
        self._anim_seq: int = 0
        self._state = "idle"
        self._label = "Pilot"
        self._target_hwnd: Optional[int] = None
        self._target_rect: Optional[Tuple[int, int, int, int]] = None
        self._pulse = 0
        self._available = (_user32 is not None)

    def _ensure_window(self) -> None:
        if self.top is not None or not self._available:
            return
        top = tk.Toplevel(self.master)
        top.withdraw()
        top.overrideredirect(True)
        top.configure(bg=_TRANSP_KEY)
        top.attributes("-topmost", True)
        try:
            top.attributes("-transparentcolor", _TRANSP_KEY)
        except Exception:
            pass
        cv = tk.Canvas(top, width=300, height=100, bg=_TRANSP_KEY, highlightthickness=0, bd=0)
        cv.pack()
        top.update_idletasks()
        hwnd = int(_user32.GetParent(top.winfo_id()) or top.winfo_id())
        _apply_click_through_exstyle(hwnd)
        self.top = top
        self.canvas = cv
        self._hwnd = hwnd

    def _ensure_box_window(self) -> None:
        if self._box_top is not None or not self._available:
            return
        btop = tk.Toplevel(self.master)
        btop.withdraw()
        btop.overrideredirect(True)
        btop.configure(bg=_TRANSP_KEY)
        btop.attributes("-topmost", True)
        try:
            btop.attributes("-transparentcolor", _TRANSP_KEY)
        except Exception:
            pass
        bcv = tk.Canvas(btop, width=100, height=40, bg=_TRANSP_KEY, highlightthickness=0, bd=0)
        bcv.pack(fill="both", expand=True)
        btop.update_idletasks()
        bhwnd = int(_user32.GetParent(btop.winfo_id()) or btop.winfo_id())
        _apply_click_through_exstyle(bhwnd)
        self._box_top = btop
        self._box_canvas = bcv
        self._box_hwnd = bhwnd

    def _cancel_anim(self) -> None:
        if self._anim_after_id is not None:
            try:
                self.master.after_cancel(self._anim_after_id)
            except Exception:
                pass
            self._anim_after_id = None
        self._anim_seq += 1

    def _show_target_box(self, bbox_screen: Optional[Tuple[int, int, int, int]], state: str) -> None:
        if not self._available:
            return
        if bbox_screen is None:
            self._hide_target_box()
            return
        x0, y0, x1, y1 = [int(v) for v in bbox_screen]
        bw = max(12, x1 - x0)
        bh = max(12, y1 - y0)
        if bw > 1800 or bh > 1200:
            self._hide_target_box()
            return
        self._ensure_box_window()
        if self._box_top is None or self._box_canvas is None:
            return
        pad = 4
        w = bw + pad * 2
        h = bh + pad * 2
        color = STATE_COLORS.get(state, "#0d9488")
        self._box_canvas.configure(width=w, height=h)
        self._box_canvas.delete("all")
        self._box_canvas.create_rectangle(2, 2, w - 2, h - 2, outline=color, width=3)
        _move_window_physical(self._box_hwnd, x0 - pad, y0 - pad, w, h)
        self._box_visible = True

    def _hide_target_box(self) -> None:
        if self._box_top is not None and self._box_visible:
            try:
                _user32.ShowWindow(self._box_hwnd, SW_HIDE)
            except Exception:
                self._box_top.withdraw()
            self._box_visible = False

    def _place_instant(self, sx: int, sy: int) -> None:
        if self.top is None:
            return
        self._cur_xy = (int(sx), int(sy))
        if self.on_planned_move is not None:
            try:
                self.on_planned_move(int(sx), int(sy))
            except Exception:
                pass
        ox = int(sx) - 18
        oy = int(sy) - 18
        _move_window_physical(self._hwnd, ox, oy, 300, 100)
        self._visible = True

    def show_at(
        self,
        screen_x: int,
        screen_y: int,
        *,
        state: str = "moving",
        label: str = "Pilot",
        target_hwnd: Optional[int] = None,
        target_bbox_screen: Optional[Tuple[int, int, int, int]] = None,
        smooth: bool = True,
    ) -> None:
        if not self._available:
            return
        self._ensure_window()
        if self.top is None or self.canvas is None:
            return
        self._cancel_anim()
        self._state = state
        self._label = (label or "Pilot")[:28]
        self._target_hwnd = target_hwnd
        self._target_rect = target_bbox_screen
        self._pulse = (self._pulse + 1) % 20
        self._redraw()
        self._show_target_box(target_bbox_screen, state)

        dest_x, dest_y = int(screen_x), int(screen_y)
        start = self._cur_xy
        if not smooth or start is None or state in ("paused_yield", "stopped", "failed"):
            self._place_instant(dest_x, dest_y)
            return

        dist = math.hypot(dest_x - start[0], dest_y - start[1])
        if dist < 12:
            self._place_instant(dest_x, dest_y)
            return

        # Non-blocking smooth trajectory scaled by distance (60..220 ms)
        duration_ms = max(60.0, min(220.0, dist * 0.25))
        steps = max(3, min(12, int(round(duration_ms / 16.0))))
        seq = self._anim_seq
        sx0, sy0 = start

        def _tick(step_i: int) -> None:
            if seq != self._anim_seq or self.top is None:
                return
            t = min(1.0, step_i / float(steps))
            ease = 1.0 - (1.0 - t) * (1.0 - t)
            nx = int(round(sx0 + (dest_x - sx0) * ease))
            ny = int(round(sy0 + (dest_y - sy0) * ease))
            self._place_instant(nx, ny)
            if step_i < steps:
                self._anim_after_id = self.master.after(16, lambda: _tick(step_i + 1))
            else:
                self._anim_after_id = None

        _tick(1)

    def park_yield(self, label: str = "用户操作中，已让路") -> None:
        """Immediately stop animation and show non-intrusive amber yield state without pulling user cursor."""
        self._cancel_anim()
        self._state = "paused_yield"
        self._label = label[:28]
        self._hide_target_box()
        if self._visible and self.canvas is not None:
            self._redraw()

    def _redraw(self) -> None:
        if self.canvas is None:
            return
        cv = self.canvas
        cv.delete("all")
        color = STATE_COLORS.get(self._state, "#0d9488")
        # Pulsing/landing ring around exact tip (18, 18)
        r = 12 + (self._pulse % 6)
        ring_w = 3 if self._state in ("pointing", "pending_click") else 2
        cv.create_oval(18 - r, 18 - r, 18 + r, 18 + r, outline=color, width=ring_w)
        cv.create_oval(15, 15, 21, 21, fill=color, outline="white", width=1)
        # Arrow pointer body pointing to (18, 18)
        cv.create_polygon(
            18, 18,
            18, 44,
            25, 37,
            31, 49,
            36, 46,
            30, 34,
            40, 34,
            fill=color,
            outline="white",
            width=2,
        )
        pill_text = f"Pilot · {self._label}" if self._label and self._label != "Pilot" else "Pilot"
        w = min(250, max(66, 16 + len(pill_text) * 12))
        cv.create_rectangle(42, 22, 42 + w, 46, fill=color, outline="white", width=2)
        cv.create_text(42 + w / 2, 34, text=pill_text, fill="white", font=("Microsoft YaHei UI", 9, "bold"))

    def is_target_visible_and_unoccluded(self) -> bool:
        if _user32 is None or not self._target_hwnd or not self._cur_xy:
            return False
        h = int(self._target_hwnd)
        if not _user32.IsWindow(h) or not _user32.IsWindowVisible(h) or _user32.IsIconic(h):
            return False
        pt = ctypes.wintypes.POINT(self._cur_xy[0], self._cur_xy[1])
        hit = _user32.WindowFromPoint(pt)
        root = int(_user32.GetAncestor(hit, 2) or hit or 0) if hit else 0
        return root == h

    def hide(self) -> None:
        self._cancel_anim()
        self._hide_target_box()
        if self.top is not None and self._visible:
            try:
                _user32.ShowWindow(self._hwnd, SW_HIDE)
            except Exception:
                self.top.withdraw()
            self._visible = False

    def destroy(self) -> None:
        self.hide()
        try:
            from .screen_agent import unregister_overlay_hwnd
            unregister_overlay_hwnd(self._hwnd)
            unregister_overlay_hwnd(self._box_hwnd)
        except Exception:
            pass
        for attr in ("_box_top", "top"):
            win = getattr(self, attr, None)
            if win is not None:
                try:
                    win.destroy()
                except Exception:
                    pass
                setattr(self, attr, None)
        self.canvas = None
        self._box_canvas = None
        self._hwnd = 0
        self._box_hwnd = 0


class PilotPreviewPanel(tk.Frame):
    """
    In-app real-time preview of the bound window with overlaid colored「Pilot」pointer.
    Works seamlessly even when the target window is hidden behind other applications!
    """

    def __init__(self, parent: tk.Misc, *, bg: str = "#0f172a") -> None:
        super().__init__(parent, bg=bg, highlightthickness=1, highlightbackground="#cbd5e1")
        self._photo: Optional[ImageTk.PhotoImage] = None
        self._last_jpeg: Optional[bytes] = None
        self._client_size: Tuple[int, int] = (0, 0)
        self._pointer_client: Optional[Tuple[int, int]] = None
        self._pointer_bbox: Optional[Tuple[int, int, int, int]] = None
        self._pointer_state = "idle"
        self._pointer_label = "就绪"
        self._notice = "未绑定外部窗口（可先在上方「操作窗口」选择资源管理器、编辑器或浏览器）"

        header = tk.Frame(self, bg="#163239", padx=10, pady=5)
        header.pack(fill="x")
        tk.Label(header, text="实时预览  ·  Pilot 独立指针", bg="#163239", fg="#ffffff", font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.badge = tk.Label(header, text="待机", bg="#163239", fg="#9fd5c8", font=("Microsoft YaHei UI", 9))
        self.badge.pack(side="right")

        self.canvas = tk.Canvas(self, bg="#102127", highlightthickness=0, bd=0, height=220)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _e: self.redraw())

    def set_notice(self, text: str, state: str = "idle") -> None:
        self._notice = text
        self._pointer_state = state
        self.badge.configure(text=text[:18], fg="#fca5a5" if state in ("failed", "stopped") else "#fde68a" if state in ("waiting", "paused_yield") else "#9fd5c8")
        self.redraw()

    def set_frame(
        self,
        jpeg_bytes: Optional[bytes],
        client_size: Tuple[int, int],
        *,
        notice: str = "",
    ) -> None:
        self._last_jpeg = jpeg_bytes
        self._client_size = client_size
        if notice:
            self._notice = notice
        self.redraw()

    def set_pointer(
        self,
        client_xy: Optional[Tuple[int, int]],
        *,
        bbox_client: Optional[Tuple[int, int, int, int]] = None,
        state: str = "moving",
        label: str = "Pilot",
    ) -> None:
        self._pointer_client = client_xy
        self._pointer_bbox = bbox_client
        self._pointer_state = state
        self._pointer_label = (label or "Pilot")[:30]
        badge_fg = (
            "#86efac" if state == "success"
            else "#7dd3fc" if state == "pointing"
            else "#fca5a5" if state in ("failed", "stopped")
            else "#fde68a" if state in ("waiting", "paused_yield")
            else "#9fd5c8"
        )
        self.badge.configure(text=f"● {self._pointer_label}"[:24], fg=badge_fg)
        self.redraw()

    def clear_pointer(self) -> None:
        self._pointer_client = None
        self._pointer_bbox = None
        self._pointer_state = "idle"
        self._pointer_label = "就绪"
        self.badge.configure(text="就绪", fg="#9fd5c8")
        self.redraw()

    def redraw(self) -> None:
        cv = self.canvas
        cw = max(1, cv.winfo_width())
        ch = max(1, cv.winfo_height())
        cv.delete("all")
        if not self._last_jpeg or self._client_size[0] <= 0 or self._client_size[1] <= 0:
            cv.create_text(
                cw / 2,
                ch / 2,
                text=self._notice,
                fill="#cbd5e1",
                font=("Microsoft YaHei UI", 10),
                width=max(160, cw - 32),
                justify="center",
            )
            return

        try:
            src = Image.open(io.BytesIO(self._last_jpeg)).convert("RGB")
        except Exception:
            cv.create_text(cw / 2, ch / 2, text="画面解码失败", fill="#fca5a5", font=("Microsoft YaHei UI", 10))
            return

        iw, ih = src.size
        scale = min(cw / max(1, iw), ch / max(1, ih))
        dw = max(1, int(round(iw * scale)))
        dh = max(1, int(round(ih * scale)))
        ox = (cw - dw) // 2
        oy = (ch - dh) // 2

        resized = src.resize((dw, dh), Image.Resampling.BILINEAR)
        draw = ImageDraw.Draw(resized)
        color = STATE_COLORS.get(self._pointer_state, "#0d9488")

        def _map(x: float, y: float) -> Tuple[int, int]:
            return int(round(x * dw / max(1, self._client_size[0]))), int(round(y * dh / max(1, self._client_size[1])))

        if self._pointer_bbox is not None:
            x0, y0 = _map(self._pointer_bbox[0], self._pointer_bbox[1])
            x1, y1 = _map(self._pointer_bbox[2], self._pointer_bbox[3])
            draw.rectangle(
                (max(1, x0 - 2), max(1, y0 - 2), min(dw - 2, x1 + 2), min(dh - 2, y1 + 2)),
                outline=color,
                width=3,
            )

        if self._pointer_client is not None:
            px, py = _map(self._pointer_client[0], self._pointer_client[1])
            px = max(4, min(dw - 4, px))
            py = max(4, min(dh - 4, py))
            draw.ellipse((px - 11, py - 11, px + 11, py + 11), outline=color, width=2)
            draw.polygon([(px, py), (px, py + 20), (px + 6, py + 14), (px + 11, py + 23), (px + 15, py + 21), (px + 10, py + 12), (px + 18, py + 12)], fill=color, outline="white")

        self._photo = ImageTk.PhotoImage(resized)
        cv.create_image(ox, oy, anchor="nw", image=self._photo)

        if self._pointer_client is not None or self._pointer_state in ("pointing", "failed", "stopped", "success", "waiting", "paused_yield"):
            pill = f"Pilot · {self._pointer_label}"
            pw = min(cw - 16, max(90, 20 + len(pill) * 12))
            cv.create_rectangle(ox + 8, oy + dh - 30, ox + 8 + pw, oy + dh - 6, fill=color, outline="white", width=1)
            cv.create_text(ox + 8 + pw / 2, oy + dh - 18, text=pill, fill="white", font=("Microsoft YaHei UI", 9, "bold"))
