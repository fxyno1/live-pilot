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
    nx = max(0, min(65535, ((clamped_x - vx) * 65536 + vw - 1) // vw))
    ny = max(0, min(65535, ((clamped_y - vy) * 65536 + vh - 1) // vh))
    return (nx, ny)


def _make_mouse_input(dx: int, dy: int, flags: int, mouse_data: int = 0) -> _MOUSE_INPUT_STRUCT:
    return _MOUSE_INPUT_STRUCT(
        type=INPUT_MOUSE,
        u=_INPUT_UNION(
            mi=_MOUSEINPUT(
                dx=int(dx),
                dy=int(dy),
                mouseData=int(mouse_data) & 0xFFFFFFFF,
                dwFlags=int(flags),
                time=0,
                dwExtraInfo=PILOT_INPUT_EXTRA_INFO,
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
    """Thread-safe Skydive-style dual-cursor driver.

    - Visually moves ONLY the overlay AI pointer (`on_point`) along a smooth ease-out arc,
      leaving the user's real OS white cursor untouched during hovering/moving.
    - On actual clicks/scrolls, briefly borrows the OS cursor via `PILOT_INPUT_EXTRA_INFO`-tagged
      `SendInput(0xE001)` and restores it back to the user's saved `anchor` within milliseconds
      (matching Skydive's observed anchor-restore behavior).
    - Immediately yields to the user if physical input is detected via `WH_MOUSE_LL`.
    """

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
        self._lock = threading.Lock()
        self._last_overlay_xy: Optional[Tuple[int, int]] = None
        self.action_log: List[Dict[str, Any]] = []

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
            "extra_info": hex(PILOT_INPUT_EXTRA_INFO),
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

    def _wait_initial_idle(self, token: Any) -> bool:
        """Briefly wait out post-Enter debounce when user just submitted a command via bar/mic."""
        if self.input_monitor is None:
            return True
        deadline = time.monotonic() + self.idle_wait_s
        while time.monotonic() < deadline:
            check(token)
            if self.gate is not None and self.gate.frozen:
                return False
            if self.input_monitor.is_user_idle():
                return True
            token.wait(0.05)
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
        natural_dur = max(0.065, min(0.185, 0.050 + 0.0052 * math.sqrt(dist)))
        max_dur = max(0.05, cadence_s * max(steps, 12))
        total_dur = min(natural_dur, max_dur)
        t0 = time.monotonic()
        max_iters = max(2, int(math.ceil(total_dur / cadence_s)) + 2)

        for i in range(1, max_iters + 1):
            why = self._check_yield(token, baseline_user_events)
            if why:
                return False, why
            elapsed = time.monotonic() - t0
            # Advance by real elapsed time (with minimum step progress if clock granularity is coarse)
            u = min(1.0, max(i / max_iters, elapsed / total_dur))
            om = 1.0 - u
            e = 0.55 * (1.0 - om * om * om) + 0.45 * (3.0 * u * u - 2.0 * u * u * u)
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
    ) -> VisualMouseResult:
        check(token)
        tx, ty = int(x), int(y)
        root, pid = _target_root_at(tx, ty)
        if root and is_window_elevated(root, pid):
            return self._record(
                "click",
                VisualMouseResult(False, "elevated_blocked", (tx, ty), target_hwnd=root, target_pid=pid, error="目标窗口以管理员权限运行，Windows UIPI 拦截了输入"),
            )
        if not self._wait_initial_idle(token):
            return self._record("click", VisualMouseResult(False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid, yielded=True, error="用户正在操作鼠标或键盘，已让位"))

        base = self._physical_count()
        # Step 1: Glide ONLY the AI overlay pointer to the target (user white cursor stays put!)
        ok_m, why_m = self._animate_overlay_to(tx, ty, token=token, baseline_user_events=base, label=label, state="click")
        if not ok_m:
            return self._record("click", VisualMouseResult(False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid, yielded=("user" in why_m), error=why_m))

        # Step 2: Save user's white cursor anchor, momentarily borrow OS cursor to click, and restore immediately!
        anchor = get_cursor_pos()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        nx, ny = _normalize_virtual_desktop(tx, ty)
        ax, ay = _normalize_virtual_desktop(anchor[0], anchor[1])
        down_f, up_f = (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP) if button == "right" else (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
        want_restore = self.restore_anchor if restore_cursor is None else bool(restore_cursor)

        why = self._check_yield(token, base)
        if why:
            return self._record("click", VisualMouseResult(False, "yielded", (tx, ty), target_hwnd=root, target_pid=pid, yielded=True, error=why), down_f | up_f)

        sent_total = 0
        restored = False
        if not double:
            batch = [
                _make_mouse_input(nx, ny, abs_flags),
                _make_mouse_input(0, 0, down_f),
                _make_mouse_input(0, 0, up_f),
            ]
            if want_restore:
                batch.append(_make_mouse_input(ax, ay, abs_flags))
            s, err = self._send(batch)
            sent_total = s
            if s < 3:
                return self._record("click", VisualMouseResult(False, "send_failed", (tx, ty), target_hwnd=root, target_pid=pid, error=f"sendinput_click_failed:{err}"), down_f | up_f)
            restored = want_restore and (s == len(batch))
        else:
            # Double-click: keep position at target across the 50ms inter-click gap, then restore anchor!
            s1, err1 = self._send([
                _make_mouse_input(nx, ny, abs_flags),
                _make_mouse_input(0, 0, down_f),
                _make_mouse_input(0, 0, up_f),
            ])
            sent_total += s1
            if s1 != 3:
                if want_restore:
                    self._send([_make_mouse_input(ax, ay, abs_flags)])
                return self._record("click", VisualMouseResult(False, "send_failed", (tx, ty), target_hwnd=root, target_pid=pid, error=f"sendinput_click_failed:{err1}"), down_f | up_f)
            token.wait(0.05)
            batch2 = [_make_mouse_input(0, 0, down_f), _make_mouse_input(0, 0, up_f)]
            if want_restore and self._check_yield(token, base) is None:
                batch2.append(_make_mouse_input(ax, ay, abs_flags))
            s2, err2 = self._send(batch2)
            sent_total += s2
            if s2 < 2:
                return self._record("click", VisualMouseResult(False, "send_failed", (tx, ty), target_hwnd=root, target_pid=pid, error=f"sendinput_click_failed:{err2}"), down_f | up_f)
            restored = want_restore and (s2 == len(batch2))

        return self._record(
            "double_click" if double else f"{button}_click",
            VisualMouseResult(True, "clicked", (tx, ty), target_hwnd=root, target_pid=pid, restored=restored, extra={"button": button, "double": double, "sent": sent_total, "anchor": list(anchor)}),
            down_f | up_f,
        )

    def drag(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        *,
        token: Any,
        steps: int = 12,
    ) -> VisualMouseResult:
        check(token)
        root, pid = _target_root_at(x0, y0)
        if root and is_window_elevated(root, pid):
            return self._record("drag", VisualMouseResult(False, "elevated_blocked", (x1, y1), target_hwnd=root, target_pid=pid, error="目标窗口以管理员权限运行，Windows UIPI 拦截了拖拽"))
        if not self._wait_initial_idle(token):
            return self._record("drag", VisualMouseResult(False, "yielded", (x0, y0), target_hwnd=root, target_pid=pid, yielded=True, error="用户正在操作，已让位"))

        base = self._physical_count()
        ok_a, why_a = self._animate_overlay_to(int(x0), int(y0), token=token, baseline_user_events=base, label="拖拽", state="click")
        if not ok_a:
            return self._record("drag", VisualMouseResult(False, "yielded", (x0, y0), yielded=True, error=why_a))

        anchor = get_cursor_pos()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        nx0, ny0 = _normalize_virtual_desktop(int(x0), int(y0))
        ax, ay = _normalize_virtual_desktop(anchor[0], anchor[1])
        held = False
        restored = False
        yielded = False
        try:
            s_d, err_d = self._send([_make_mouse_input(nx0, ny0, abs_flags), _make_mouse_input(0, 0, MOUSEEVENTF_LEFTDOWN)])
            if s_d != 2:
                return self._record("drag", VisualMouseResult(False, "send_failed", (x0, y0), error=f"drag_down_failed:{err_d}"), MOUSEEVENTF_LEFTDOWN)
            held = True
            n = max(4, min(30, int(steps)))
            for i in range(1, n + 1):
                why = self._check_yield(token, base)
                if why:
                    yielded = True
                    return self._record("drag", VisualMouseResult(False, "yielded", (int(x0), int(y0)), yielded=True, error=why), MOUSEEVENTF_LEFTDOWN)
                t = i / n
                cx = int(round(x0 + (x1 - x0) * t))
                cy = int(round(y0 + (y1 - y0) * t))
                self._last_overlay_xy = (cx, cy)
                if self.on_point is not None:
                    try:
                        self.on_point(cx, cy, "click", "拖拽", (cx - 16, cy - 16, cx + 16, cy + 16))
                    except Exception:
                        pass
                nx, ny = _normalize_virtual_desktop(cx, cy)
                self._send([_make_mouse_input(nx, ny, abs_flags)])
                token.wait(0.015)
            return self._record("drag", VisualMouseResult(True, "dragged", (int(x1), int(y1)), target_hwnd=root, target_pid=pid, restored=self.restore_anchor, extra={"anchor": list(anchor)}), abs_flags | MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_LEFTUP)
        finally:
            if held:
                tail = [_make_mouse_input(0, 0, MOUSEEVENTF_LEFTUP)]
                if self.restore_anchor and not yielded:
                    tail.append(_make_mouse_input(ax, ay, abs_flags))
                    restored = True
                self._send(tail)

    def scroll_at(
        self,
        x: int,
        y: int,
        *,
        direction: str = "down",
        notches: int = 4,
        token: Any,
    ) -> VisualMouseResult:
        check(token)
        tx, ty = int(x), int(y)
        root, pid = _target_root_at(tx, ty)
        if root and is_window_elevated(root, pid):
            return self._record("scroll", VisualMouseResult(False, "elevated_blocked", (tx, ty), target_hwnd=root, target_pid=pid, error="目标窗口以管理员权限运行，Windows UIPI 拦截了滚动"))
        if not self._wait_initial_idle(token):
            return self._record("scroll", VisualMouseResult(False, "yielded", (tx, ty), yielded=True, error="用户正在操作，已让位"))
        base = self._physical_count()
        ok_m, why_m = self._animate_overlay_to(tx, ty, token=token, baseline_user_events=base, label="", state="hover")
        if not ok_m:
            return self._record("scroll", VisualMouseResult(False, "yielded", (tx, ty), yielded=("user" in why_m), error=why_m))

        anchor = get_cursor_pos()
        abs_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        nx, ny = _normalize_virtual_desktop(tx, ty)
        ax, ay = _normalize_virtual_desktop(anchor[0], anchor[1])
        delta = (WHEEL_DELTA * max(1, min(15, int(notches)))) * (1 if direction == "up" else -1)
        batch = [
            _make_mouse_input(nx, ny, abs_flags),
            _make_mouse_input(0, 0, MOUSEEVENTF_WHEEL, mouse_data=delta),
        ]
        if self.restore_anchor:
            batch.append(_make_mouse_input(ax, ay, abs_flags))
        s, err = self._send(batch)
        if s < 2:
            return self._record("scroll", VisualMouseResult(False, "send_failed", (tx, ty), error=f"wheel_failed:{err}"), MOUSEEVENTF_WHEEL)
        return self._record("scroll", VisualMouseResult(True, "scrolled", (tx, ty), target_hwnd=root, target_pid=pid, restored=(self.restore_anchor and s == len(batch)), extra={"direction": direction, "notches": notches, "anchor": list(anchor)}), MOUSEEVENTF_WHEEL)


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
