"""
Skydive-style visual-first mouse & pointer driver for Live Pilot (Route B).

Architecture mirrors the verified Win32 pattern observed in Skydive:
- Virtual-desktop normalized `SendInput` (`INPUT_MOUSE`, `dwFlags = 0xE001`:
  `MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE`).
- Every injected event is stamped with process-local `PILOT_INPUT_EXTRA_INFO` (`dwExtraInfo`)
  so `PhysicalInputMonitor`'s `WH_MOUSE_LL` hook accurately distinguishes Pilot's own motion
  from the user's physical mouse input.
- Human-priority immediate yield: before every movement waypoint, click, drag step, or wheel
  event, checks cancellation token and physical user input. If the user moves/clicks their real
  mouse, Pilot immediately stops and releases any held button (never fights the user).
- UIPI safety: checks target window integrity level (`is_window_elevated`) and reports clearly
  when Windows blocks injection into an elevated/admin window.
- Never modifies `UnifiedInputSubmitter` (the legacy strict zero-mouse-injection module remains
  intact for isolated background-only tests).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .app_index import is_window_elevated
from .assistant_local import Cancelled, Gate, check
from .input_monitor import PILOT_INPUT_EXTRA_INFO, PhysicalInputMonitor

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None

INPUT_MOUSE = 0
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000
WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT)]


class _MOUSE_INPUT_STRUCT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUT_UNION)]


if _user32 is not None and ctypes.sizeof(ctypes.c_void_p) == 8:
    assert ctypes.sizeof(_MOUSE_INPUT_STRUCT) == 40, (
        f"Win64 INPUT struct must be 40 bytes (0x28), got {ctypes.sizeof(_MOUSE_INPUT_STRUCT)}"
    )


def get_cursor_pos() -> Tuple[int, int]:
    if _user32 is None:
        return (0, 0)
    pt = wt.POINT()
    if _user32.GetCursorPos(ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return (0, 0)


def _normalize_virtual_desktop(x: int, y: int) -> Tuple[int, int]:
    if _user32 is None:
        return (int(x), int(y))
    vx = int(_user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(_user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = max(1, int(_user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)))
    vh = max(1, int(_user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)))
    clamped_x = max(vx, min(vx + vw - 1, int(x)))
    clamped_y = max(vy, min(vy + vh - 1, int(y)))
    nx = max(0, min(65535, int(round((clamped_x - vx) * 65535.0 / max(1, vw - 1)))))
    ny = max(0, min(65535, int(round((clamped_y - vy) * 65535.0 / max(1, vh - 1)))))
    return (nx, ny)


def _make_mouse_input(
    dx: int,
    dy: int,
    flags: int,
    mouse_data: int = 0,
    *,
    extra_info: Optional[int] = None,
) -> _MOUSE_INPUT_STRUCT:
    tag = PILOT_INPUT_EXTRA_INFO if extra_info is None else (int(extra_info) & 0xFFFFFFFF)
    return _MOUSE_INPUT_STRUCT(
        type=INPUT_MOUSE,
        u=_INPUT_UNION(
            mi=_MOUSEINPUT(
                dx=int(dx),
                dy=int(dy),
                mouseData=int(mouse_data) & 0xFFFFFFFF,
                dwFlags=int(flags),
                time=0,
                dwExtraInfo=tag,
            )
        ),
    )


def _target_root_at(x: int, y: int) -> Tuple[int, int]:
    if _user32 is None:
        return (0, 0)
    hit = _user32.WindowFromPoint(wt.POINT(int(x), int(y)))
    if not hit:
        return (0, 0)
    root = int(_user32.GetAncestor(hit, 2) or hit or 0)
    pid = wt.DWORD(0)
    _user32.GetWindowThreadProcessId(wt.HWND(root), ctypes.byref(pid))
    return (root, int(pid.value))


_GW_HWNDNEXT = 2
_GWL_EXSTYLE = -20
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_LAYERED = 0x00080000


def _iter_top_windows_at_z_order(x: int, y: int, start_hwnd: int) -> List[Tuple[int, int]]:
    """Enumerate visible, non-minimized top-level windows beneath `start_hwnd` whose rect contains `(x, y)`."""
    if _user32 is None or not start_hwnd:
        return []
    out: List[Tuple[int, int]] = []
    cur = int(_user32.GetWindow(wt.HWND(int(start_hwnd)), _GW_HWNDNEXT) or 0)
    visited = {int(start_hwnd)}
    steps = 0
    while cur and cur not in visited and steps < 512:
        visited.add(cur)
        steps += 1
        try:
            if _user32.IsWindowVisible(wt.HWND(cur)) and not _user32.IsIconic(wt.HWND(cur)):
                ex = int(_user32.GetWindowLongW(wt.HWND(cur), _GWL_EXSTYLE) or 0)
                click_through = bool((ex & _WS_EX_LAYERED) and (ex & _WS_EX_TRANSPARENT))
                if not click_through:
                    rc = wt.RECT()
                    if _user32.GetWindowRect(wt.HWND(cur), ctypes.byref(rc)):
                        if rc.left <= x < rc.right and rc.top <= y < rc.bottom:
                            pid = wt.DWORD(0)
                            _user32.GetWindowThreadProcessId(wt.HWND(cur), ctypes.byref(pid))
                            if int(pid.value) > 0:
                                out.append((int(cur), int(pid.value)))
        except Exception:
            pass
        cur = int(_user32.GetWindow(wt.HWND(cur), _GW_HWNDNEXT) or 0)
    return out


def _resolve_target_root_at(
    x: int,
    y: int,
    *,
    exclude_hwnds: Sequence[int] = (),
    self_pid: int = 0,
    expected_hwnd: int = 0,
    expected_pid: int = 0,
    top_hit_fn: Optional[Callable[[int, int], Tuple[int, int]]] = None,
    below_windows_fn: Optional[Callable[[int, int, int], List[Tuple[int, int]]]] = None,
) -> Tuple[int, int, str]:
    """Resolve and verify the real target window at `(x, y)` without hitting Pilot's own windows.

    Safety invariants:
    1. NEVER deliver to a window belonging to Pilot (`exclude_hwnds` or `self_pid`).
    2. ONLY step past confirmed Pilot occlusion layers; NEVER skip a third-party window or OS dialog.
    3. Cross-check against decision-frame `expected_hwnd` / `expected_pid` when provided; if a third-party
       window occludes the target, or the target vanished / changed PID, refuse with a clear reason.
    """
    hit_fn = top_hit_fn if top_hit_fn is not None else _target_root_at
    root, pid = hit_fn(int(x), int(y))
    root, pid = int(root or 0), int(pid or 0)
    if not root or not pid:
        return (0, 0, "target_unavailable")

    excl_set = {int(h) for h in (exclude_hwnds or ()) if int(h or 0) > 0}
    exp_h = int(expected_hwnd or 0)
    exp_p = int(expected_pid or 0)
    own_pid = int(self_pid or 0)

    def _is_pilot_self(h: int, p: int) -> bool:
        return (h in excl_set) or (own_pid > 0 and p == own_pid)

    if not _is_pilot_self(root, pid):
        # Top window is a real external window: NEVER skip past it!
        if exp_h > 0 and root != exp_h:
            return (root, pid, "occluded_by_other_window")
        if exp_p > 0 and pid != exp_p:
            return (root, pid, "target_pid_mismatch")
        return (root, pid, "")

    # Top window belongs to Pilot itself (e.g., floating bar excluded from screenshot capture).
    # Walk Z-order strictly beneath Pilot layers and stop at the VERY FIRST non-Pilot visible window!
    enum_fn = below_windows_fn if below_windows_fn is not None else _iter_top_windows_at_z_order
    candidates = enum_fn(int(x), int(y), root)
    first_non_pilot: Optional[Tuple[int, int]] = None
    for ch, cp in candidates:
        ch, cp = int(ch or 0), int(cp or 0)
        if not ch or not cp:
            continue
        if _is_pilot_self(ch, cp):
            continue
        first_non_pilot = (ch, cp)
        break

    if first_non_pilot is None:
        return (0, 0, "self_occluded_no_target")

    under_root, under_pid = first_non_pilot
    # Cross-confirm against the decision-frame bound target whenever available!
    if exp_h > 0 and under_root != exp_h:
        return (under_root, under_pid, "occluded_by_other_window")
    if exp_p > 0 and under_pid != exp_p:
        return (under_root, under_pid, "target_pid_mismatch")
    return (under_root, under_pid, "")


@dataclass
class VisualMouseResult:
    ok: bool
    status: str  # "clicked" | "moved" | "dragged" | "scrolled" | "yielded" | "elevated_blocked" | "send_failed"
    xy: Tuple[int, int]
    target_hwnd: int = 0
    target_pid: int = 0
    yielded: bool = False
    restored: bool = False
    partial: bool = False
    error: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


class SkydiveVisualMouseDriver:
    """Thread-safe OpenAI-Skydive-aligned universal mouse & pointer driver.

    - Visually glides the white triangle overlay pointer (`on_point`) along a smooth ease-out curve.
    - Executes real Win32 `SendInput` (`INPUT_MOUSE`, `0xE001` virtual-desktop absolute + split-stage
      hover/press/release timing) stamped with a per-action random `dwExtraInfo` tag so UWP/WinUI
      (`CoreWindow` / Windows Settings), Start Menu, Taskbar, Chromium, Electron, and Win32 all respond
      universally without app-specific workarounds.
    - Paired with `PhysicalInputMonitor`'s `WH_MOUSE_LL` / `WH_KEYBOARD_LL` hooks for millisecond
      human-priority yield & automatic held-button release on takeover or emergency stop.
    - Enforces cross-window target binding and physically dodges Pilot's own floating bar before
      dispatching `SendInput`.
    """

    independent = False

    def __init__(
        self,
        *,
        gate: Optional[Gate] = None,
        input_monitor: Optional[PhysicalInputMonitor] = None,
        on_point: Optional[Callable[..., None]] = None,
        idle_wait_s: float = 0.75,
        restore_anchor: bool = True,
        event_logger: Optional[Any] = None,
        get_exclude_hwnds: Optional[Callable[[], Sequence[int]]] = None,
        get_expected_target: Optional[Callable[[], Tuple[int, int]]] = None,
        on_self_occlusion: Optional[Callable[[Tuple[int, int]], None]] = None,
        exclude_self_pid: Optional[bool] = None,
        below_windows_fn: Optional[Callable[[int, int, int], List[Tuple[int, int]]]] = None,
        hover_settle_s: float = 0.018,
        press_hold_s: float = 0.024,
        restore_delay_s: float = 0.028,
    ) -> None:
        self.gate = gate
        self.input_monitor = input_monitor
        self.on_point = on_point
        self.idle_wait_s = float(idle_wait_s)
        self.restore_anchor = bool(restore_anchor)
        self.event_logger = event_logger
        self.get_exclude_hwnds = get_exclude_hwnds
        self.get_expected_target = get_expected_target
        self.on_self_occlusion = on_self_occlusion
        self.exclude_self_pid = (get_exclude_hwnds is not None) if exclude_self_pid is None else bool(exclude_self_pid)
        self._below_windows_fn = below_windows_fn
        self.hover_settle_s = max(0.0, float(hover_settle_s))
        self.press_hold_s = max(0.0, float(press_hold_s))
        self.restore_delay_s = max(0.0, float(restore_delay_s))
        self._lock = threading.Lock()
        self._last_overlay_xy: Optional[Tuple[int, int]] = None
        self._held_buttons: set[str] = set()
        self.action_log: List[Dict[str, Any]] = []

    def _mint_tag(self) -> int:
        mon = self.input_monitor
        fn = getattr(mon, "mint_pilot_tag", None) if mon is not None else None
        if callable(fn):
            try:
                return int(fn(kind="action"))
            except Exception:
                pass
        return PILOT_INPUT_EXTRA_INFO

    def release_held(self) -> bool:
        """Immediately release any mouse button currently held by Pilot (emergency stop / yield cleanup)."""
        with self._lock:
            buttons = list(self._held_buttons)
            self._held_buttons.clear()
        if not buttons:
            return True
        tag = self._mint_tag()
        evts: List[_MOUSE_INPUT_STRUCT] = []
        for btn in buttons:
            up_f = MOUSEEVENTF_RIGHTUP if btn == "right" else MOUSEEVENTF_LEFTUP
            evts.append(_make_mouse_input(0, 0, up_f, extra_info=tag))
        try:
            sent, _ = self._send(evts)
            return sent == len(evts)
        except Exception:
            return False

    def probe_loopback(self, *, timeout_s: float = 0.35) -> Dict[str, Any]:
        """Skydive-style 0-pixel SendInput -> WH_MOUSE_LL tag round-trip probe."""
        mon = self.input_monitor
        if mon is None or not getattr(mon, "is_healthy", False):
            return {"receipt_ok": False, "error": "monitor_not_running", "moved_cursor": False}
        tag = mon.mint_pilot_tag(kind="probe", ttl_s=max(5.0, float(timeout_s) + 2.0))
        ev, echoed = mon.register_probe_waiter(tag)
        before_pos = get_cursor_pos()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        nx, ny = _normalize_virtual_desktop(before_pos[0], before_pos[1])
        t0 = time.perf_counter()
        try:
            sent, err = self._send([_make_mouse_input(nx, ny, abs_flags, extra_info=tag)])
            if sent != 1:
                return {"receipt_ok": False, "error": f"sendinput_failed:{err}", "moved_cursor": False}
            got = ev.wait(timeout=max(0.05, float(timeout_s)))
            after_pos = get_cursor_pos()
            return {
                "receipt_ok": bool(got and echoed and echoed[0] == tag),
                "echoed_extra_info": echoed[0] if echoed else 0,
                "expected_extra_info": tag,
                "timed_out": not got,
                "moved_cursor": bool(after_pos != before_pos),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            }
        finally:
            mon.unregister_probe_waiter(tag)

    def _is_pilot_hwnd_pid(self, hwnd: int, pid: int) -> bool:
        h = int(hwnd or 0)
        p = int(pid or 0)
        if self.exclude_self_pid and p > 0 and p == os.getpid():
            return True
        if h > 0 and callable(self.get_exclude_hwnds):
            try:
                excl = {int(x) for x in (self.get_exclude_hwnds() or ()) if int(x or 0) > 0}
                if h in excl:
                    return True
            except Exception:
                pass
        return False

    def _resolve_and_prepare_target(
        self,
        tx: int,
        ty: int,
        *,
        token: Any,
        expected_hwnd: Optional[int] = None,
        expected_pid: Optional[int] = None,
        dodge_self_bar: bool = True,
    ) -> Tuple[int, int, str]:
        """Verify target window identity & ensure Pilot's own floating bar is NOT physically under `(tx, ty)`."""
        root, pid, resolve_err = self._resolve_target_at(
            tx, ty, expected_hwnd=expected_hwnd, expected_pid=expected_pid
        )
        # Allow standalone callers/tests that explicitly have no target binding and mock `_target_root_at -> (0, 0)`.
        standalone_unbound = (
            resolve_err == "target_unavailable"
            and self.get_exclude_hwnds is None
            and self.get_expected_target is None
            and not self.exclude_self_pid
            and expected_hwnd is None
            and expected_pid is None
        )
        if standalone_unbound:
            return (0, 0, "")
        if resolve_err:
            if resolve_err.startswith("self_occluded") and callable(self.on_self_occlusion):
                try:
                    self.on_self_occlusion((tx, ty))
                except Exception:
                    pass
            return (root, pid, resolve_err)

        # For real SendInput, Pilot's own non-click-through bar MUST physically dodge before clicking!
        if dodge_self_bar:
            top_h, top_p = _target_root_at(tx, ty)
            if self._is_pilot_hwnd_pid(top_h, top_p):
                if callable(self.on_self_occlusion):
                    try:
                        self.on_self_occlusion((tx, ty))
                    except Exception:
                        pass
                deadline = time.monotonic() + 0.18
                while time.monotonic() < deadline:
                    check(token)
                    token.wait(0.025)
                    top_h, top_p = _target_root_at(tx, ty)
                    if not self._is_pilot_hwnd_pid(top_h, top_p):
                        break
                if self._is_pilot_hwnd_pid(top_h, top_p):
                    return (root, pid, "self_occluded")
                # Re-verify after bar moved away so a hidden popup isn't clicked by mistake
                root, pid, resolve_err = self._resolve_target_at(
                    tx, ty, expected_hwnd=expected_hwnd, expected_pid=expected_pid
                )
                if resolve_err:
                    return (root, pid, resolve_err)

        if root and is_window_elevated(root, pid):
            return (root, pid, "elevated_blocked")
        return (root, pid, "")

    def _resolve_target_at(
        self,
        x: int,
        y: int,
        *,
        expected_hwnd: Optional[int] = None,
        expected_pid: Optional[int] = None,
    ) -> Tuple[int, int, str]:
        excl: Sequence[int] = ()
        if callable(self.get_exclude_hwnds):
            try:
                excl = tuple(int(h) for h in (self.get_exclude_hwnds() or ()) if int(h or 0) > 0)
            except Exception:
                excl = ()
        exp_h = int(expected_hwnd or 0)
        exp_p = int(expected_pid or 0)
        if exp_h <= 0 and exp_p <= 0 and callable(self.get_expected_target):
            try:
                try:
                    eh, ep = self.get_expected_target(int(x), int(y))
                except TypeError:
                    eh, ep = self.get_expected_target()
                exp_h, exp_p = int(eh or 0), int(ep or 0)
            except Exception:
                exp_h, exp_p = 0, 0
        own_pid = os.getpid() if self.exclude_self_pid else 0
        return _resolve_target_root_at(
            int(x),
            int(y),
            exclude_hwnds=excl,
            self_pid=own_pid,
            expected_hwnd=exp_h,
            expected_pid=exp_p,
            top_hit_fn=_target_root_at,
            below_windows_fn=self._below_windows_fn,
        )

    def _send(self, inputs: List[_MOUSE_INPUT_STRUCT]) -> Tuple[int, int]:
        if _user32 is None or not inputs:
            return (0, len(inputs))
        arr = (_MOUSE_INPUT_STRUCT * len(inputs))(*inputs)
        if _kernel32 is not None:
            _kernel32.SetLastError(0)
        sent = int(_user32.SendInput(len(inputs), arr, ctypes.sizeof(_MOUSE_INPUT_STRUCT)))
        err = int(_kernel32.GetLastError() or 0) if _kernel32 is not None else 0
        return (sent, err)

    def _record(self, op: str, res: VisualMouseResult, flags: int = 0) -> VisualMouseResult:
        tag_hex = hex(PILOT_INPUT_EXTRA_INFO)
        if res.extra and "extra_info" in res.extra:
            tag_hex = str(res.extra["extra_info"])
        entry = {
            "ts_ms": round(time.perf_counter() * 1000.0, 1),
            "op": op,
            "status": res.status,
            "ok": res.ok,
            "xy": list(res.xy),
            "target_hwnd": res.target_hwnd,
            "flags": hex(flags),
            "yielded": res.yielded,
            "restored": res.restored,
            "extra_info": tag_hex,
            "error": res.error[:100],
        }
        if res.extra and "delivery" in res.extra:
            entry.update(res.extra)
        if res.extra and "anchor" in res.extra:
            entry["anchor"] = res.extra["anchor"]
        with self._lock:
            self.action_log.append(entry)
            if len(self.action_log) > 100:
                del self.action_log[:-100]
        if self.event_logger is not None:
            try:
                self.event_logger.log("visual_mouse", entry)
            except Exception:
                pass
        return res

    def _physical_count(self) -> int:
        if self.input_monitor is None:
            return 0
        try:
            snap = self.input_monitor.snapshot()
            return int(getattr(snap, "total_user_events", 0) or 0)
        except Exception:
            return 0

    def _monitor_unhealthy(self) -> bool:
        if self.input_monitor is None:
            return False
        try:
            snap = self.input_monitor.snapshot()
            return not bool(getattr(snap, "healthy", True))
        except Exception:
            return True

    def _wait_initial_idle(self, token: Any) -> bool:
        """Briefly wait out post-Enter debounce when user just submitted a command via bar/mic."""
        if self.input_monitor is None:
            return True
        if self._monitor_unhealthy():
            return False
        deadline = time.monotonic() + self.idle_wait_s
        while time.monotonic() < deadline:
            check(token)
            if self.gate is not None and self.gate.frozen:
                return False
            if self.input_monitor.is_user_idle():
                return True
            token.wait(0.04)
        return self.input_monitor.is_user_idle()

    def _check_yield(self, token: Any, baseline_user_events: int) -> Optional[str]:
        check(token)
        if self.gate is not None and self.gate.frozen:
            return "frozen"
        if self.input_monitor is not None:
            cur = self._physical_count()
            if cur > baseline_user_events:
                return "user_moved_mouse"
        return None

    def _animate_overlay_to(
        self,
        target_x: int,
        target_y: int,
        *,
        token: Any,
        baseline_user_events: int,
        steps: int = 8,
        step_delay_s: float = 0.012,
        label: str = "",
        state: str = "hover",
    ) -> Tuple[bool, str]:
        """Smoothly glide ONLY the overlay AI pointer along a real-time distance-scaled curve."""
        sx, sy = self._last_overlay_xy if self._last_overlay_xy is not None else get_cursor_pos()
        tx, ty = int(target_x), int(target_y)
        dx, dy = tx - sx, ty - sy
        dist = math.hypot(dx, dy)
        if dist < 6.0 or steps <= 1:
            why = self._check_yield(token, baseline_user_events)
            if why:
                return False, why
            self._last_overlay_xy = (tx, ty)
            if self.on_point is not None:
                try:
                    self.on_point(tx, ty, state, label, (tx - 16, ty - 16, tx + 16, ty + 16))
                except Exception:
                    pass
            return True, ""

        # Real-time duration scales gently with distance; overlay motion blends smoothly without double-lag.
        cadence_s = max(0.006, min(0.025, float(step_delay_s)))
        from .pilot_cursor_engine import plan_move_duration_s
        total_dur = plan_move_duration_s(dist)
        t0 = time.monotonic()
        max_iters = max(2, int(math.ceil(total_dur / cadence_s)) + 2)

        for i in range(max_iters + 1):
            why = self._check_yield(token, baseline_user_events)
            if why:
                return False, why
            elapsed = time.monotonic() - t0
            # Advance by real elapsed time (with minimum step progress if clock granularity is coarse)
            u = min(1.0, max(i / max_iters, elapsed / total_dur))
            e = u * u * (3.0 - 2.0 * u)
            at_end = u >= 0.999 or i == max_iters
            cx = tx if at_end else int(round(sx + dx * e))
            cy = ty if at_end else int(round(sy + dy * e))
            self._last_overlay_xy = (cx, cy)
            if self.on_point is not None:
                try:
                    self.on_point(cx, cy, state if at_end else "hover", label, (cx - 16, cy - 16, cx + 16, cy + 16))
                except Exception:
                    pass
            if at_end:
                break
            token.wait(cadence_s)
        return True, ""

    def _smooth_move(
        self,
        target_x: int,
        target_y: int,
        *,
        token: Any,
        baseline_user_events: int,
        steps: int = 8,
        step_delay_s: float = 0.012,
        label: str = "",
        state: str = "hover",
    ) -> Tuple[bool, str]:
        """Move real OS cursor via tagged `SendInput` (used during active drag hold)."""
        sx, sy = get_cursor_pos()
        dist = math.hypot(target_x - sx, target_y - sy)
        eff_steps = 1 if dist < 8 else max(2, min(steps, int(dist // 90) + 2))
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        for i in range(1, eff_steps + 1):
            why = self._check_yield(token, baseline_user_events)
            if why:
                return False, why
            t = i / eff_steps
            e = 1.0 - (1.0 - t) ** 3
            cx = int(round(sx + (target_x - sx) * e))
            cy = int(round(sy + (target_y - sy) * e))
            self._last_overlay_xy = (cx, cy)
            if self.on_point is not None:
                try:
                    self.on_point(cx, cy, state, label, (cx - 18, cy - 18, cx + 18, cy + 18))
                except Exception:
                    pass
            nx, ny = _normalize_virtual_desktop(cx, cy)
            sent, err = self._send([_make_mouse_input(nx, ny, abs_flags)])
            if sent != 1:
                return False, f"sendinput_move_failed:{err}"
            if i < eff_steps:
                token.wait(step_delay_s)
        return True, ""

    def move_abs(self, x: int, y: int, *, token: Any, label: str = "") -> VisualMouseResult:
        """Move ONLY the overlay AI pointer so the user's white system cursor stays untouched."""
        check(token)
        if not self._wait_initial_idle(token):
            return self._record("move", VisualMouseResult(False, "yielded", (x, y), yielded=True, error="用户正在操作鼠标或键盘，已让位"))
        base = self._physical_count()
        ok, why = self._animate_overlay_to(int(x), int(y), token=token, baseline_user_events=base, label=label, state="hover")
        if not ok:
            return self._record("move", VisualMouseResult(False, "yielded", (x, y), yielded=("user" in why), error=why))
        root, pid = _target_root_at(x, y)
        return self._record("move", VisualMouseResult(True, "moved", (int(x), int(y)), target_hwnd=root, target_pid=pid), 0)

    def click_at(
        self,
        x: int,
        y: int,
        *,
        button: str = "left",
        double: bool = False,
        token: Any,
        label: str = "",
        restore_cursor: Optional[bool] = None,
        expected_hwnd: Optional[int] = None,
        expected_pid: Optional[int] = None,
    ) -> VisualMouseResult:
        check(token)
        tx, ty = int(x), int(y)
        root, pid, prep_err = self._resolve_and_prepare_target(
            tx, ty, token=token, expected_hwnd=expected_hwnd, expected_pid=expected_pid
        )
        if prep_err:
            err_msg = (
                "目标窗口以管理员权限运行，Windows UIPI 拦截了输入"
                if prep_err == "elevated_blocked"
                else prep_err
            )
            return self._record(
                "click",
                VisualMouseResult(
                    False, prep_err, (tx, ty), target_hwnd=root, target_pid=pid,
                    error=err_msg,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        if self._monitor_unhealthy():
            return self._record(
                "click",
                VisualMouseResult(
                    False, "input_monitor_unhealthy", (tx, ty), target_hwnd=root, target_pid=pid,
                    error="低级输入钩子未就绪，已拒绝注入系统鼠标",
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        if not self._wait_initial_idle(token):
            return self._record(
                "click",
                VisualMouseResult(
                    False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid,
                    yielded=True, error="用户正在操作鼠标或键盘，已让位",
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )

        base = self._physical_count()
        t_anim0 = time.perf_counter()
        # Step 1: Glide ONLY the white Pilot overlay pointer to target (user OS cursor stays untouched!)
        ok_m, why_m = self._animate_overlay_to(tx, ty, token=token, baseline_user_events=base, label=label, state="click")
        anim_ms = round((time.perf_counter() - t_anim0) * 1000.0, 1)
        if not ok_m:
            return self._record(
                "click",
                VisualMouseResult(
                    False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid,
                    yielded=("user" in why_m or why_m == "frozen"), error=why_m,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False, "anim_ms": anim_ms},
                ),
            )

        # Re-verify target identity and physical user takeover right before injecting SendInput!
        why_pre = self._check_yield(token, base)
        if why_pre:
            return self._record(
                "click",
                VisualMouseResult(
                    False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid,
                    yielded=True, error=why_pre,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False, "anim_ms": anim_ms},
                ),
            )
        if root or pid or expected_hwnd or expected_pid or self.get_exclude_hwnds is not None:
            re_root, re_pid, re_err = self._resolve_and_prepare_target(
                tx, ty,
                token=token,
                expected_hwnd=root or expected_hwnd,
                expected_pid=pid or expected_pid,
                dodge_self_bar=True,
            )
            if re_err or (root and re_root != root):
                st_err = re_err or "target_changed"
                return self._record(
                    "click",
                    VisualMouseResult(
                        False, st_err, (tx, ty), target_hwnd=re_root, target_pid=re_pid,
                        error=st_err,
                        extra={"delivery": "visual_sendinput", "system_mouse_injected": False, "anim_ms": anim_ms},
                    ),
                )

        # Step 2: Skydive-aligned split-stage SendInput with fresh per-action random dwExtraInfo tag!
        # Splitting MOVE -> brief hover settle -> DOWN -> brief press dwell -> UP -> brief commit settle -> anchor restore
        # ensures UWP/WinUI CoreWindow (Windows Settings), Chromium, Electron, and DirectX NEVER drop 0ms clicks.
        anchor = get_cursor_pos()
        tag = self._mint_tag()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        nx, ny = _normalize_virtual_desktop(tx, ty)
        ax, ay = _normalize_virtual_desktop(anchor[0], anchor[1])
        btn_key = "right" if button == "right" else "left"
        down_f, up_f = (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP) if btn_key == "right" else (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        want_restore = self.restore_anchor if restore_cursor is None else bool(restore_cursor)

        t_send0 = time.perf_counter()
        sent_total = 0
        restored = False
        held = False
        yielded = False

        def _extra(sent_n: int, *, partial: bool = False) -> Dict[str, Any]:
            return {
                "delivery": "visual_sendinput",
                "system_mouse_injected": sent_n > 0,
                "extra_info": hex(tag),
                "button": btn_key,
                "double": double,
                "sent": sent_n,
                "anchor": list(anchor),
                "partial": partial,
                "anim_ms": anim_ms,
                "send_ms": round((time.perf_counter() - t_send0) * 1000.0, 1),
            }

        try:
            # 2a. Move physical cursor to exact target & allow hover/WM_POINTERENTER to settle
            s_mv, err_mv = self._send([_make_mouse_input(nx, ny, abs_flags, extra_info=tag)])
            sent_total += s_mv
            if s_mv != 1:
                return self._record(
                    "click",
                    VisualMouseResult(False, "send_failed", (tx, ty), target_hwnd=root, target_pid=pid, error=f"sendinput_move_failed:{err_mv}", extra=_extra(sent_total)),
                    abs_flags,
                )
            if self.hover_settle_s > 0:
                token.wait(self.hover_settle_s)
            why_mv = self._check_yield(token, base)
            if why_mv:
                yielded = True
                return self._record(
                    "click",
                    VisualMouseResult(False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid, yielded=True, error=why_mv, extra=_extra(sent_total)),
                    abs_flags,
                )

            # 2b. Click 1 (and optional Click 2 for double-click) with guaranteed UP release in finally
            clicks = 2 if double else 1
            for c_idx in range(clicks):
                if c_idx > 0:
                    token.wait(0.045)
                    why_c2 = self._check_yield(token, base)
                    if why_c2:
                        yielded = True
                        return self._record(
                            "double_click",
                            VisualMouseResult(False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid, yielded=True, partial=True, error=why_c2, extra=_extra(sent_total, partial=True)),
                            down_f | up_f,
                        )
                s_dn, err_dn = self._send([_make_mouse_input(0, 0, down_f, extra_info=tag)])
                sent_total += s_dn
                if s_dn != 1:
                    return self._record(
                        "double_click" if double else f"{btn_key}_click",
                        VisualMouseResult(False, "send_failed", (tx, ty), target_hwnd=root, target_pid=pid, partial=(c_idx > 0), error=f"sendinput_click_failed:{err_dn}", extra=_extra(sent_total, partial=(c_idx > 0))),
                        down_f,
                    )
                held = True
                with self._lock:
                    self._held_buttons.add(btn_key)
                if self.press_hold_s > 0:
                    token.wait(self.press_hold_s)
                s_up, err_up = self._send([_make_mouse_input(0, 0, up_f, extra_info=tag)])
                sent_total += s_up
                held = False
                with self._lock:
                    self._held_buttons.discard(btn_key)
                if s_up != 1:
                    return self._record(
                        "double_click" if double else f"{btn_key}_click",
                        VisualMouseResult(False, "send_failed", (tx, ty), target_hwnd=root, target_pid=pid, partial=True, error=f"sendinput_up_failed:{err_up}", extra=_extra(sent_total, partial=True)),
                        up_f,
                    )

            # 2c. Optional anchor restore AFTER target UI thread finishes handling UP (never fight user if yielded!)
            if want_restore:
                if self.restore_delay_s > 0:
                    token.wait(self.restore_delay_s)
                if self._check_yield(token, base) is None:
                    s_rs, _ = self._send([_make_mouse_input(ax, ay, abs_flags, extra_info=tag)])
                    sent_total += s_rs
                    restored = (s_rs == 1)

            return self._record(
                "double_click" if double else f"{btn_key}_click",
                VisualMouseResult(
                    True, "clicked", (tx, ty), target_hwnd=root, target_pid=pid,
                    restored=restored, extra=_extra(sent_total),
                ),
                down_f | up_f,
            )
        finally:
            if held:
                with self._lock:
                    self._held_buttons.discard(btn_key)
                try:
                    self._send([_make_mouse_input(0, 0, up_f, extra_info=tag)])
                except Exception:
                    pass

    def drag(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        *,
        token: Any,
        steps: int = 12,
        expected_hwnd: Optional[int] = None,
        expected_pid: Optional[int] = None,
    ) -> VisualMouseResult:
        check(token)
        sx0, sy0, sx1, sy1 = int(x0), int(y0), int(x1), int(y1)
        root, pid, prep_err = self._resolve_and_prepare_target(
            sx0, sy0, token=token, expected_hwnd=expected_hwnd, expected_pid=expected_pid
        )
        if prep_err:
            err_msg = (
                "目标窗口以管理员权限运行，Windows UIPI 拦截了拖拽"
                if prep_err == "elevated_blocked"
                else prep_err
            )
            return self._record(
                "drag",
                VisualMouseResult(
                    False, prep_err, (sx1, sy1), target_hwnd=root, target_pid=pid,
                    error=err_msg,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        if self._monitor_unhealthy():
            return self._record(
                "drag",
                VisualMouseResult(
                    False, "input_monitor_unhealthy", (sx0, sy0), target_hwnd=root, target_pid=pid,
                    error="低级输入钩子未就绪，已拒绝注入拖拽",
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        if not self._wait_initial_idle(token):
            return self._record(
                "drag",
                VisualMouseResult(
                    False, "yielded", (sx0, sy0), target_hwnd=root, target_pid=pid,
                    yielded=True, error="用户正在操作，已让位",
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )

        base = self._physical_count()
        ok_a, why_a = self._animate_overlay_to(sx0, sy0, token=token, baseline_user_events=base, label="拖拽", state="click")
        if not ok_a:
            return self._record(
                "drag",
                VisualMouseResult(
                    False, "yielded", (sx0, sy0), target_hwnd=root, target_pid=pid,
                    yielded=True, error=why_a,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        if root or pid or expected_hwnd or expected_pid or self.get_exclude_hwnds is not None:
            re_root, re_pid, re_err = self._resolve_and_prepare_target(
                sx0, sy0,
                token=token,
                expected_hwnd=root or expected_hwnd,
                expected_pid=pid or expected_pid,
                dodge_self_bar=True,
            )
            if re_err or (root and re_root != root):
                st_err = re_err or "target_changed"
                return self._record(
                    "drag",
                    VisualMouseResult(
                        False, st_err, (sx0, sy0), target_hwnd=re_root, target_pid=re_pid,
                        error=st_err,
                        extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                    ),
                )

        anchor = get_cursor_pos()
        tag = self._mint_tag()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        nx0, ny0 = _normalize_virtual_desktop(sx0, sy0)
        ax, ay = _normalize_virtual_desktop(anchor[0], anchor[1])
        held = False
        yielded = False
        try:
            s_mv0, err_mv0 = self._send([_make_mouse_input(nx0, ny0, abs_flags, extra_info=tag)])
            if s_mv0 != 1:
                return self._record("drag", VisualMouseResult(False, "send_failed", (sx0, sy0), error=f"drag_move0_failed:{err_mv0}", extra={"delivery": "visual_sendinput", "extra_info": hex(tag)}), abs_flags)
            if self.hover_settle_s > 0:
                token.wait(self.hover_settle_s)
            why0 = self._check_yield(token, base)
            if why0:
                yielded = True
                return self._record("drag", VisualMouseResult(False, "yielded", (sx0, sy0), yielded=True, error=why0, extra={"delivery": "visual_sendinput", "extra_info": hex(tag)}), abs_flags)
            s_d, err_d = self._send([_make_mouse_input(0, 0, MOUSEEVENTF_LEFTDOWN, extra_info=tag)])
            if s_d != 1:
                return self._record("drag", VisualMouseResult(False, "send_failed", (sx0, sy0), error=f"drag_down_failed:{err_d}", extra={"delivery": "visual_sendinput", "extra_info": hex(tag)}), MOUSEEVENTF_LEFTDOWN)
            held = True
            with self._lock:
                self._held_buttons.add("left")
            n = max(4, min(30, int(steps)))
            for i in range(1, n + 1):
                why = self._check_yield(token, base)
                if why:
                    yielded = True
                    return self._record(
                        "drag",
                        VisualMouseResult(False, "yielded", (sx0, sy0), target_hwnd=root, target_pid=pid, yielded=True, partial=True, error=why, extra={"delivery": "visual_sendinput", "extra_info": hex(tag), "partial": True}),
                        MOUSEEVENTF_LEFTDOWN,
                    )
                t = i / n
                cx = int(round(sx0 + (sx1 - sx0) * t))
                cy = int(round(sy0 + (sy1 - sy0) * t))
                self._last_overlay_xy = (cx, cy)
                if self.on_point is not None:
                    try:
                        self.on_point(cx, cy, "click", "拖拽", (cx - 16, cy - 16, cx + 16, cy + 16))
                    except Exception:
                        pass
                nx, ny = _normalize_virtual_desktop(cx, cy)
                self._send([_make_mouse_input(nx, ny, abs_flags, extra_info=tag)])
                token.wait(0.015)
            return self._record(
                "drag",
                VisualMouseResult(
                    True, "dragged", (sx1, sy1), target_hwnd=root, target_pid=pid,
                    restored=self.restore_anchor,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": True, "extra_info": hex(tag), "anchor": list(anchor)},
                ),
                abs_flags | MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_LEFTUP,
            )
        finally:
            if held:
                with self._lock:
                    self._held_buttons.discard("left")
                try:
                    self._send([_make_mouse_input(0, 0, MOUSEEVENTF_LEFTUP, extra_info=tag)])
                    if self.restore_anchor and not yielded:
                        if self.restore_delay_s > 0 and not token.is_set():
                            token.wait(self.restore_delay_s)
                        if not token.is_set() and self._check_yield(token, base) is None:
                            self._send([_make_mouse_input(ax, ay, abs_flags, extra_info=tag)])
                except Exception:
                    pass

    def scroll_at(
        self,
        x: int,
        y: int,
        *,
        direction: str = "down",
        notches: int = 4,
        token: Any,
        expected_hwnd: Optional[int] = None,
        expected_pid: Optional[int] = None,
    ) -> VisualMouseResult:
        check(token)
        tx, ty = int(x), int(y)
        root, pid, prep_err = self._resolve_and_prepare_target(
            tx, ty, token=token, expected_hwnd=expected_hwnd, expected_pid=expected_pid
        )
        if prep_err:
            err_msg = (
                "目标窗口以管理员权限运行，Windows UIPI 拦截了滚动"
                if prep_err == "elevated_blocked"
                else prep_err
            )
            return self._record(
                "scroll",
                VisualMouseResult(
                    False, prep_err, (tx, ty), target_hwnd=root, target_pid=pid,
                    error=err_msg,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        if self._monitor_unhealthy():
            return self._record(
                "scroll",
                VisualMouseResult(
                    False, "input_monitor_unhealthy", (tx, ty), target_hwnd=root, target_pid=pid,
                    error="低级输入钩子未就绪，已拒绝注入滚动",
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        if not self._wait_initial_idle(token):
            return self._record(
                "scroll",
                VisualMouseResult(
                    False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid,
                    yielded=True, error="用户正在操作，已让位",
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        base = self._physical_count()
        ok_m, why_m = self._animate_overlay_to(tx, ty, token=token, baseline_user_events=base, label="", state="hover")
        if not ok_m:
            return self._record(
                "scroll",
                VisualMouseResult(
                    False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid,
                    yielded=("user" in why_m or why_m == "frozen"), error=why_m,
                    extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                ),
            )
        why_pre = self._check_yield(token, base)
        if why_pre:
            return self._record(
                "scroll",
                VisualMouseResult(False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid, yielded=True, error=why_pre, extra={"delivery": "visual_sendinput", "system_mouse_injected": False}),
            )
        if root or pid or expected_hwnd or expected_pid or self.get_exclude_hwnds is not None:
            re_root, re_pid, re_err = self._resolve_and_prepare_target(
                tx, ty,
                token=token,
                expected_hwnd=root or expected_hwnd,
                expected_pid=pid or expected_pid,
                dodge_self_bar=True,
            )
            if re_err or (root and re_root != root):
                st_err = re_err or "target_changed"
                return self._record(
                    "scroll",
                    VisualMouseResult(
                        False, st_err, (tx, ty), target_hwnd=re_root, target_pid=re_pid,
                        error=st_err,
                        extra={"delivery": "visual_sendinput", "system_mouse_injected": False},
                    ),
                )

        anchor = get_cursor_pos()
        tag = self._mint_tag()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        nx, ny = _normalize_virtual_desktop(tx, ty)
        ax, ay = _normalize_virtual_desktop(anchor[0], anchor[1])
        delta = (WHEEL_DELTA * max(1, min(15, int(notches)))) * (1 if direction == "up" else -1)

        s_mv, err_mv = self._send([_make_mouse_input(nx, ny, abs_flags, extra_info=tag)])
        if s_mv != 1:
            return self._record("scroll", VisualMouseResult(False, "send_failed", (tx, ty), error=f"wheel_move_failed:{err_mv}", extra={"delivery": "visual_sendinput", "extra_info": hex(tag)}), abs_flags)
        if self.hover_settle_s > 0:
            token.wait(min(0.015, self.hover_settle_s))
        why_w = self._check_yield(token, base)
        if why_w:
            return self._record("scroll", VisualMouseResult(False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid, yielded=True, error=why_w, extra={"delivery": "visual_sendinput", "extra_info": hex(tag)}), MOUSEEVENTF_WHEEL)

        s_wh, err_wh = self._send([_make_mouse_input(0, 0, MOUSEEVENTF_WHEEL, mouse_data=delta, extra_info=tag)])
        if s_wh != 1:
            return self._record("scroll", VisualMouseResult(False, "send_failed", (tx, ty), error=f"wheel_failed:{err_wh}", extra={"delivery": "visual_sendinput", "extra_info": hex(tag)}), MOUSEEVENTF_WHEEL)

        restored = False
        if self.restore_anchor:
            if self.restore_delay_s > 0:
                token.wait(min(0.020, self.restore_delay_s))
            if self._check_yield(token, base) is None:
                s_rs, _ = self._send([_make_mouse_input(ax, ay, abs_flags, extra_info=tag)])
                restored = (s_rs == 1)

        return self._record(
            "scroll",
            VisualMouseResult(
                True, "scrolled", (tx, ty), target_hwnd=root, target_pid=pid,
                restored=restored,
                extra={
                    "delivery": "visual_sendinput",
                    "system_mouse_injected": True,
                    "extra_info": hex(tag),
                    "direction": direction,
                    "notches": notches,
                    "anchor": list(anchor),
                },
            ),
            MOUSEEVENTF_WHEEL,
        )


def extract_ocr_elements_with_xy(
    ocr_result: Dict[str, Any],
    origin_x: int = 0,
    origin_y: int = 0,
    limit: int = 42,
    frame_width: int = 0,
    frame_height: int = 0,
) -> List[Dict[str, Any]]:
    """Extract readable text labels with real desktop `[x, y]` centers for visual-first clicking.

    Supports both WinRT OCR word rects (`{"x", "y", "w", "h"}`) and `[x0, y0, x1, y1]` bboxes,
    automatically scaling back to desktop pixels if the OCR image dimensions differ from `frame_width`/`frame_height`.
    """
    ow = int(ocr_result.get("width") or 0)
    oh = int(ocr_result.get("height") or 0)
    sx = (float(frame_width) / ow) if (frame_width > 0 and ow > 0 and abs(frame_width - ow) > 1) else 1.0
    sy = (float(frame_height) / oh) if (frame_height > 0 and oh > 0 and abs(frame_height - oh) > 1) else 1.0
    items: List[Dict[str, Any]] = []
    for ln in (ocr_result.get("lines") or []):
        txt = str(ln.get("text") or "").strip()
        if not txt:
            continue
        bbox = ln.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            x0, y0, x1, y1 = [float(v) for v in bbox]
        else:
            words = ln.get("words") or []
            if not words:
                continue
            xs0, ys0, xs1, ys1 = [], [], [], []
            for w in words:
                if not isinstance(w, dict):
                    continue
                wb = w.get("bbox")
                if isinstance(wb, (list, tuple)) and len(wb) == 4:
                    xs0.append(float(wb[0])); ys0.append(float(wb[1])); xs1.append(float(wb[2])); ys1.append(float(wb[3]))
                elif all(k in w for k in ("x", "y", "w", "h")):
                    wx, wy, ww, wh = float(w["x"]), float(w["y"]), float(w["w"]), float(w["h"])
                    xs0.append(wx); ys0.append(wy); xs1.append(wx + ww); ys1.append(wy + wh)
            if not xs0:
                continue
            x0, y0, x1, y1 = min(xs0), min(ys0), max(xs1), max(ys1)
        bx0 = int(origin_x) + int(round(x0 * sx))
        by0 = int(origin_y) + int(round(y0 * sy))
        bx1 = int(origin_x) + int(round(x1 * sx))
        by1 = int(origin_y) + int(round(y1 * sy))
        cx = (bx0 + bx1) // 2
        cy = (by0 + by1) // 2
        items.append({"text": txt[:48], "xy": [cx, cy], "bbox": [bx0, by0, bx1, by1]})
    # Sort top-to-bottom, left-to-right so top chrome / address bars / buttons come FIRST!
    items.sort(key=lambda it: (it["xy"][1] // 24, it["xy"][0]))
    return items[:limit]


class IndependentVisualMouseDriver(SkydiveVisualMouseDriver):
    """Full-screen Pilot. Reuse the overlay animation, never borrow the OS cursor."""
    independent = True

    def __init__(self, *, direct_driver=None, **kwargs):
        super().__init__(**kwargs)
        from .independent_input import DirectWindowMessageDriver
        self.direct = direct_driver or DirectWindowMessageDriver()
        self._held_drag: Optional[Tuple[int, Tuple[int, int]]] = None

    def release_held(self) -> bool:
        with self._lock:
            held = self._held_drag
            self._held_drag = None
        if held is None:
            return True
        child, pos = held
        try:
            return bool(self.direct.release_held_mouse(child, pos))
        except Exception:
            return False

    def _physical_count(self) -> int:
        fn = getattr(self.input_monitor, "independent_pointer_activity", None)
        return fn()[0] if callable(fn) else super()._physical_count()

    def _wait_initial_idle(self, token: Any) -> bool:
        fn = getattr(self.input_monitor, "independent_pointer_activity", None)
        if not callable(fn):
            return super()._wait_initial_idle(token)
        deadline = time.monotonic() + self.idle_wait_s
        while fn()[1]:
            check(token)
            if self.gate is not None and self.gate.frozen:
                return False
            if time.monotonic() >= deadline:
                return False
            token.wait(0.04)
        return True

    def _check_yield(self, token, baseline_user_events):
        reason = super()._check_yield(token, baseline_user_events)
        fn = getattr(self.input_monitor, "independent_pointer_activity", None)
        if not reason and callable(fn) and fn()[1]:
            return "user_active"
        return reason

    def _send(self, *args, **kwargs):
        raise RuntimeError("System mouse injection disabled")

    def _dispatch(
        self,
        op,
        x,
        y,
        token,
        *,
        button="left",
        double=False,
        label="",
        delta=0,
        end=None,
        steps=12,
        expected_hwnd: Optional[int] = None,
        expected_pid: Optional[int] = None,
    ):
        check(token)
        xy = (int(x), int(y))
        root, pid, resolve_err = self._resolve_target_at(
            *xy, expected_hwnd=expected_hwnd, expected_pid=expected_pid
        )

        def result(ok, reason, yielded=False, partial=False, extra_meta=None):
            extra = {
                "delivery": "post_message",
                "partial": bool(partial),
                "system_mouse_injected": False,
            }
            if extra_meta:
                extra.update(extra_meta)
            return self._record(op, VisualMouseResult(
                ok, "posted_unverified" if ok else reason, end or xy,
                target_hwnd=root, target_pid=pid, yielded=yielded,
                partial=bool(partial),
                error="" if ok else reason,
                extra=extra,
            ))

        if resolve_err:
            if resolve_err.startswith("self_occluded") and callable(self.on_self_occlusion):
                try:
                    self.on_self_occlusion(xy)
                except Exception:
                    pass
            return result(False, resolve_err)
        if not root or not pid:
            return result(False, "target_unavailable")
        if is_window_elevated(root, pid):
            return result(False, "elevated_blocked")
        target = self.direct.resolve_child_target(root, pid, xy)
        if not target.ok:
            return result(False, target.reason)
        if not self._wait_initial_idle(token):
            return result(False, "yielded", True)
        base = self._physical_count()
        t_anim0 = time.perf_counter()
        ok, why = self._animate_overlay_to(*xy, token=token, baseline_user_events=base,
                                           label=label, state="hover" if delta else "click")
        anim_ms = round((time.perf_counter() - t_anim0) * 1000.0, 1)
        if not ok:
            return result(False, why, True, extra_meta={"anim_ms": anim_ms})

        def guard():
            reason = self._check_yield(token, base)
            if reason:
                return False, reason
            cur_root, cur_pid, cur_err = self._resolve_target_at(
                *xy, expected_hwnd=root, expected_pid=pid
            )
            if cur_err or (cur_root, cur_pid) != (root, pid) or self.direct.resolve_child_target(root, pid, xy) != target:
                return False, cur_err or "target_changed"
            return True, ""

        ready, reason = guard()
        if not ready:
            return result(
                False,
                reason,
                yielded=reason in ("user_active", "yielded", "frozen", "cancelled"),
                extra_meta={"anim_ms": anim_ms},
            )
        if end is not None:
            from .independent_input import (
                _post_message, _makelparam, _screen_to_client, WM_LBUTTONDOWN, WM_MOUSEMOVE, MK_LBUTTON,
            )
            end_root, end_pid, end_err = self._resolve_target_at(*end, expected_hwnd=root, expected_pid=pid)
            if end_err or (end_root, end_pid) != (root, pid):
                return result(False, "cross_window_drag_unsupported", extra_meta={"anim_ms": anim_ms})
            t_post0 = time.perf_counter()
            child, pos = target.child_hwnd, target.local_xy
            if not _post_message(child, WM_LBUTTONDOWN, MK_LBUTTON, _makelparam(*pos))[0]:
                return result(False, "drag_down_failed", extra_meta={"anim_ms": anim_ms})
            with self._lock:
                self._held_drag = (child, pos)
            reason = ""
            try:
                n = max(2, min(60, int(steps)))
                for i in range(1, n + 1):
                    token.wait(0.012)
                    reason = self._check_yield(token, base)
                    if reason:
                        break
                    pt = tuple(round(a + (b - a) * i / n) for a, b in zip(xy, end))
                    nxt = _screen_to_client(child, *pt)
                    pt_root, pt_pid, pt_err = self._resolve_target_at(*pt, expected_hwnd=root, expected_pid=pid)
                    if not nxt or pt_err or (pt_root, pt_pid) != (root, pid):
                        reason = pt_err or "target_changed"
                        break
                    if not _post_message(child, WM_MOUSEMOVE, MK_LBUTTON, _makelparam(*nxt))[0]:
                        reason = "drag_move_failed"
                        break
                    pos = nxt
                    with self._lock:
                        self._held_drag = (child, pos)
                        self._last_overlay_xy = pt
                    if self.on_point:
                        self.on_point(*pt, "hover", label, None)
            finally:
                with self._lock:
                    self._held_drag = None
                released = self.direct.release_held_mouse(child, pos)
            post_ms = round((time.perf_counter() - t_post0) * 1000.0, 1)
            did_yield = reason in ("user_active", "yielded", "frozen", "cancelled")
            return result(
                not reason and released,
                reason or "drag_release_failed",
                yielded=did_yield,
                partial=bool(reason or not released),
                extra_meta={
                    "child_hwnd": int(child or 0),
                    "child_class": str(getattr(target, "child_class", "") or ""),
                    "local_xy": list(pos),
                    "posted": True,
                    "verified": False,
                    "anim_ms": anim_ms,
                    "post_ms": post_ms,
                },
            )
        t_post0 = time.perf_counter()
        if delta:
            receipt = self.direct.post_wheel(target, delta, pre_check=guard)
        else:
            receipt = self.direct.post_click_sequence(target, button=button, clicks=2 if double else 1, pre_check=guard)
        post_ms = round((time.perf_counter() - t_post0) * 1000.0, 1)
        def _safe_int(val: Any) -> int:
            return int(val) if isinstance(val, int) and not isinstance(val, bool) else 0

        def _safe_str(val: Any) -> str:
            return val if isinstance(val, str) else ""

        def _safe_xy(val: Any) -> List[int]:
            if isinstance(val, (tuple, list)) and len(val) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in val):
                return [int(val[0]), int(val[1])]
            return [0, 0]

        return result(
            receipt.ok,
            receipt.reason,
            yielded=_safe_str(getattr(receipt, "reason", "")) in ("user_active", "yielded", "frozen", "cancelled"),
            partial=bool(getattr(receipt, "partial", False) is True),
            extra_meta={
                "child_hwnd": _safe_int(getattr(receipt, "child_hwnd", 0)) or _safe_int(getattr(target, "child_hwnd", 0)),
                "child_class": _safe_str(getattr(receipt, "child_class", "")) or _safe_str(getattr(target, "child_class", "")),
                "local_xy": _safe_xy(getattr(receipt, "local_xy", None) or getattr(target, "local_xy", None)),
                "error_code": _safe_int(getattr(receipt, "error_code", 0)),
                "posted": getattr(receipt, "posted", None) is True or bool(getattr(receipt, "ok", False)),
                "verified": getattr(receipt, "verified", None) is True,
                "anim_ms": anim_ms,
                "post_ms": post_ms,
            },
        )

    def click_at(self, x, y, *, token, button="left", double=False, label="", restore_cursor=None, expected_hwnd=None, expected_pid=None):
        return self._dispatch("click", x, y, token, button=button, double=double, label=label, expected_hwnd=expected_hwnd, expected_pid=expected_pid)

    def scroll_at(self, x, y, *, token, direction="down", notches=4, expected_hwnd=None, expected_pid=None):
        delta = WHEEL_DELTA * max(1, min(15, int(notches))) * (1 if direction == "up" else -1)
        return self._dispatch("scroll", x, y, token, delta=delta, expected_hwnd=expected_hwnd, expected_pid=expected_pid)

    def drag(self, x0, y0, x1, y1, *, token, steps=12, expected_hwnd=None, expected_pid=None):
        return self._dispatch("drag", x0, y0, token, end=(int(x1), int(y1)), steps=steps, label="拖拽", expected_hwnd=expected_hwnd, expected_pid=expected_pid)
