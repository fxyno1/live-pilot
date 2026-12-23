"""
Phase 1C-1: Pure-visual Win32 client-area observer for a PID/HWND-bound PilotTest window.

Strict separation from grading:
- NEVER queries HTTP `/state`, `/events`, seeds, or ground-truth JSON!
- Captures ONLY the bound window's client area via Win32 `PrintWindow(PW_RENDERFULLCONTENT)`.
- Independently verifies PID, HWND, visibility, non-iconic state, foreground focus,
  client origin/size stability (catches move/resize), and 5-point `WindowFromPoint` occlusion check.
- Runs WinRT OCR outside `ObservationHub` lock and publishes `ObservationRecord` with
  `capture_seq`, `capture_ts_ms`, `request_id`, `pid`, `hwnd`, and SHA-256 `frame_fingerprint`.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import io
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image

from ..grounding import LocalFastGrounder
from ..observation_wait import ObservationHub, ObservationRecord, extract_ocr_signals

_user32 = ctypes.windll.user32
_gdi32 = ctypes.windll.gdi32

try:
    _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

PW_RENDERFULLCONTENT = 0x00000002
DIB_RGB_COLORS = 0
BI_RGB = 0
GA_ROOT = 2

_user32.WindowFromPoint.argtypes = [ctypes.wintypes.POINT]
_user32.WindowFromPoint.restype = ctypes.wintypes.HWND
_user32.GetAncestor.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.UINT]
_user32.GetAncestor.restype = ctypes.wintypes.HWND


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


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", ctypes.wintypes.DWORD * 3)]


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


def find_hwnd_for_pid(pid: int, title_substr: str = "PilotTest") -> Optional[int]:
    matches: List[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(hwnd: int, _lparam: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        win_pid = ctypes.wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
        if int(win_pid.value) != int(pid):
            return True
        n = _user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(hwnd, buf, n + 1)
        if not title_substr or title_substr in buf.value:
            matches.append(int(hwnd))
            return False
        return True

    _user32.EnumWindows(_cb, 0)
    return matches[0] if matches else None


def get_window_pid(hwnd: int) -> int:
    win_pid = ctypes.wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
    return int(win_pid.value)


def get_window_rect(hwnd: int) -> Tuple[int, int, int, int]:
    rect = ctypes.wintypes.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return 0, 0, 0, 0
    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)


def get_client_rect_screen(hwnd: int) -> Tuple[int, int, int, int]:
    crect = ctypes.wintypes.RECT()
    if not _user32.GetClientRect(hwnd, ctypes.byref(crect)):
        return 0, 0, 0, 0
    pt = ctypes.wintypes.POINT(0, 0)
    if not _user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return 0, 0, 0, 0
    return int(pt.x), int(pt.y), int(pt.x + crect.right), int(pt.y + crect.bottom)


def get_window_dpi(hwnd: int) -> int:
    try:
        fn = _user32.GetDpiForWindow
        fn.argtypes = [ctypes.wintypes.HWND]
        fn.restype = ctypes.wintypes.UINT
        return int(fn(hwnd))
    except Exception:
        return 96


def check_client_occlusion(hwnd: int, client_screen: Tuple[int, int, int, int]) -> Tuple[bool, List[int]]:
    """
    Check 5 interior client-area sample points via `WindowFromPoint` + `GetAncestor(GA_ROOT)`.
    Returns (is_occluded, foreign_root_hwnds).
    """
    l, t, r, b = client_screen
    w, h = r - l, b - t
    if w <= 20 or h <= 20:
        return True, []
    samples = [
        (l + w // 2, t + h // 2),       # center
        (l + 60, t + 60),               # top-left toolbar area
        (r - 60, t + 60),               # top-right
        (l + 180, t + h // 2),          # draft list column
        (l + w // 2, b - 40),           # status bar
    ]
    foreign: List[int] = []
    for sx, sy in samples:
        hit = _user32.WindowFromPoint(ctypes.wintypes.POINT(sx, sy))
        root = int(_user32.GetAncestor(hit, GA_ROOT) or hit or 0) if hit else 0
        if root != int(hwnd):
            foreign.append(root)
    return len(foreign) > 0, foreign


@dataclass(frozen=True)
class VisualCapture:
    capture_seq: int
    capture_ts_ms: float
    request_id: str
    pid: int
    hwnd: int
    window_id: str
    dpi: int
    window_rect: Tuple[int, int, int, int]
    client_rect_screen: Tuple[int, int, int, int]
    client_size: Tuple[int, int]
    is_foreground: bool
    is_visible: bool
    is_iconic: bool
    occluded: bool
    foreign_hwnds: Tuple[int, ...]
    moved: bool
    resized: bool
    content_available: bool
    unavailable_reason: str
    jpeg_bytes: bytes
    frame_fingerprint: str
    capture_ms: float


def client_point_to_screen(
    client_rect_screen: Tuple[int, int, int, int],
    cx_px: int,
    cy_px: int,
) -> Tuple[int, int]:
    """Convert client-area pixel coordinates to physical desktop screen coordinates."""
    return int(client_rect_screen[0]) + int(cx_px), int(client_rect_screen[1]) + int(cy_px)


def check_target_point_occlusion(
    hwnd: int,
    client_rect_screen: Tuple[int, int, int, int],
    target_px: Tuple[int, int],
    target_bounds_norm: Optional[Dict[str, float]] = None,
    img_w: int = 0,
    img_h: int = 0,
) -> Tuple[bool, List[Tuple[int, int, int]]]:
    """
    Check exact target click point (plus ±6 px cross and target-bounds inset corners)
    in physical desktop screen coordinates via `WindowFromPoint` + `GetAncestor(GA_ROOT)`.
    Catches tiny popups that cover ONLY the target button/row!
    Returns (is_occluded, [(screen_x, screen_y, foreign_root_hwnd), ...]).
    """
    cl, ct, cr, cb = client_rect_screen
    cw, ch = cr - cl, cb - ct
    if cw <= 0 or ch <= 0:
        return True, []
    tx, ty = int(target_px[0]), int(target_px[1])
    if not (0 <= tx < cw and 0 <= ty < ch):
        return True, [(cl + tx, ct + ty, 0)]

    pts_client: List[Tuple[int, int]] = [
        (tx, ty),
        (max(0, tx - 6), ty),
        (min(cw - 1, tx + 6), ty),
        (tx, max(0, ty - 6)),
        (tx, min(ch - 1, ty + 6)),
    ]
    if target_bounds_norm and img_w > 0 and img_h > 0:
        bx0 = int(round(float(target_bounds_norm["x"]) * (img_w - 1) / 1000.0))
        by0 = int(round(float(target_bounds_norm["y"]) * (img_h - 1) / 1000.0))
        bx1 = int(round((float(target_bounds_norm["x"]) + float(target_bounds_norm["width"])) * (img_w - 1) / 1000.0))
        by1 = int(round((float(target_bounds_norm["y"]) + float(target_bounds_norm["height"])) * (img_h - 1) / 1000.0))
        ix0 = max(0, min(cw - 1, bx0 + 2))
        iy0 = max(0, min(ch - 1, by0 + 2))
        ix1 = max(0, min(cw - 1, bx1 - 2))
        iy1 = max(0, min(ch - 1, by1 - 2))
        pts_client.extend([(ix0, iy0), (ix1, iy0), (ix0, iy1), (ix1, iy1)])

    seen = set()
    foreign_hits: List[Tuple[int, int, int]] = []
    for cx, cy in pts_client:
        if (cx, cy) in seen:
            continue
        seen.add((cx, cy))
        sx, sy = client_point_to_screen(client_rect_screen, cx, cy)
        hit = _user32.WindowFromPoint(ctypes.wintypes.POINT(sx, sy))
        root = int(_user32.GetAncestor(hit, GA_ROOT) or hit or 0) if hit else 0
        if root != int(hwnd):
            foreign_hits.append((sx, sy, root))
    return len(foreign_hits) > 0, foreign_hits


def detect_pilot_selected_row_blue(
    jpeg_bytes: bytes,
    ocr_lines: Optional[List[Dict[str, Any]]] = None,
    *,
    num_rows: int = 5,
) -> Dict[str, Any]:
    """
    Pure-visual detector for PilotTest's blue selected row highlight (`#DBEAFE` fill, `#2563EB` border)
    by scanning the solid background strip inside the left draft list column (right of button text).
    Zero OCR character substitution; returns structured evidence for multi-evidence corroboration.
    """
    if not jpeg_bytes:
        return {"blue_selected_row_1based": None, "blue_ambiguous": False, "blue_row_ratios": {}}

    im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    w, h = im.size
    if w < 200 or h < 200:
        return {"blue_selected_row_1based": None, "blue_ambiguous": False, "blue_row_ratios": {}}

    # Horizontal background strip in list column: strictly right of "（文档项）" and left of preview pane.
    x0 = int(w * 0.43)
    x1 = int(w * 0.57)
    row_ys: List[int] = []
    if ocr_lines:
        # Derive 5 row y-centers from any line in the left list body containing "草稿" (even if bold 'C' -> '（'!)
        # or "文档" within the list column.
        list_y_vals: List[float] = []
        for l in ocr_lines:
            txt = str(l.get("text", "")).replace(" ", "")
            if "草稿" not in txt or "当前选中" in txt or "正在预览" in txt:
                continue
            words = l.get("words") or []
            if not words:
                continue
            lx0 = min(float(wd["x"]) for wd in words)
            ly0 = min(float(wd["y"]) for wd in words)
            ly1 = max(float(wd["y"]) + float(wd["h"]) for wd in words)
            cy = (ly0 + ly1) / 2.0
            if lx0 < w * 0.45 and h * 0.18 < cy < h * 0.89:
                list_y_vals.append(cy)
        list_y_vals.sort()
        # Deduplicate y values belonging to the same row (< 20 px apart)
        for yv in list_y_vals:
            if not row_ys or abs(yv - row_ys[-1]) > max(20.0, h * 0.04):
                row_ys.append(int(round(yv)))

    if len(row_ys) != num_rows:
        # Fallback: locate evenly spaced row button bands vertically between y=0.22*h and y=0.88*h
        # by finding rows where the background strip isn't page bg (#F8FAFC) or using 5 uniform centers.
        y_top = int(h * 0.25)
        y_bot = int(h * 0.86)
        step = (y_bot - y_top) / float(num_rows)
        row_ys = [int(round(y_top + (i + 0.5) * step)) for i in range(num_rows)]

    px = im.load()
    ratios: Dict[int, float] = {}
    blue_rows: List[int] = []
    for idx, cy in enumerate(row_ys, start=1):
        y0 = max(0, cy - max(4, int(h * 0.015)))
        y1 = min(h - 1, cy + max(4, int(h * 0.015)))
        total = 0
        blue = 0
        for y in range(y0, y1 + 1, 2):
            for x in range(x0, x1 + 1, 2):
                r, g, b = px[x, y]
                total += 1
                # PilotTest selected bg is #DBEAFE (219, 234, 254); unselected is #FFFFFF (255, 255, 255)
                if b >= 220 and (b - r) >= 20 and (g - r) >= 8:
                    blue += 1
        ratio = round(blue / max(1, total), 3)
        ratios[idx] = ratio
        if ratio >= 0.50:
            blue_rows.append(idx)

    return {
        "blue_selected_row_1based": blue_rows[0] if len(blue_rows) == 1 else None,
        "blue_ambiguous": len(blue_rows) >= 2,
        "blue_row_ratios": ratios,
        "row_y_centers": row_ys,
    }


def detect_selection_evidence(
    jpeg_bytes: bytes,
    ocr_lines: List[Dict[str, Any]],
    grounder: Optional[LocalFastGrounder] = None,
) -> Dict[str, Any]:
    """
    Combine pure-visual blue row highlight detection with an optional secondary local crop OCR
    check on the highlighted row (honestly recorded; zero fake character replacement).
    """
    info = detect_pilot_selected_row_blue(jpeg_bytes, ocr_lines=ocr_lines)
    sel_row = info.get("blue_selected_row_1based")
    crop_text = ""
    if sel_row is not None and grounder is not None and info.get("row_y_centers"):
        try:
            im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
            w, h = im.size
            cy = int(info["row_y_centers"][sel_row - 1])
            half_h = max(24, int(h * 0.048))
            crop = im.crop((int(w * 0.03), max(0, cy - half_h), int(w * 0.42), min(h, cy + half_h)))
            bio = io.BytesIO()
            crop.save(bio, format="PNG")
            res = grounder.ocr.recognize(bio.getvalue())
            if res.get("ok"):
                crop_text = " ".join(str(l.get("text", "")).strip() for l in (res.get("lines") or []))
        except Exception:
            crop_text = ""
    info["secondary_crop_ocr_text"] = crop_text
    return info


class PureVisualPilotObserver:
    """
    Pure-visual observer locked to a single PID + HWND.
    Zero access to `/state`, seed, or ground truth. Read-only (no input injection).
    """

    def __init__(self, expected_pid: int, expected_hwnd: int, grounder: LocalFastGrounder) -> None:
        self.expected_pid = int(expected_pid)
        self.expected_hwnd = int(expected_hwnd)
        self.window_id = f"hwnd_{self.expected_hwnd:x}"
        self.grounder = grounder
        self._capture_seq = 0
        self._baseline_origin: Optional[Tuple[int, int]] = None
        self._baseline_size: Optional[Tuple[int, int]] = None

    def anchor_geometry(self) -> Tuple[Tuple[int, int], Tuple[int, int]]:
        cl, ct, cr, cb = get_client_rect_screen(self.expected_hwnd)
        self._baseline_origin = (cl, ct)
        self._baseline_size = (cr - cl, cb - ct)
        return self._baseline_origin, self._baseline_size

    def _capture_client_jpeg(self, quality: int = 85) -> Tuple[bytes, int, int, Tuple[int, int, int, int], Tuple[int, int, int, int]]:
        hwnd = self.expected_hwnd
        wl, wt, wr, wb = get_window_rect(hwnd)
        cl, ct, cr, cb = get_client_rect_screen(hwnd)
        ww, wh = wr - wl, wb - wt
        cw, ch = cr - cl, cb - ct
        if ww <= 0 or wh <= 0 or cw <= 0 or ch <= 0:
            return b"", cw, ch, (wl, wt, wr, wb), (cl, ct, cr, cb)

        hdc_win = _user32.GetWindowDC(hwnd)
        hdc_mem = _gdi32.CreateCompatibleDC(hdc_win)
        hbmp = _gdi32.CreateCompatibleBitmap(hdc_win, ww, wh)
        old_obj = _gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = _user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)
            if not ok:
                ok = _user32.PrintWindow(hwnd, hdc_mem, 0)
            if not ok:
                return b"", cw, ch, (wl, wt, wr, wb), (cl, ct, cr, cb)

            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = ww
            bmi.bmiHeader.biHeight = -wh
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = BI_RGB

            buf = ctypes.create_string_buffer(ww * wh * 4)
            got = _gdi32.GetDIBits(hdc_mem, hbmp, 0, wh, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
            if got != wh:
                return b"", cw, ch, (wl, wt, wr, wb), (cl, ct, cr, cb)

            full_img = Image.frombuffer("RGB", (ww, wh), buf.raw, "raw", "BGRX", 0, 1)
            ox = max(0, cl - wl)
            oy = max(0, ct - wt)
            crop_box = (ox, oy, min(ww, ox + cw), min(wh, oy + ch))
            client_img = full_img.crop(crop_box)
            bio = io.BytesIO()
            client_img.save(bio, format="JPEG", quality=quality)
            return bio.getvalue(), client_img.width, client_img.height, (wl, wt, wr, wb), (cl, ct, cr, cb)
        finally:
            _gdi32.SelectObject(hdc_mem, old_obj)
            _gdi32.DeleteObject(hbmp)
            _gdi32.DeleteDC(hdc_mem)
            _user32.ReleaseDC(hwnd, hdc_win)

    def capture_frame(self, request_id: str = "", *, quality: int = 85) -> VisualCapture:
        t0 = _now_ms()
        self._capture_seq += 1
        hwnd = self.expected_hwnd
        exists = bool(_user32.IsWindow(hwnd))
        actual_pid = get_window_pid(hwnd) if exists else 0
        is_vis = bool(_user32.IsWindowVisible(hwnd)) if exists else False
        is_iconic = bool(_user32.IsIconic(hwnd)) if exists else True
        is_fg = exists and (int(_user32.GetForegroundWindow()) == hwnd)
        dpi = get_window_dpi(hwnd) if exists else 96

        reason = ""
        jpeg = b""
        cw = ch = 0
        wrect = (0, 0, 0, 0)
        crect = (0, 0, 0, 0)
        occluded = False
        foreign: List[int] = []
        moved = False
        resized = False

        if not exists:
            reason = "window_destroyed"
        elif actual_pid != self.expected_pid:
            reason = f"pid_changed:{actual_pid}!={self.expected_pid}"
        elif not is_vis:
            reason = "window_hidden"
        elif is_iconic:
            reason = "window_minimized"
        else:
            jpeg, cw, ch, wrect, crect = self._capture_client_jpeg(quality=quality)
            if self._baseline_origin is None or self._baseline_size is None:
                self._baseline_origin = (crect[0], crect[1])
                self._baseline_size = (cw, ch)
            else:
                if (crect[0], crect[1]) != self._baseline_origin:
                    moved = True
                if (cw, ch) != self._baseline_size:
                    resized = True
            occluded, foreign = check_client_occlusion(hwnd, crect)
            if not jpeg:
                reason = "capture_failed"
            elif moved:
                reason = "window_moved"
            elif resized:
                reason = "window_resized"
            elif occluded:
                reason = "window_occluded"
            elif not is_fg:
                reason = "focus_lost"

        available = bool(jpeg) and not reason and is_fg and not occluded and not moved and not resized
        fp = hashlib.sha256(jpeg).hexdigest()[:16] if jpeg else ""
        return VisualCapture(
            capture_seq=self._capture_seq,
            capture_ts_ms=t0,
            request_id=request_id,
            pid=actual_pid,
            hwnd=hwnd,
            window_id=self.window_id,
            dpi=dpi,
            window_rect=wrect,
            client_rect_screen=crect,
            client_size=(cw, ch),
            is_foreground=is_fg,
            is_visible=is_vis,
            is_iconic=is_iconic,
            occluded=occluded,
            foreign_hwnds=tuple(foreign),
            moved=moved,
            resized=resized,
            content_available=available,
            unavailable_reason=reason,
            jpeg_bytes=jpeg,
            frame_fingerprint=fp,
            capture_ms=round(_now_ms() - t0, 3),
        )

    def make_point_occlusion_checker(self):
        """Return a commit-time occlusion checker bound to this observer's exact HWND & live client rect."""
        def _checker(
            point_px: Tuple[int, int],
            target_bounds_norm: Optional[Dict[str, float]],
            img_w: int,
            img_h: int,
        ) -> Tuple[bool, str]:
            crect = get_client_rect_screen(self.expected_hwnd)
            occ, hits = check_target_point_occlusion(
                self.expected_hwnd,
                crect,
                point_px,
                target_bounds_norm=target_bounds_norm,
                img_w=img_w,
                img_h=img_h,
            )
            if occ:
                return True, f"foreign_hwnds:{[hex(h[2]) for h in hits[:3]]}"
            return False, ""
        return _checker

    def capture_and_publish(
        self,
        hub: ObservationHub,
        *,
        task_id: str,
        revision: int,
        request_id: str = "",
        skip_ocr_if_unavailable: bool = True,
        collect_selection_evidence: bool = True,
    ) -> Tuple[VisualCapture, ObservationRecord, float]:
        cap = self.capture_frame(request_id=request_id)
        ocr_lines: List[Dict[str, Any]] = []
        ocr_ms = 0.0
        sel_evidence: Optional[Dict[str, Any]] = None
        if cap.jpeg_bytes and (cap.content_available or not skip_ocr_if_unavailable):
            t_ocr = _now_ms()
            ocr_res = self.grounder.ocr.recognize(cap.jpeg_bytes)
            ocr_ms = round(_now_ms() - t_ocr, 3)
            if ocr_res.get("ok"):
                ocr_lines = list(ocr_res.get("lines") or [])
                if collect_selection_evidence:
                    # Only inspect row highlight when frame resembles PilotTest draft list
                    if "刷新列表" in extract_ocr_signals(ocr_lines).full_compact:
                        sel_evidence = detect_selection_evidence(cap.jpeg_bytes, ocr_lines, grounder=self.grounder)

        meta: Dict[str, Any] = {
            "dpi": cap.dpi,
            "occluded": cap.occluded,
            "moved": cap.moved,
            "resized": cap.resized,
            "unavailable_reason": cap.unavailable_reason,
            "capture_ms": cap.capture_ms,
            "ocr_ms": ocr_ms,
            "client_rect_screen": list(cap.client_rect_screen),
        }
        if sel_evidence is not None:
            meta["selection_evidence"] = sel_evidence

        obs = hub.publish(
            window_id=cap.window_id,
            task_id=task_id,
            revision=revision,
            frame_id=f"pv_f{cap.capture_seq}_{cap.frame_fingerprint[:8] or 'empty'}",
            img_w=cap.client_size[0],
            img_h=cap.client_size[1],
            is_foreground=cap.is_foreground,
            ocr_lines=ocr_lines,
            request_id=cap.request_id,
            content_available=cap.content_available,
            frame_fingerprint=cap.frame_fingerprint,
            pid=cap.pid,
            hwnd=cap.hwnd,
            capture_ts_ms=cap.capture_ts_ms,
            capture_seq=cap.capture_seq,
            source="pure_visual_printwindow",
            meta=meta,
        )
        return cap, obs, ocr_ms
