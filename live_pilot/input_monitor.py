"""
Physical input monitor, three-record pointer tracker, multi-DPI coordinate math,
and guarded system cursor visibility helper for Live Pilot v0.3.

Privacy & safety invariants:
- Only active during an explicit Live Pilot session (`start()` / `stop()`).
- Distinguishes Pilot-injected `SendInput` events via both `LLMHF_INJECTED` / `LLKHF_INJECTED`
  and process-local `dwExtraInfo` (`PILOT_INPUT_EXTRA_INFO`). Ambiguous or non-Pilot events
  always count as user takeover.
- Stores ONLY input category, monotonic timestamp, necessary cursor coordinates, and
  button/modifier down state. NEVER logs typed characters, key codes, or unrelated window content.
- Hook callbacks never perform OCR, model calls, or blocking UI work.
- System cursor remains visible by default; `MagShowSystemCursor` is only used when
  explicitly enabled and verified, with automatic exit/freeze/focus-loss recovery.
"""

from __future__ import annotations

import atexit
import ctypes
import ctypes.wintypes
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E

LLMHF_INJECTED = 0x00000001
LLKHF_INJECTED = 0x00000010
LLKHF_UP = 0x00000080

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# 0xE001 = MOUSEEVENTF_MOVE (0x0001) | MOUSEEVENTF_MOVE_NOCOALESCE (0x2000)
#          | MOUSEEVENTF_VIRTUALDESK (0x4000) | MOUSEEVENTF_ABSOLUTE (0x8000)
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_ABS_VIRTUAL_NOCOALESCE = (
    MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
)

# Unique process-local marker written to dwExtraInfo for Pilot's own SendInput events.
PILOT_INPUT_EXTRA_INFO = (0x4C505633 ^ (os.getpid() & 0xFFFF)) & 0xFFFFFFFF

_MODIFIER_VKS = {0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", ctypes.wintypes.POINT),
        ("mouseData", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", ctypes.wintypes.DWORD),
        ("scanCode", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


@dataclass(frozen=True)
class VirtualScreenMetrics:
    left: int
    top: int
    width: int
    height: int


def get_virtual_screen_metrics() -> VirtualScreenMetrics:
    if _user32 is None:
        return VirtualScreenMetrics(0, 0, 1920, 1080)
    vx = int(_user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(_user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = max(1, int(_user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)))
    vh = max(1, int(_user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)))
    return VirtualScreenMetrics(vx, vy, vw, vh)


def physical_to_virtual_abs(
    x_px: int,
    y_px: int,
    metrics: Optional[VirtualScreenMetrics] = None,
) -> Tuple[int, int]:
    """
    Map physical desktop pixel `(x_px, y_px)` (supporting multi-monitor negative origins)
    into `[0, 65535]` absolute virtual-screen coordinates for Win32 `SendInput`.
    """
    m = metrics or get_virtual_screen_metrics()
    denom_w = max(1, m.width - 1)
    denom_h = max(1, m.height - 1)
    ax = int(round((int(x_px) - m.left) * 65535.0 / denom_w))
    ay = int(round((int(y_px) - m.top) * 65535.0 / denom_h))
    ax = max(0, min(65535, ax))
    ay = max(0, min(65535, ay))
    return ax, ay


def get_physical_cursor_pos() -> Optional[Tuple[int, int]]:
    """Read real physical cursor position in desktop pixels."""
    if _user32 is None:
        return None
    pt = ctypes.wintypes.POINT()
    fn = getattr(_user32, "GetPhysicalCursorPos", None) or _user32.GetCursorPos
    if fn(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    if _user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return None


def get_monitor_info_at_point(x_px: int, y_px: int) -> Dict[str, Any]:
    """Return monitor rect and DPI for the display containing physical `(x_px, y_px)`."""
    if _user32 is None:
        return {"rect": (0, 0, 1920, 1080), "dpi": 96, "scale": 1.0}

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.wintypes.DWORD),
            ("rcMonitor", ctypes.wintypes.RECT),
            ("rcWork", ctypes.wintypes.RECT),
            ("dwFlags", ctypes.wintypes.DWORD),
        ]

    pt = ctypes.wintypes.POINT(int(x_px), int(y_px))
    hmon = _user32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
    rect = (0, 0, 1920, 1080)
    if hmon:
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(mi)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            rect = (int(mi.rcMonitor.left), int(mi.rcMonitor.top), int(mi.rcMonitor.right), int(mi.rcMonitor.bottom))
    dpi = 96
    try:
        shcore = ctypes.windll.shcore
        dx = ctypes.c_uint(96)
        dy = ctypes.c_uint(96)
        if hmon and shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
            dpi = int(dx.value) or 96
    except Exception:
        pass
    return {"rect": rect, "dpi": dpi, "scale": round(dpi / 96.0, 3)}


class PointerStateTracker:
    """
    Maintains THREE strictly separate coordinate records in physical desktop pixels:
    1. `user_cursor_pos`: last confirmed real user cursor position
    2. `pilot_planned_pos`: Pilot's planned/animated overlay position (NEVER used as click ground truth)
    3. `system_cursor_pos`: latest OS cursor position sample
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        init_pos = get_physical_cursor_pos()
        self.user_cursor_pos: Optional[Tuple[int, int]] = init_pos
        self.pilot_planned_pos: Optional[Tuple[int, int]] = None
        self.system_cursor_pos: Optional[Tuple[int, int]] = init_pos
        self.user_last_moved_ms: float = 0.0
        self.pilot_last_moved_ms: float = 0.0

    def sample_system_cursor(self) -> Optional[Tuple[int, int]]:
        pos = get_physical_cursor_pos()
        if pos is not None:
            with self._lock:
                self.system_cursor_pos = pos
        return pos

    def record_user_cursor(self, x: int, y: int, ts_ms: Optional[float] = None) -> None:
        with self._lock:
            self.user_cursor_pos = (int(x), int(y))
            self.system_cursor_pos = (int(x), int(y))
            self.user_last_moved_ms = _now_ms() if ts_ms is None else ts_ms

    def record_pilot_planned(self, x: int, y: int, ts_ms: Optional[float] = None) -> None:
        with self._lock:
            self.pilot_planned_pos = (int(x), int(y))
            self.pilot_last_moved_ms = _now_ms() if ts_ms is None else ts_ms

    def clear_pilot_planned(self) -> None:
        with self._lock:
            self.pilot_planned_pos = None

    def snapshot(self) -> Dict[str, Any]:
        sys_pos = get_physical_cursor_pos()
        with self._lock:
            if sys_pos is not None:
                self.system_cursor_pos = sys_pos
            return {
                "user_cursor_pos": list(self.user_cursor_pos) if self.user_cursor_pos else None,
                "pilot_planned_pos": list(self.pilot_planned_pos) if self.pilot_planned_pos else None,
                "system_cursor_pos": list(self.system_cursor_pos) if self.system_cursor_pos else None,
            }


@dataclass(frozen=True)
class InputActivitySnapshot:
    healthy: bool
    user_active: bool
    last_category: str
    last_user_input_ms: float
    idle_ms: float
    mouse_buttons_down: int
    modifiers_down: int
    total_user_events: int
    total_pilot_events: int
    error: str = ""


class PhysicalInputMonitor:
    """
    Monitors physical mouse and keyboard activity during an active Live Pilot session.

    - Uses `WH_MOUSE_LL` (14) and `WH_KEYBOARD_LL` (13) on a dedicated message-loop thread
      when running on Win32 desktop; falls back cleanly to non-hooked state in tests if
      `install_hooks=False`.
    - Filters out Pilot's own injected events using `(flags & INJECTED) and dwExtraInfo == PILOT_INPUT_EXTRA_INFO`.
    - Any uncertain or non-Pilot input marks user activity immediately and invokes `on_user_activity(category)`.
    """

    def __init__(
        self,
        *,
        on_user_activity: Optional[Callable[[str], None]] = None,
        pointer_tracker: Optional[PointerStateTracker] = None,
        idle_threshold_ms: float = 600.0,
        move_jitter_px: int = 3,
        install_hooks: bool = True,
    ) -> None:
        self.on_user_activity = on_user_activity
        self.pointer_tracker = pointer_tracker or PointerStateTracker()
        self.idle_threshold_ms = float(idle_threshold_ms)
        self.move_jitter_px = max(0, int(move_jitter_px))
        self.install_hooks = bool(install_hooks)

        self._lock = threading.Lock()
        self._running = False
        self._healthy = False
        self._error = ""
        self._thread: Optional[threading.Thread] = None
        self._thread_id: int = 0
        self._ready_ev = threading.Event()
        self._mouse_hook: Any = None
        self._kbd_hook: Any = None
        self._mouse_proc_ref: Any = None
        self._kbd_proc_ref: Any = None

        self._last_category = "none"
        self._last_user_input_ms = 0.0
        self._last_move_xy: Optional[Tuple[int, int]] = None
        self._mouse_buttons_down: set[str] = set()
        self._modifiers_down: int = 0
        self._other_keys_down: int = 0
        self._total_user_events = 0
        self._total_pilot_events = 0

    @property
    def is_healthy(self) -> bool:
        with self._lock:
            return self._running and self._healthy

    def start(self) -> bool:
        with self._lock:
            if self._running:
                return self._healthy
            self._running = True
            self._error = ""
            if not self.install_hooks or _user32 is None or _kernel32 is None:
                self._healthy = True
                return True

        self._ready_ev.clear()
        t = threading.Thread(target=self._hook_thread_main, daemon=True)
        self._thread = t
        t.start()
        self._ready_ev.wait(timeout=1.5)
        return self.is_healthy

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._healthy = False
            tid = self._thread_id
            t = self._thread
        if tid and _user32 is not None:
            try:
                _user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if t is not None and t.is_alive():
            t.join(timeout=1.2)
        with self._lock:
            self._thread = None
            self._thread_id = 0
            self._mouse_buttons_down.clear()
            self._modifiers_down = 0
            self._other_keys_down = 0

    def _classify_and_record(
        self,
        *,
        kind: str,
        category: str,
        injected: bool,
        extra_info: int,
        pt_xy: Optional[Tuple[int, int]] = None,
        is_down: Optional[bool] = None,
        is_modifier: bool = False,
        ts_ms: Optional[float] = None,
    ) -> bool:
        """
        Process one low-level input event WITHOUT storing typed content or key values.
        Returns True if treated as user activity.
        """
        now = _now_ms() if ts_ms is None else ts_ms
        # Only events explicitly injected by THIS process with our exact marker are Pilot's own!
        if injected and (int(extra_info) & 0xFFFFFFFF) == PILOT_INPUT_EXTRA_INFO:
            with self._lock:
                self._total_pilot_events += 1
            return False

        notify = False
        with self._lock:
            if category == "move" and pt_xy is not None:
                if self._last_move_xy is not None:
                    dx = abs(pt_xy[0] - self._last_move_xy[0])
                    dy = abs(pt_xy[1] - self._last_move_xy[1])
                    if dx <= self.move_jitter_px and dy <= self.move_jitter_px and not self._mouse_buttons_down:
                        return False
                self._last_move_xy = pt_xy

            self._total_user_events += 1
            self._last_category = category
            self._last_user_input_ms = now

            if kind == "mouse" and pt_xy is not None:
                self.pointer_tracker.record_user_cursor(pt_xy[0], pt_xy[1], ts_ms=now)

            if category.startswith("button_"):
                btn = category.split("_", 1)[1]
                if is_down:
                    self._mouse_buttons_down.add(btn)
                else:
                    self._mouse_buttons_down.discard(btn)
            elif kind == "key":
                if is_modifier:
                    if is_down:
                        self._modifiers_down = min(8, self._modifiers_down + 1)
                    else:
                        self._modifiers_down = max(0, self._modifiers_down - 1)
                else:
                    if is_down:
                        self._other_keys_down = min(16, self._other_keys_down + 1)
                    else:
                        self._other_keys_down = max(0, self._other_keys_down - 1)
            notify = True

        if notify and self.on_user_activity is not None:
            try:
                self.on_user_activity(category)
            except Exception:
                pass
        return True

    def inject_test_event(
        self,
        *,
        kind: str,
        category: str,
        injected: bool = False,
        extra_info: int = 0,
        pt_xy: Optional[Tuple[int, int]] = None,
        is_down: Optional[bool] = None,
        is_modifier: bool = False,
        ts_ms: Optional[float] = None,
    ) -> bool:
        """Deterministic hook-free event injection for unit tests & isolated verification."""
        return self._classify_and_record(
            kind=kind,
            category=category,
            injected=injected,
            extra_info=extra_info,
            pt_xy=pt_xy,
            is_down=is_down,
            is_modifier=is_modifier,
            ts_ms=ts_ms,
        )

    def snapshot(self, *, idle_ms: Optional[float] = None, now_ms: Optional[float] = None) -> InputActivitySnapshot:
        thresh = self.idle_threshold_ms if idle_ms is None else float(idle_ms)
        now = _now_ms() if now_ms is None else now_ms
        # Also query live Win32 mouse button/modifier state so held buttons/modifiers are never missed
        live_btn_down = 0
        live_mod_down = 0
        if _user32 is not None and self.install_hooks:
            for vk in (1, 2, 4):
                if _user32.GetAsyncKeyState(vk) & 0x8000:
                    live_btn_down += 1
            for vk in (0x10, 0x11, 0x12, 0x5B, 0x5C):
                if _user32.GetAsyncKeyState(vk) & 0x8000:
                    live_mod_down += 1
        with self._lock:
            since = (now - self._last_user_input_ms) if self._last_user_input_ms > 0 else 1e9
            # Clear stale non-modifier key-down if a focus change swallowed key-up (no auto-repeat for >3s)
            if self.install_hooks and self._other_keys_down > 0 and since > 3000.0:
                self._other_keys_down = 0
            btns = max(len(self._mouse_buttons_down), live_btn_down)
            mods = max(self._modifiers_down, live_mod_down)
            active = (btns > 0) or (mods > 0) or (self._other_keys_down > 0) or (since < thresh)
            return InputActivitySnapshot(
                healthy=self._running and self._healthy,
                user_active=active,
                last_category=self._last_category,
                last_user_input_ms=self._last_user_input_ms,
                idle_ms=round(since, 2),
                mouse_buttons_down=btns,
                modifiers_down=mods,
                total_user_events=self._total_user_events,
                total_pilot_events=self._total_pilot_events,
                error=self._error,
            )

    def is_user_idle(self, *, idle_ms: Optional[float] = None, now_ms: Optional[float] = None) -> bool:
        snap = self.snapshot(idle_ms=idle_ms, now_ms=now_ms)
        return snap.healthy and not snap.user_active

    def _hook_thread_main(self) -> None:
        assert _user32 is not None and _kernel32 is not None
        self._thread_id = int(_kernel32.GetCurrentThreadId())
        hook_proc_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM)

        def _mouse_cb(nCode: int, wParam: int, lParam: int) -> int:
            if nCode >= 0 and lParam:
                info = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                injected = bool(info.flags & LLMHF_INJECTED)
                xy = (int(info.pt.x), int(info.pt.y))
                msg = int(wParam)
                if msg == WM_MOUSEMOVE:
                    self._classify_and_record(kind="mouse", category="move", injected=injected, extra_info=info.dwExtraInfo, pt_xy=xy)
                elif msg in (WM_LBUTTONDOWN, WM_LBUTTONUP):
                    self._classify_and_record(
                        kind="mouse", category="button_left", injected=injected, extra_info=info.dwExtraInfo,
                        pt_xy=xy, is_down=(msg == WM_LBUTTONDOWN),
                    )
                elif msg in (WM_RBUTTONDOWN, WM_RBUTTONUP):
                    self._classify_and_record(
                        kind="mouse", category="button_right", injected=injected, extra_info=info.dwExtraInfo,
                        pt_xy=xy, is_down=(msg == WM_RBUTTONDOWN),
                    )
                elif msg in (WM_MBUTTONDOWN, WM_MBUTTONUP):
                    self._classify_and_record(
                        kind="mouse", category="button_middle", injected=injected, extra_info=info.dwExtraInfo,
                        pt_xy=xy, is_down=(msg == WM_MBUTTONDOWN),
                    )
                elif msg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                    self._classify_and_record(kind="mouse", category="wheel", injected=injected, extra_info=info.dwExtraInfo, pt_xy=xy)
            return int(_user32.CallNextHookEx(self._mouse_hook, nCode, wParam, lParam))

        def _kbd_cb(nCode: int, wParam: int, lParam: int) -> int:
            if nCode >= 0 and lParam:
                info = ctypes.cast(lParam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                injected = bool(info.flags & LLKHF_INJECTED)
                is_down = int(wParam) in (WM_KEYDOWN, WM_SYSKEYDOWN) and not bool(info.flags & LLKHF_UP)
                is_mod = int(info.vkCode) in _MODIFIER_VKS
                # Privacy invariant: vkCode is ONLY checked for modifier membership and NEVER stored!
                self._classify_and_record(
                    kind="key",
                    category="key_down" if is_down else "key_up",
                    injected=injected,
                    extra_info=info.dwExtraInfo,
                    is_down=is_down,
                    is_modifier=is_mod,
                )
            return int(_user32.CallNextHookEx(self._kbd_hook, nCode, wParam, lParam))

        self._mouse_proc_ref = hook_proc_type(_mouse_cb)
        self._kbd_proc_ref = hook_proc_type(_kbd_cb)
        _user32.SetWindowsHookExW.argtypes = [ctypes.c_int, hook_proc_type, ctypes.wintypes.HINSTANCE, ctypes.wintypes.DWORD]
        _user32.SetWindowsHookExW.restype = ctypes.wintypes.HHOOK
        _user32.CallNextHookEx.argtypes = [ctypes.wintypes.HHOOK, ctypes.c_int, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
        _user32.CallNextHookEx.restype = ctypes.c_ssize_t

        # Ensure thread message queue exists before PostThreadMessageW(WM_QUIT) can be sent
        msg = ctypes.wintypes.MSG()
        _user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        self._mouse_hook = _user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc_ref, None, 0)
        self._kbd_hook = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_proc_ref, None, 0)
        with self._lock:
            if self._mouse_hook and self._kbd_hook:
                self._healthy = True
                self._error = ""
            else:
                self._healthy = False
                self._error = f"hook_install_failed:m={bool(self._mouse_hook)},k={bool(self._kbd_hook)}"
        self._ready_ev.set()

        try:
            while self._running and _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._mouse_hook:
                _user32.UnhookWindowsHookEx(self._mouse_hook)
                self._mouse_hook = None
            if self._kbd_hook:
                _user32.UnhookWindowsHookEx(self._kbd_hook)
                self._kbd_hook = None
            with self._lock:
                self._healthy = False


class SystemCursorVisibilityGuard:
    """
    Guarantees the real OS cursor stays visible by default (`prefer_visible = True`).
    Only hides the cursor when `allow_hide=True` AND `MagInitialize` + restore self-test pass;
    always restores on exit, freeze, focus loss, or unhandled exception.
    """

    def __init__(self, *, allow_hide: bool = False) -> None:
        self.allow_hide = bool(allow_hide)
        self._lock = threading.Lock()
        self._mag: Any = None
        self._initialized = False
        self._hidden = False
        self._verified = False
        atexit.register(self.restore)

    @property
    def is_hidden(self) -> bool:
        with self._lock:
            return self._hidden

    def verify_restore_capable(self) -> bool:
        if not self.allow_hide or os.name != "nt":
            return False
        with self._lock:
            if self._verified:
                return True
            try:
                mag = ctypes.windll.magnification
                if not mag.MagInitialize():
                    return False
                self._mag = mag
                self._initialized = True
                ok_restore = bool(mag.MagShowSystemCursor(True))
                self._verified = ok_restore
                return ok_restore
            except Exception:
                return False

    def hide_temporarily(self) -> bool:
        if not self.verify_restore_capable():
            return False
        with self._lock:
            if self._hidden:
                return True
            if self._mag and self._mag.MagShowSystemCursor(False):
                self._hidden = True
                return True
        return False

    def restore(self) -> None:
        with self._lock:
            if self._mag is not None and self._initialized:
                try:
                    self._mag.MagShowSystemCursor(True)
                except Exception:
                    pass
                self._hidden = False

    def close(self) -> None:
        self.restore()
        with self._lock:
            if self._mag is not None and self._initialized:
                try:
                    self._mag.MagUninitialize()
                except Exception:
                    pass
                self._initialized = False
