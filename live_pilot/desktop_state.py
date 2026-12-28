"""
Shared desktop frame state, revision versioning, multi-scale OCR caching, and stale-input
rejection (`input_nack`) for Live Pilot P0 / P0.5.

Key guarantees:
- Single capture per observation: OCR and VLM image encoding share the exact same `ScreenFrame`
  and run in parallel, guaranteeing 100% same-frame consistency.
- Strict non-renewing OCR cache: `last_observed` and `last_ocr_source` are stored separately.
  Cache age, revision, geometry, window identity, and image diffs are ALWAYS measured against
  the ORIGINAL successful OCR source frame — cache hits never renew TTL and OCR failures are
  never cached as valid empty results.
- Multi-scale local change detection: combines (1) coarse 160x100 8x5 tile diff, (2) fine
  640x400 16x10 tile diff (catching tiny new badges/text lines), and (3) exact native-pixel
  diff inside previous OCR bounding boxes (catching 12-16px glyph edits like "1" -> "2").
- No blind coordinate bypasses: `check_coordinate_freshness` NEVER skips checks based on a
  hardcoded bottom-84px threshold. Optional taskbar clicks are allowed ONLY when real Win32
  hit-testing confirms `Shell_TrayWnd` / `Shell_SecondaryTrayWnd`.
- Separate context transition flags: `hwnd_changed`, `title_changed`, `focus_changed`.
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_GA_ROOT = 2
_GRID_W = 160
_GRID_H = 100
_GRID_COLS = 8
_GRID_ROWS = 5
_FINE_W = 640
_FINE_H = 400
_FINE_COLS = 16
_FINE_ROWS = 10
_PIXEL_DIFF_THRESH = 12
_FINE_PIXEL_THRESH = 14
_TASKBAR_CLASSES = frozenset(("Shell_TrayWnd", "Shell_SecondaryTrayWnd"))


def _image_to_grid_gray(image: Any, size: Tuple[int, int] = (_GRID_W, _GRID_H)) -> Optional[np.ndarray]:
    if image is None:
        return None
    try:
        small = image.convert("L").resize(size)
        return np.asarray(small, dtype=np.int16)
    except Exception:
        return None


def _extract_bbox_patches(
    image: Any,
    elements: Sequence[Dict[str, Any]],
    *,
    origin_x: int = 0,
    origin_y: int = 0,
    max_boxes: int = 48,
) -> List[Tuple[Tuple[int, int, int, int], np.ndarray]]:
    """Extract compact native-resolution grayscale crops for OCR bounding boxes."""
    if image is None or not elements:
        return []
    iw, ih = getattr(image, "size", (0, 0))
    if iw <= 0 or ih <= 0:
        return []
    patches: List[Tuple[Tuple[int, int, int, int], np.ndarray]] = []
    for el in elements[:max_boxes]:
        bbox = el.get("bbox")
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        try:
            x0 = max(0, min(iw - 1, int(bbox[0]) - origin_x - 2))
            y0 = max(0, min(ih - 1, int(bbox[1]) - origin_y - 2))
            x1 = max(x0 + 1, min(iw, int(bbox[2]) - origin_x + 2))
            y1 = max(y0 + 1, min(ih, int(bbox[3]) - origin_y + 2))
            if (x1 - x0) * (y1 - y0) > 200_000:
                continue
            crop = image.crop((x0, y0, x1, y1)).convert("L")
            patches.append(((x0, y0, x1, y1), np.asarray(crop, dtype=np.int16)))
        except Exception:
            continue
    return patches


def _bbox_patches_changed(
    image: Any,
    patches: Sequence[Tuple[Tuple[int, int, int, int], np.ndarray]],
    *,
    pixel_thresh: int = 16,
    min_changed_px: int = 2,
) -> bool:
    if not patches:
        return False
    if image is None:
        return True
    for (x0, y0, x1, y1), prev_arr in patches:
        try:
            cur_arr = np.asarray(image.crop((x0, y0, x1, y1)).convert("L"), dtype=np.int16)
            if cur_arr.shape != prev_arr.shape:
                return True
            if int(np.count_nonzero(np.abs(cur_arr - prev_arr) > pixel_thresh)) >= min_changed_px:
                return True
        except Exception:
            return True
    return False


def compute_grid_diff(
    grid_a: Optional[np.ndarray],
    grid_b: Optional[np.ndarray],
    *,
    cols: int = _GRID_COLS,
    rows: int = _GRID_ROWS,
    pixel_thresh: int = _PIXEL_DIFF_THRESH,
) -> Tuple[float, float, int]:
    """Compare two downscaled grayscale grids and return `(global_frac, max_tile_frac, changed_tiles)`."""
    if grid_a is None or grid_b is None or grid_a.shape != grid_b.shape:
        return (1.0, 1.0, cols * rows)
    diff_mask = np.abs(grid_a - grid_b) > pixel_thresh
    global_frac = float(np.mean(diff_mask))
    h, w = diff_mask.shape
    th = max(1, h // rows)
    tw = max(1, w // cols)
    max_tile = 0.0
    changed_tiles = 0
    for r in range(rows):
        y0 = r * th
        y1 = h if r == rows - 1 else (r + 1) * th
        for c in range(cols):
            x0 = c * tw
            x1 = w if c == cols - 1 else (c + 1) * tw
            tile_frac = float(np.mean(diff_mask[y0:y1, x0:x1]))
            if tile_frac > max_tile:
                max_tile = tile_frac
            if tile_frac >= 0.008:
                changed_tiles += 1
    return (round(global_frac, 5), round(max_tile, 5), changed_tiles)


def _fine_grid_changed(
    fine_a: Optional[np.ndarray],
    fine_b: Optional[np.ndarray],
    *,
    pixel_thresh: int = _FINE_PIXEL_THRESH,
    max_changed_px_per_tile: int = 4,
) -> Tuple[bool, int]:
    """Detect small text / badge / cursor edits on a 640x400 grid (returns `(changed, max_tile_px)`)."""
    if fine_a is None or fine_b is None or fine_a.shape != fine_b.shape:
        return (True, 9999)
    diff_mask = np.abs(fine_a - fine_b) > pixel_thresh
    total_px = int(np.count_nonzero(diff_mask))
    if total_px == 0:
        return (False, 0)
    h, w = diff_mask.shape
    th = max(1, h // _FINE_ROWS)
    tw = max(1, w // _FINE_COLS)
    max_px = 0
    for r in range(_FINE_ROWS):
        y0 = r * th
        y1 = h if r == _FINE_ROWS - 1 else (r + 1) * th
        for c in range(_FINE_COLS):
            x0 = c * tw
            x1 = w if c == _FINE_COLS - 1 else (c + 1) * tw
            cnt = int(np.count_nonzero(diff_mask[y0:y1, x0:x1]))
            if cnt > max_px:
                max_px = cnt
            if cnt >= max_changed_px_per_tile:
                return (True, max_px)
    return (total_px >= max_changed_px_per_tile * 2, max_px)


def get_held_modifiers() -> List[str]:
    """Read currently pressed modifier keys via `GetAsyncKeyState` (zero hook overhead)."""
    if _user32 is None:
        return []
    out: List[str] = []
    for name, vks in (
        ("ctrl", (0x11, 0xA2, 0xA3)),
        ("alt", (0x12, 0xA4, 0xA5)),
        ("shift", (0x10, 0xA0, 0xA1)),
        ("win", (0x5B, 0x5C)),
    ):
        try:
            if any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in vks):
                out.append(name)
        except Exception:
            pass
    return out


def get_window_title_fast(hwnd: int) -> str:
    if _user32 is None or not hwnd:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(ctypes.c_void_p(int(hwnd)), buf, len(buf))
        return buf.value[:120]
    except Exception:
        return ""


def get_window_class_fast(hwnd: int) -> str:
    if _user32 is None or not hwnd:
        return ""
    try:
        from ctypes import wintypes
        _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        _user32.GetClassNameW.restype = ctypes.c_int
        buf = ctypes.create_unicode_buffer(128)
        _user32.GetClassNameW(wintypes.HWND(int(hwnd)), buf, len(buf))
        return buf.value
    except Exception:
        return ""


def default_hit_test_window_class(x: int, y: int) -> str:
    """Resolve the real top-level Win32 window class at screen point `(x, y)`."""
    if _user32 is None:
        return ""
    try:
        from ctypes import wintypes
        _user32.WindowFromPoint.argtypes = [wintypes.POINT]
        _user32.WindowFromPoint.restype = wintypes.HWND
        _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        _user32.GetAncestor.restype = wintypes.HWND
        pt = wintypes.POINT(int(x), int(y))
        hwnd = _user32.WindowFromPoint(pt)
        if not hwnd:
            return ""
        root = _user32.GetAncestor(hwnd, _GA_ROOT) or hwnd
        return get_window_class_fast(int(root))
    except Exception:
        return ""


def is_taskbar_point(
    x: Optional[int],
    y: Optional[int],
    *,
    hit_test_fn: Optional[Callable[[int, int], str]] = None,
) -> bool:
    """Return True ONLY when real hit-testing confirms `(x, y)` lands on a Windows taskbar."""
    if x is None or y is None:
        return False
    fn = hit_test_fn if hit_test_fn is not None else default_hit_test_window_class
    try:
        cls = str(fn(int(x), int(y)) or "").strip()
        return cls in _TASKBAR_CLASSES
    except Exception:
        return False


def get_window_pid_fast(hwnd: int) -> int:
    if _user32 is None or not hwnd:
        return 0
    try:
        pid = ctypes.wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(ctypes.wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def get_window_rect_and_dpi(hwnd: int) -> Tuple[Optional[Tuple[int, int, int, int]], int]:
    """Return `((left, top, right, bottom), dpi)` for `hwnd`, or `(None, 0)` when unavailable."""
    if not hwnd or _user32 is None:
        return (None, 0)
    rect: Optional[Tuple[int, int, int, int]] = None
    dpi = 0
    try:
        rc = ctypes.wintypes.RECT()
        if _user32.GetWindowRect(ctypes.wintypes.HWND(int(hwnd)), ctypes.byref(rc)):
            rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
    except Exception:
        rect = None
    try:
        get_dpi = getattr(_user32, "GetDpiForWindow", None)
        if get_dpi is not None:
            dpi = int(get_dpi(ctypes.wintypes.HWND(int(hwnd))) or 0)
    except Exception:
        dpi = 0
    return (rect, dpi)


def get_virtual_screen_rect() -> Optional[Tuple[int, int, int, int]]:
    """Return `(origin_x, origin_y, width, height)` of the Windows virtual desktop."""
    if _user32 is None:
        return None
    try:
        vx = int(_user32.GetSystemMetrics(76))
        vy = int(_user32.GetSystemMetrics(77))
        vw = int(_user32.GetSystemMetrics(78))
        vh = int(_user32.GetSystemMetrics(79))
        if vw > 0 and vh > 0:
            return (vx, vy, vw, vh)
    except Exception:
        pass
    return None


def capture_visible_windows_z(
    *,
    exclude_hwnds: Sequence[int] = (),
    exclude_pid: int = 0,
    limit: int = 48,
) -> List[Tuple[int, int, Tuple[int, int, int, int]]]:
    """Capture top-to-bottom visible non-iconic non-click-through windows `[(hwnd, pid, (l,t,r,b)), ...]`."""
    if _user32 is None:
        return []
    excl_h = {int(h) for h in (exclude_hwnds or ()) if int(h or 0) > 0}
    excl_p = int(exclude_pid or 0)
    out: List[Tuple[int, int, Tuple[int, int, int, int]]] = []
    try:
        from ctypes import wintypes
        _GWL_EXSTYLE = -20
        _WS_EX_TRANSPARENT = 0x00000020
        _WS_EX_TOOLWINDOW = 0x00000080
        _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lp):
            if len(out) >= limit:
                return False
            h = int(hwnd or 0)
            if not h or h in excl_h:
                return True
            if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
                return True
            ex = int(_user32.GetWindowLongW(hwnd, _GWL_EXSTYLE) or 0)
            if ex & _WS_EX_TRANSPARENT:
                return True
            pid_v = wintypes.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_v))
            p = int(pid_v.value)
            if not p or (excl_p > 0 and p == excl_p):
                return True
            rc = wintypes.RECT()
            if not _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                return True
            if rc.right <= rc.left or rc.bottom <= rc.top:
                return True
            # Skip tiny invisible tool windows (<= 2px)
            if (ex & _WS_EX_TOOLWINDOW) and (rc.right - rc.left) < 40 and (rc.bottom - rc.top) < 40:
                return True
            out.append((h, p, (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))))
            return True

        _user32.EnumWindows(_WNDENUMPROC(_cb), 0)
    except Exception:
        return []
    return out


@dataclass
class CachedFrameRecord:
    frame_id: int
    state_revision: int
    captured_monotonic_ms: float
    fg_hwnd: int
    focus_hwnd: int
    fg_title: str
    width: int
    height: int
    origin_x: int = 0
    origin_y: int = 0
    fg_pid: int = 0
    fg_rect: Optional[Tuple[int, int, int, int]] = None
    fg_dpi: int = 0
    screen_rect_at_capture: Optional[Tuple[int, int, int, int]] = None
    vlm_size: Optional[Tuple[int, int]] = None
    frame: Any = None
    grid_gray: Optional[np.ndarray] = None
    fine_gray: Optional[np.ndarray] = None
    ocr_patches: Optional[List[Tuple[Tuple[int, int, int, int], np.ndarray]]] = None
    vlm_jpeg_bytes: bytes = b""
    transition_mid_jpeg: bytes = b""
    ocr_elements: Optional[List[Dict[str, Any]]] = None
    ocr_lines: Optional[List[str]] = None
    ocr_source_frame_id: int = 0
    source: str = "observe_screen"  # "observe_screen" | "initial_frame" | "post_action" | "input_nack" | "wait_for_change"
    visible_windows_z: Optional[List[Tuple[int, int, Tuple[int, int, int, int]]]] = None

    def expected_window_at(
        self,
        x: int,
        y: int,
        *,
        exclude_hwnds: Sequence[int] = (),
        exclude_pid: int = 0,
    ) -> Tuple[int, int]:
        """Return `(hwnd, pid)` of the top-most visible non-Pilot window at `(x, y)` at capture time."""
        excl_h = {int(h) for h in (exclude_hwnds or ()) if int(h or 0) > 0}
        excl_p = int(exclude_pid or 0)
        for h, p, rect in (self.visible_windows_z or ()):
            if h in excl_h or (excl_p > 0 and p == excl_p):
                continue
            if rect[0] <= x < rect[2] and rect[1] <= y < rect[3]:
                return (int(h), int(p))
        if self.fg_hwnd > 0 and self.fg_hwnd not in excl_h and (excl_p <= 0 or self.fg_pid != excl_p):
            if self.fg_rect is None or (self.fg_rect[0] <= x < self.fg_rect[2] and self.fg_rect[1] <= y < self.fg_rect[3]):
                return (int(self.fg_hwnd), int(self.fg_pid or 0))
        return (0, 0)


class DesktopStateTracker:
    """Thread-safe coordinator for frame IDs, state revisions, strict OCR caching, and stale checks."""

    def __init__(
        self,
        *,
        ocr_cache_ttl_s: float = 2.5,
        global_diff_limit: float = 0.002,
        tile_diff_limit: float = 0.008,
        vlm_max_edge: int = 960,
        hit_test_class_fn: Optional[Callable[[int, int], str]] = None,
    ) -> None:
        self.ocr_cache_ttl_s = float(ocr_cache_ttl_s)
        self.global_diff_limit = float(global_diff_limit)
        self.tile_diff_limit = float(tile_diff_limit)
        self.vlm_max_edge = int(vlm_max_edge)
        self._hit_test_class_fn = hit_test_class_fn

        self._lock = threading.Lock()
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="lp-obs")
        self._frame_seq = 0
        self._state_rev = 0
        self._cmd_seq = 0
        self._last_observed: Optional[CachedFrameRecord] = None
        self._ocr_source: Optional[CachedFrameRecord] = None  # ONLY updated on REAL successful OCR!
        self._confirmed_commands: List[str] = []
        self._last_rtt_ms: float = 0.0
        self._dirty_monotonic_ms: float = 0.0

    @property
    def frame_id(self) -> int:
        with self._lock:
            return self._frame_seq

    @property
    def state_revision(self) -> int:
        with self._lock:
            return self._state_rev

    @property
    def last_observed(self) -> Optional[CachedFrameRecord]:
        with self._lock:
            return self._last_observed

    @property
    def ocr_source(self) -> Optional[CachedFrameRecord]:
        with self._lock:
            return self._ocr_source

    @property
    def last_dirty_monotonic_ms(self) -> float:
        with self._lock:
            return self._dirty_monotonic_ms

    def mark_screen_dirty(self) -> None:
        """Record that a visual side-effect occurred so cached frame reuse skips pre-action frames."""
        now_ms = time.monotonic() * 1000.0
        with self._lock:
            if now_ms > self._dirty_monotonic_ms:
                self._dirty_monotonic_ms = now_ms

    def next_command_id(self) -> str:
        with self._lock:
            self._cmd_seq += 1
            return f"cmd_{self._cmd_seq}"

    def bump_state_revision(self, reason: str = "") -> int:
        with self._lock:
            self._state_rev += 1
            # Any side-effect / foreground change immediately invalidates OCR cache!
            self._ocr_source = None
            return self._state_rev

    def record_rtt(self, rtt_ms: float) -> None:
        with self._lock:
            self._last_rtt_ms = round(float(rtt_ms or 0.0), 1)

    def record_confirmed_command(self, summary: str) -> None:
        s = str(summary or "").strip()[:80]
        if not s:
            return
        with self._lock:
            self._confirmed_commands.append(s)
            if len(self._confirmed_commands) > 6:
                del self._confirmed_commands[:-6]

    def _encode_vlm(self, frame: Any) -> Tuple[bytes, float]:
        t0 = time.perf_counter()
        jpg = b""
        try:
            if hasattr(frame, "get_vlm_jpeg"):
                jpg = frame.get_vlm_jpeg(max_edge=self.vlm_max_edge)
            elif hasattr(frame, "vlm_jpeg_bytes") and frame.vlm_jpeg_bytes:
                jpg = frame.vlm_jpeg_bytes
            elif hasattr(frame, "jpeg_bytes"):
                jpg = frame.jpeg_bytes
        except Exception:
            jpg = b""
        return jpg, round((time.perf_counter() - t0) * 1000.0, 1)

    def _check_ocr_cache_eligibility(
        self,
        src: Optional[CachedFrameRecord],
        *,
        now_ms: float,
        rev: int,
        fg_hwnd: int,
        focus_hwnd: int,
        fg_title: str,
        width: int,
        height: int,
        origin_x: int,
        origin_y: int,
        grid: Optional[np.ndarray],
        fine_grid: Optional[np.ndarray],
        image: Any,
    ) -> Tuple[bool, str, float, float, float, int]:
        """Return `(cache_hit, reason, age_ms, global_diff, max_tile_diff, changed_tiles)`."""
        if src is None or src.ocr_elements is None:
            return (False, "no_cache", 0.0, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)
        age_ms = max(0.0, now_ms - src.captured_monotonic_ms)
        if now_ms < src.captured_monotonic_ms:
            return (False, "clock_backwards", age_ms, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)
        if age_ms > self.ocr_cache_ttl_s * 1000.0:
            return (False, "ttl_expired", age_ms, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)
        if src.state_revision != rev:
            return (False, "revision_changed", age_ms, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)
        if src.fg_hwnd != int(fg_hwnd):
            return (False, "hwnd_changed", age_ms, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)
        if src.focus_hwnd != int(focus_hwnd):
            return (False, "focus_changed", age_ms, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)
        if src.fg_title != str(fg_title):
            return (False, "title_changed", age_ms, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)
        if (
            src.width != int(width)
            or src.height != int(height)
            or src.origin_x != int(origin_x)
            or src.origin_y != int(origin_y)
        ):
            return (False, "geometry_changed", age_ms, 1.0, 1.0, _GRID_COLS * _GRID_ROWS)

        global_diff, max_tile_diff, changed_tiles = compute_grid_diff(src.grid_gray, grid)
        if global_diff >= self.global_diff_limit:
            return (False, "global_diff", age_ms, global_diff, max_tile_diff, changed_tiles)
        if max_tile_diff >= self.tile_diff_limit:
            return (False, "local_tile_diff", age_ms, global_diff, max_tile_diff, changed_tiles)

        fine_changed, _max_px = _fine_grid_changed(src.fine_gray, fine_grid)
        if fine_changed:
            return (False, "fine_tile_diff", age_ms, global_diff, max_tile_diff, changed_tiles)

        if src.ocr_patches and _bbox_patches_changed(image, src.ocr_patches):
            return (False, "ocr_bbox_diff", age_ms, global_diff, max_tile_diff, changed_tiles)

        return (True, "hit", age_ms, global_diff, max_tile_diff, changed_tiles)

    def observe_and_cache(
        self,
        frame: Any,
        *,
        fg_hwnd: int,
        focus_hwnd: int,
        fg_title: str,
        include_ocr: bool,
        ocr_fn: Callable[[bytes], Dict[str, Any]],
        extract_fn: Callable[..., List[Dict[str, Any]]],
        prepare_vlm_jpeg: bool = True,
        source: str = "observe_screen",
        fresh_ocr: Optional[Dict[str, Any]] = None,
        fg_pid: int = 0,
    ) -> Tuple[CachedFrameRecord, Dict[str, Any]]:
        """Process one captured `ScreenFrame` with non-renewing multi-scale OCR cache and parallel VLM encoding."""
        now_ms = time.monotonic() * 1000.0
        img = getattr(frame, "image", None)
        fw = int(getattr(frame, "width", 0))
        fh = int(getattr(frame, "height", 0))
        ox = int(getattr(frame, "origin_x", 0))
        oy = int(getattr(frame, "origin_y", 0))
        grid = _image_to_grid_gray(img, (_GRID_W, _GRID_H))
        fine_grid = _image_to_grid_gray(img, (_FINE_W, _FINE_H))

        with self._lock:
            self._frame_seq += 1
            fid = self._frame_seq
            rev = self._state_rev
            prev_ocr_src = self._ocr_source

        cache_hit = False
        miss_reason = "ocr_skipped" if not include_ocr else "no_cache"
        ocr_age_ms = 0.0
        ocr_source_fid = 0
        global_diff = 1.0
        max_tile_diff = 1.0
        changed_tiles = _GRID_COLS * _GRID_ROWS

        if include_ocr and fresh_ocr is not None:
            miss_reason = "same_frame_ocr"
        elif include_ocr:
            (
                cache_hit,
                miss_reason,
                ocr_age_ms,
                global_diff,
                max_tile_diff,
                changed_tiles,
            ) = self._check_ocr_cache_eligibility(
                prev_ocr_src,
                now_ms=now_ms,
                rev=rev,
                fg_hwnd=fg_hwnd,
                focus_hwnd=focus_hwnd,
                fg_title=fg_title,
                width=fw,
                height=fh,
                origin_x=ox,
                origin_y=oy,
                grid=grid,
                fine_grid=fine_grid,
                image=img,
            )

        # Run VLM JPEG encoding in parallel with WinRT OCR so single capture feeds both!
        vlm_fut = self._pool.submit(self._encode_vlm, frame) if prepare_vlm_jpeg else None

        elements: List[Dict[str, Any]] = []
        lines_txt: List[str] = []
        ocr_ms = 0.0
        ocr_ok = False
        if include_ocr:
            if cache_hit and prev_ocr_src is not None:
                elements = list(prev_ocr_src.ocr_elements or [])
                lines_txt = list(prev_ocr_src.ocr_lines or [])
                ocr_source_fid = prev_ocr_src.ocr_source_frame_id or prev_ocr_src.frame_id
                ocr_ok = True
            else:
                t_ocr = time.perf_counter()
                try:
                    ocr_res = fresh_ocr if fresh_ocr is not None else ocr_fn(frame.jpeg_bytes)
                except Exception:
                    ocr_res = {"ok": False}
                ocr_ms = round((time.perf_counter() - t_ocr) * 1000.0, 1)
                if isinstance(ocr_res, dict) and ocr_res.get("ok"):
                    elements = extract_fn(
                        ocr_res,
                        origin_x=ox,
                        origin_y=oy,
                        limit=42,
                        frame_width=fw,
                        frame_height=fh,
                    )
                    lines_txt = [e["text"] for e in elements[:36]]
                    ocr_ok = True
                    ocr_source_fid = fid
                    ocr_age_ms = 0.0
                else:
                    miss_reason = "ocr_failed"
                    ocr_ok = False

        vlm_jpeg, vlm_ms = vlm_fut.result() if vlm_fut is not None else (b"", 0.0)
        vlm_size: Optional[Tuple[int, int]] = None
        if vlm_jpeg:
            try:
                import io as _io
                from PIL import Image as _Image
                with _Image.open(_io.BytesIO(vlm_jpeg)) as _vi:
                    vlm_size = (int(_vi.size[0]), int(_vi.size[1]))
            except Exception:
                vlm_size = None
        fg_rect, fg_dpi = get_window_rect_and_dpi(int(fg_hwnd))
        eff_fg_pid = int(fg_pid) if int(fg_pid or 0) > 0 else get_window_pid_fast(int(fg_hwnd))
        cap_screen_rect = get_virtual_screen_rect()
        import os as _os
        vis_z = capture_visible_windows_z(exclude_pid=_os.getpid())
        patches = (
            _extract_bbox_patches(img, elements, origin_x=ox, origin_y=oy)
            if (include_ocr and ocr_ok and not cache_hit)
            else None
        )
        rec = CachedFrameRecord(
            frame_id=fid,
            state_revision=rev,
            captured_monotonic_ms=now_ms,
            fg_hwnd=int(fg_hwnd),
            focus_hwnd=int(focus_hwnd),
            fg_title=str(fg_title),
            width=fw,
            height=fh,
            origin_x=ox,
            origin_y=oy,
            fg_pid=eff_fg_pid,
            fg_rect=fg_rect,
            fg_dpi=fg_dpi,
            screen_rect_at_capture=cap_screen_rect,
            vlm_size=vlm_size,
            frame=frame,
            grid_gray=grid,
            fine_gray=fine_grid,
            ocr_patches=patches,
            vlm_jpeg_bytes=vlm_jpeg,
            ocr_elements=elements if (include_ocr and ocr_ok) else None,
            ocr_lines=lines_txt if (include_ocr and ocr_ok) else None,
            ocr_source_frame_id=ocr_source_fid,
            source=source,
            visible_windows_z=vis_z,
        )
        with self._lock:
            self._last_observed = rec
            # CRITICAL (§2.2): NEVER renew `_ocr_source` on a cache hit and NEVER cache OCR failures!
            if include_ocr and not cache_hit:
                if ocr_ok:
                    self._ocr_source = rec
                else:
                    self._ocr_source = None

        metrics = {
            "frame_id": fid,
            "state_revision": rev,
            "ocr_cache_hit": cache_hit,
            "ocr_skipped": not include_ocr,
            "ocr_ok": ocr_ok,
            "ocr_source_frame_id": ocr_source_fid,
            "ocr_age_ms": round(ocr_age_ms, 1),
            "ocr_miss_reason": "" if cache_hit else miss_reason,
            "ocr_ms": ocr_ms,
            "vlm_encode_ms": vlm_ms,
            "global_diff": global_diff,
            "max_tile_diff": max_tile_diff,
            "changed_tiles": changed_tiles,
        }
        return rec, metrics

    def record_post_action_frame(
        self,
        frame: Any,
        *,
        fg_hwnd: int,
        focus_hwnd: int,
        fg_title: str,
        prev_record: Optional[CachedFrameRecord] = None,
        source: str = "post_action",
        ocr_fn: Optional[Callable[[bytes], Dict[str, Any]]] = None,
        extract_fn: Optional[Callable[..., List[Dict[str, Any]]]] = None,
        ocr_on_major_change: bool = True,
        prepare_vlm_jpeg: bool = True,
        fg_pid: int = 0,
    ) -> Tuple[CachedFrameRecord, Dict[str, Any]]:
        """Capture and register a fresh post-action frame with separate hwnd/title/focus flags."""
        now_ms = time.monotonic() * 1000.0
        img = getattr(frame, "image", None)
        fw = int(getattr(frame, "width", 0))
        fh = int(getattr(frame, "height", 0))
        ox = int(getattr(frame, "origin_x", 0))
        oy = int(getattr(frame, "origin_y", 0))
        grid = _image_to_grid_gray(img, (_GRID_W, _GRID_H))
        fine_grid = _image_to_grid_gray(img, (_FINE_W, _FINE_H))

        with self._lock:
            self._frame_seq += 1
            fid = self._frame_seq
            self._state_rev += 1
            rev = self._state_rev
            base = prev_record if prev_record is not None else self._last_observed
            self._ocr_source = None

        if base is None:
            global_diff, max_tile_diff, changed_tiles = (0.0, 0.0, 0)
        else:
            global_diff, max_tile_diff, changed_tiles = compute_grid_diff(base.grid_gray, grid)
        hwnd_changed = bool(base is not None and base.fg_hwnd != int(fg_hwnd))
        title_changed = bool(base is not None and base.fg_title != str(fg_title))
        focus_changed = bool(base is not None and base.focus_hwnd != int(focus_hwnd))
        context_changed = hwnd_changed or title_changed or focus_changed
        screen_changed = (base is not None and ((global_diff >= self.global_diff_limit) or (max_tile_diff >= self.tile_diff_limit))) or context_changed
        major_change = context_changed or (base is not None and ((global_diff >= 0.08) or (changed_tiles >= 10)))
        popup_change = bool(base is not None and max_tile_diff >= 0.35 and changed_tiles >= 4)

        vlm_fut = self._pool.submit(self._encode_vlm, frame) if prepare_vlm_jpeg else None
        elements: List[Dict[str, Any]] = []
        lines_txt: List[str] = []
        ocr_ms = 0.0
        ran_ocr = False
        ocr_ok = False
        ocr_inherited = False
        ocr_source_fid = 0
        if ocr_on_major_change and (major_change or popup_change or source == "input_nack") and ocr_fn is not None and extract_fn is not None:
            t_ocr = time.perf_counter()
            ran_ocr = True
            try:
                ocr_res = ocr_fn(frame.jpeg_bytes)
                ocr_ms = round((time.perf_counter() - t_ocr) * 1000.0, 1)
                if isinstance(ocr_res, dict) and ocr_res.get("ok"):
                    elements = extract_fn(
                        ocr_res,
                        origin_x=ox,
                        origin_y=oy,
                        limit=36,
                        frame_width=fw,
                        frame_height=fh,
                    )
                    lines_txt = [e["text"] for e in elements[:30]]
                    ocr_ok = True
                    ocr_source_fid = fid
            except Exception:
                ocr_ok = False
        elif (
            not ran_ocr
            and base is not None
            and not context_changed
            and base.ocr_elements
            and global_diff < 0.015
            and max_tile_diff < 0.12
            and (fw, fh, ox, oy) == (base.width, base.height, base.origin_x, base.origin_y)
        ):
            # Inherit verified unchanged OCR targets at 0ms cost so minor-change frames
            # do not emit empty target lists that cause the model to guess stale refs.
            patches_ok = (
                (base.ocr_patches is not None and not _bbox_patches_changed(img, base.ocr_patches))
                or (base.ocr_patches is None and global_diff < 0.005)
            )
            if patches_ok:
                elements = list(base.ocr_elements)
                lines_txt = list(base.ocr_lines or [])
                ocr_inherited = True
                ocr_source_fid = base.ocr_source_frame_id or base.frame_id
        vlm_jpeg, vlm_ms = vlm_fut.result() if vlm_fut is not None else (b"", 0.0)
        vlm_size: Optional[Tuple[int, int]] = None
        if vlm_jpeg:
            try:
                import io as _io
                from PIL import Image as _Image
                with _Image.open(_io.BytesIO(vlm_jpeg)) as _vi:
                    vlm_size = (int(_vi.size[0]), int(_vi.size[1]))
            except Exception:
                vlm_size = None
        fg_rect, fg_dpi = get_window_rect_and_dpi(int(fg_hwnd))
        eff_fg_pid = int(fg_pid) if int(fg_pid or 0) > 0 else get_window_pid_fast(int(fg_hwnd))
        cap_screen_rect = get_virtual_screen_rect()
        patches = (
            _extract_bbox_patches(img, elements, origin_x=ox, origin_y=oy)
            if ocr_ok
            else (base.ocr_patches if ocr_inherited and base is not None else None)
        )
        has_ocr_data = ocr_ok or ocr_inherited

        rec = CachedFrameRecord(
            frame_id=fid,
            state_revision=rev,
            captured_monotonic_ms=now_ms,
            fg_hwnd=int(fg_hwnd),
            focus_hwnd=int(focus_hwnd),
            fg_title=str(fg_title),
            width=fw,
            height=fh,
            origin_x=ox,
            origin_y=oy,
            fg_pid=eff_fg_pid,
            fg_rect=fg_rect,
            fg_dpi=fg_dpi,
            screen_rect_at_capture=cap_screen_rect,
            vlm_size=vlm_size,
            frame=frame,
            grid_gray=grid,
            fine_gray=fine_grid,
            ocr_patches=patches,
            vlm_jpeg_bytes=vlm_jpeg,
            ocr_elements=elements if has_ocr_data else None,
            ocr_lines=lines_txt if has_ocr_data else None,
            ocr_source_frame_id=ocr_source_fid,
            source=source,
        )
        with self._lock:
            self._last_observed = rec
            if ocr_ok:
                self._ocr_source = rec

        info = {
            "frame_id": fid,
            "state_revision": rev,
            "fg_hwnd": int(fg_hwnd),
            "focus_hwnd": int(focus_hwnd),
            "fg_title": str(fg_title)[:72],
            "hwnd_changed": hwnd_changed,
            "title_changed": title_changed,
            "focus_changed": focus_changed,
            "fg_changed": hwnd_changed,  # True app switch only (browser tab title changes use title_changed!)
            "context_changed": context_changed,
            "screen_changed": screen_changed,
            "major_change": major_change,
            "ran_ocr": ran_ocr,
            "ocr_ok": ocr_ok,
            "ocr_inherited": ocr_inherited,
            "ocr_source_frame_id": ocr_source_fid,
            "ocr_ms": ocr_ms,
            "ocr_elements_count": len(elements),
            "global_diff": global_diff,
            "max_tile_diff": max_tile_diff,
            "changed_tiles": changed_tiles,
            "vlm_encode_ms": vlm_ms,
        }
        return rec, info

    def check_coordinate_freshness(
        self,
        *,
        current_fg_hwnd: int,
        current_focus_hwnd: Optional[int] = None,
        current_fg_title: Optional[str] = None,
        current_fg_rect: Optional[Tuple[int, int, int, int]] = None,
        current_fg_dpi: int = 0,
        target_x: Optional[int] = None,
        target_y: Optional[int] = None,
        exclude_hwnds: Sequence[int] = (),
        expected_frame_id: Optional[int] = None,
        expected_state_revision: Optional[int] = None,
        current_screen_rect: Optional[Tuple[int, int, int, int]] = None,
        hit_test_class_fn: Optional[Callable[[int, int], str]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Validate whether coordinate-based input still matches the observed desktop context.

        Returns None when fresh, or a structured `input_nack` dict when stale.
        NO blind bottom-84px bypass: taskbar allowance requires real window hit-testing.
        """
        with self._lock:
            obs = self._last_observed
            cur_fid = self._frame_seq
            cur_rev = self._state_rev

        if expected_frame_id is not None and int(expected_frame_id) > 0 and int(expected_frame_id) < cur_fid:
            return {
                "reason": "stale_frame_id",
                "expected_frame_id": int(expected_frame_id),
                "current_frame_id": cur_fid,
                "state_revision": cur_rev,
            }
        if expected_state_revision is not None and int(expected_state_revision) >= 0 and int(expected_state_revision) < cur_rev:
            return {
                "reason": "stale_state_revision",
                "expected_state_revision": int(expected_state_revision),
                "current_state_revision": cur_rev,
                "frame_id": cur_fid,
            }

        if obs is None:
            return None

        # Validate monitor geometry/origin if available.
        # Compare against `obs.screen_rect_at_capture` when recorded so synthetic window/mock frames
        # aren't misclassified as monitor changes while real resolution/layout changes always trigger!
        if current_screen_rect is not None and len(current_screen_rect) == 4:
            cx, cy, cw, ch = (int(v) for v in current_screen_rect)
            exp_srect = obs.screen_rect_at_capture if obs.screen_rect_at_capture is not None else (obs.origin_x, obs.origin_y, obs.width, obs.height)
            if (cx, cy, cw, ch) != exp_srect:
                new_rev = self.bump_state_revision("screen_geometry_changed")
                return {
                    "reason": "screen_geometry_changed",
                    "base_frame_id": obs.frame_id,
                    "expected_rect": list(exp_srect),
                    "current_rect": [cx, cy, cw, ch],
                    "state_revision": new_rev,
                }

        # Reject out-of-bounds coordinates against observed screen bounds
        if obs.width > 0 and obs.height > 0 and target_x is not None and target_y is not None:
            tx, ty = int(target_x), int(target_y)
            if not (obs.origin_x <= tx < obs.origin_x + obs.width and obs.origin_y <= ty < obs.origin_y + obs.height):
                return {
                    "reason": "coord_out_of_bounds",
                    "base_frame_id": obs.frame_id,
                    "xy": [tx, ty],
                    "screen_rect": [obs.origin_x, obs.origin_y, obs.width, obs.height],
                    "state_revision": cur_rev,
                }

        excl = {int(h) for h in exclude_hwnds if h}
        obs_fg = int(obs.fg_hwnd or 0)
        now_fg = int(current_fg_hwnd or 0)
        if obs_fg and now_fg and obs_fg not in excl and now_fg not in excl and obs_fg != now_fg:
            # Allow cross-foreground clicks ONLY when real hit-testing confirms a genuine Windows taskbar!
            ht_fn = hit_test_class_fn if hit_test_class_fn is not None else self._hit_test_class_fn
            if target_x is not None and target_y is not None and is_taskbar_point(target_x, target_y, hit_test_fn=ht_fn):
                return None
            new_rev = self.bump_state_revision("fg_changed_before_coord_action")
            return {
                "reason": "stale_input_context",
                "base_frame_id": obs.frame_id,
                "expected_fg_hwnd": obs_fg,
                "current_fg_hwnd": now_fg,
                "current_fg_title": current_fg_title if current_fg_title is not None else get_window_title_fast(now_fg),
                "state_revision": new_rev,
            }

        # Same foreground HWND moved/resized or DPI changed -> reject stale target coordinates!
        if obs_fg and now_fg == obs_fg and obs_fg not in excl:
            if obs.fg_rect is not None and current_fg_rect is not None and tuple(current_fg_rect) != tuple(obs.fg_rect):
                ht_fn = hit_test_class_fn if hit_test_class_fn is not None else self._hit_test_class_fn
                if not (target_x is not None and target_y is not None and is_taskbar_point(target_x, target_y, hit_test_fn=ht_fn)):
                    new_rev = self.bump_state_revision("window_rect_changed")
                    return {
                        "reason": "window_rect_changed",
                        "base_frame_id": obs.frame_id,
                        "expected_window_rect": list(obs.fg_rect),
                        "current_window_rect": list(current_fg_rect),
                        "state_revision": new_rev,
                    }
            if obs.fg_dpi and current_fg_dpi and int(current_fg_dpi) != int(obs.fg_dpi):
                new_rev = self.bump_state_revision("window_dpi_changed")
                return {
                    "reason": "window_dpi_changed",
                    "base_frame_id": obs.frame_id,
                    "expected_dpi": int(obs.fg_dpi),
                    "current_dpi": int(current_fg_dpi),
                    "state_revision": new_rev,
                }

        # Same foreground HWND but title changed (e.g., browser tab/page navigated before click)
        if (
            obs_fg not in excl
            and now_fg not in excl
            and current_fg_title is not None
            and (obs.fg_title or current_fg_title)
            and str(current_fg_title) != obs.fg_title
        ):
            ht_fn = hit_test_class_fn if hit_test_class_fn is not None else self._hit_test_class_fn
            if target_x is not None and target_y is not None and is_taskbar_point(target_x, target_y, hit_test_fn=ht_fn):
                return None
            new_rev = self.bump_state_revision("title_changed_before_coord_action")
            return {
                "reason": "title_changed",
                "base_frame_id": obs.frame_id,
                "expected_title": obs.fg_title[:72],
                "current_title": str(current_fg_title)[:72],
                "state_revision": new_rev,
            }

        return None

    def prompt_metadata(self) -> Dict[str, Any]:
        now_ms = time.monotonic() * 1000.0
        with self._lock:
            obs = self._last_observed
            ocr_src = self._ocr_source
            fid = self._frame_seq
            rev = self._state_rev
            rtt = self._last_rtt_ms
            confirmed = list(self._confirmed_commands[-4:])
        meta: Dict[str, Any] = {
            "monotonic_s": round(now_ms / 1000.0, 2),
            "frame_id": fid,
            "state_revision": rev,
            "held_modifiers": get_held_modifiers(),
        }
        if obs is not None:
            meta["frame_age_ms"] = round(max(0.0, now_ms - obs.captured_monotonic_ms), 1)
        if ocr_src is not None:
            meta["ocr_source_frame_id"] = ocr_src.ocr_source_frame_id or ocr_src.frame_id
            meta["ocr_age_ms"] = round(max(0.0, now_ms - ocr_src.captured_monotonic_ms), 1)
        if rtt > 0:
            meta["last_rtt_ms"] = rtt
        if confirmed:
            meta["confirmed_commands"] = confirmed
        return meta

    def close(self) -> None:
        try:
            self._pool.shutdown(wait=False)
        except Exception:
            pass
