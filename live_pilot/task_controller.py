"""
Unified Task Controller, Frame Snapshot, Single Input Submission Path & Dispatcher (Live Pilot v0.3).

Design invariants:
1. ONE task controller & ONE input submission path (`UnifiedInputSubmitter`):
   - Semantic UIA / Shell COM / safe internal viewer are always tried BEFORE independent input.
   - ZERO system mouse movement, clicking, or wheel scrolling: `SendInput` is strictly restricted
     to keyboard events (`INPUT_KEYBOARD = 1`) after explicit per-task foreground authorization.
   - Non-UIA mouse actions (visual clicks, icons, scrolling) NEVER move, hide, click, or scroll
     the user's OS cursor. They route strictly to:
       (a) an explicitly registered isolated loopback browser CDP session (`IsolatedBrowserCdpBackend`), or
       (b) zero-config direct child-HWND queued window messages (`DirectWindowMessageDriver` via `PostMessageW`).
   - All independent mouse actions require explicit per-task/window authorization (default OFF),
     a healthy `PhysicalInputMonitor`, idle user state, matching `task_version`, unchanged
     target PID/geometry/DPI/focus state, and unoccluded target coordinates.
   - Delivery ("posted") is NEVER treated as execution success ("verified"): the controller
     checks post-action frame/state change without retrying uncertain deliveries.
   - Long text is sent in small chunks with inter-chunk user-idle, focus, and cancellation checks.
   - On interrupt/freeze, releases ONLY inputs held by Pilot itself, never user keys.
   - On partial receipt or unknown in-flight result, immediately freezes and never retries.
2. Bounded replanning & progress guard:
   - Tracks `frame_fingerprint` + action signature; stops if the exact same action repeats on an
     unchanged frame with zero state progress.
3. Pre-listening observation:
   - May capture/observe read-only state while listening, NEVER executes state-changing actions
     until the full validated utterance arrives.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import io
import os
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .app_handoff import (
    HandoffResult,
    WindowInfo,
    check_file_association,
    classify_app,
    enumerate_work_windows,
    find_last_active_work_window,
    get_process_image_info,
    launch_associated_app_and_bind,
    resolve_open_window,
)
from .assistant_local import Action, AppContext, Cancelled, EXPLORER_ONLY_OPS, Gate, check
from .doc_actions import (
    ExplorerItem,
    Resolution,
    read_document_safe,
    resolve_explorer_target,
    validate_safe_path,
)
from .explorer_uia import ExplorerUiaWorker
from .independent_input import (
    DeliveryReceipt,
    DirectWindowMessageDriver,
    IsolatedBrowserCdpBackend,
)
from .input_monitor import (
    PILOT_INPUT_EXTRA_INFO,
    PhysicalInputMonitor,
    PointerStateTracker,
    SystemCursorVisibilityGuard,
    get_monitor_info_at_point,
)
from .observers.pure_visual_pilot import (
    PureVisualPilotObserver,
    check_target_point_occlusion,
    get_client_rect_screen,
    get_window_dpi,
    get_window_pid,
)

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None

SENSITIVE_ACTION_KEYWORDS = ("发送", "提交订单", "购买", "付款", "支付", "删除", "清空", "覆盖保存", "对外分享", "分享给")


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.wintypes.WORD),
        ("wScan", ctypes.wintypes.WORD),
        ("dwFlags", ctypes.wintypes.DWORD),
        ("time", ctypes.wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    # Pad union to Win64 MOUSEINPUT size (32 bytes) so sizeof(_INPUT) == 40 (0x28),
    # which Windows SendInput strictly requires even for keyboard-only INPUT_KEYBOARD (type=1).
    _fields_ = [("ki", _KEYBDINPUT), ("_pad", ctypes.c_ubyte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.wintypes.DWORD), ("u", _INPUT_UNION)]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.wintypes.DWORD),
        ("flags", ctypes.wintypes.DWORD),
        ("hwndActive", ctypes.wintypes.HWND),
        ("hwndFocus", ctypes.wintypes.HWND),
        ("hwndCapture", ctypes.wintypes.HWND),
        ("hwndMenuOwner", ctypes.wintypes.HWND),
        ("hwndMoveSize", ctypes.wintypes.HWND),
        ("hwndCaret", ctypes.wintypes.HWND),
        ("rcCaret", ctypes.wintypes.RECT),
    ]


def get_window_focus_hwnd(target_hwnd: int) -> int:
    if _user32 is None or not target_hwnd:
        return 0
    tid = int(_user32.GetWindowThreadProcessId(target_hwnd, None))
    if not tid:
        return 0
    gi = _GUITHREADINFO()
    gi.cbSize = ctypes.sizeof(gi)
    if _user32.GetGUIThreadInfo(tid, ctypes.byref(gi)):
        return int(gi.hwndFocus or 0)
    return 0


@dataclass(frozen=True)
class ObservedFrame:
    task_version: int
    pid: int
    hwnd: int
    frame_seq: int
    capture_ts_ms: float
    client_rect_screen: Tuple[int, int, int, int]
    client_size: Tuple[int, int]
    dpi: int
    monitor_rect: Tuple[int, int, int, int]
    monitor_dpi: int
    foreground_hwnd: int
    focus_hwnd: int
    is_visible: bool
    is_iconic: bool
    occluded: bool
    jpeg_bytes: bytes
    frame_fingerprint: str
    unavailable_reason: str = ""


class Win32RawInputDriver:
    """Thin Win32 keyboard-only SendInput driver tagged with PILOT_INPUT_EXTRA_INFO.

    Structurally forbids INPUT_MOUSE (type == 0) events so Pilot can NEVER move,
    click, or scroll the user's system mouse cursor.
    """

    def send_inputs(self, inputs: List[_INPUT]) -> Tuple[int, int]:
        if _user32 is None or not inputs:
            return 0, len(inputs)
        for ev in inputs:
            if int(ev.type) != 1:
                raise RuntimeError("forbidden_system_mouse_sendinput")
        n = len(inputs)
        arr = (_INPUT * n)(*inputs)
        sent = int(_user32.SendInput(n, arr, ctypes.sizeof(_INPUT)))
        return sent, n

    def get_foreground_hwnd(self) -> int:
        return int(_user32.GetForegroundWindow()) if _user32 else 0

    def get_window_focus_hwnd(self, hwnd: int) -> int:
        return get_window_focus_hwnd(hwnd)

    def is_window(self, hwnd: int) -> bool:
        return bool(_user32.IsWindow(hwnd)) if _user32 else False

    def is_window_visible(self, hwnd: int) -> bool:
        return bool(_user32.IsWindowVisible(hwnd)) if _user32 else False

    def is_iconic(self, hwnd: int) -> bool:
        return bool(_user32.IsIconic(hwnd)) if _user32 else True

    def get_window_pid(self, hwnd: int) -> int:
        return get_window_pid(hwnd)

    def get_client_rect_screen(self, hwnd: int) -> Tuple[int, int, int, int]:
        return get_client_rect_screen(hwnd)

    def get_window_dpi(self, hwnd: int) -> int:
        return get_window_dpi(hwnd)

    def check_occlusion(
        self,
        hwnd: int,
        client_rect_screen: Tuple[int, int, int, int],
        point_px: Tuple[int, int],
        client_size: Tuple[int, int],
    ) -> Tuple[bool, str]:
        occ, hits = check_target_point_occlusion(
            hwnd, client_rect_screen, point_px, None, client_size[0], client_size[1]
        )
        if occ:
            return True, f"foreign_hwnds:{[hex(h[2]) for h in hits[:3]]}"
        return False, ""


@dataclass
class DesktopAuthorization:
    """Explicit single-session authorization bound to task_version, target window, and capability kind."""
    granted: bool = False
    task_version: int = 0
    hwnd: int = 0
    scope: str = ""
    kind: str = ""  # "mouse" | "keyboard" | "both" (explicit legacy caller only)
    granted_at_ms: float = 0.0
    granted_scopes: Dict[str, float] = field(default_factory=dict)


class UnifiedInputSubmitter:
    """
    THE single input submission path for Live Pilot v0.3.
    - Keyboard events (`submit_key` / `submit_text_chunked`) strictly use foreground `SendInput`
      tagged with `PILOT_INPUT_EXTRA_INFO` after explicit authorization.
    - Mouse events (`submit_click` / `submit_wheel`) NEVER call `SendInput`, `SetCursorPos`,
      `mouse_event`, or `SetForegroundWindow`. They route strictly to an explicitly registered
      `IsolatedBrowserCdpBackend` or zero-config `DirectWindowMessageDriver` (`PostMessageW`).
    """

    def __init__(
        self,
        *,
        gate: Gate,
        input_monitor: PhysicalInputMonitor,
        pointer_tracker: PointerStateTracker,
        cursor_guard: Optional[SystemCursorVisibilityGuard] = None,
        driver: Optional[Win32RawInputDriver] = None,
        direct_mouse_driver: Optional[DirectWindowMessageDriver] = None,
    ) -> None:
        self.gate = gate
        self.input_monitor = input_monitor
        self.pointer_tracker = pointer_tracker
        self.cursor_guard = cursor_guard or SystemCursorVisibilityGuard(allow_hide=False)
        self.cursor_guard.allow_hide = False
        self.driver = driver or Win32RawInputDriver()
        self.direct_mouse_driver = direct_mouse_driver or DirectWindowMessageDriver()

        self._submit_lock = threading.RLock()
        self.in_flight_send = False
        self.partial_receipt_frozen = False
        self._held_vks: List[int] = []
        self._held_post_mouse: List[Tuple[int, Tuple[int, int], str]] = []
        self._held_cdp_mouse: List[Tuple[IsolatedBrowserCdpBackend, float, float, str]] = []
        self._cdp_sessions: Dict[int, IsolatedBrowserCdpBackend] = {}
        self.auth = DesktopAuthorization()
        self.send_log: List[Dict[str, Any]] = []
        self.rejected_log: List[Dict[str, Any]] = []
        self.last_send_ms: float = 0.0
        self.last_receipt: Optional[DeliveryReceipt] = None

    def register_isolated_cdp_session(self, hwnd: int, backend: IsolatedBrowserCdpBackend) -> None:
        """Bind an explicitly created, loopback-only isolated browser session to one HWND."""
        with self._submit_lock:
            self._cdp_sessions[int(hwnd)] = backend

    def unregister_isolated_cdp_session(self, hwnd: int) -> None:
        with self._submit_lock:
            self._cdp_sessions.pop(int(hwnd), None)

    def get_isolated_cdp_session(self, hwnd: int) -> Optional[IsolatedBrowserCdpBackend]:
        with self._submit_lock:
            return self._cdp_sessions.get(int(hwnd))

    def revoke_authorization(self) -> None:
        with self._submit_lock:
            self.auth = DesktopAuthorization()

    @staticmethod
    def _infer_auth_kind(scope: str) -> str:
        s = str(scope or "")
        if "前景键盘" in s or "前景发送键盘" in s:
            return "keyboard"
        if "独立窗口" in s or "受控隔离网页" in s or "滚轮" in s or "点击" in s:
            return "mouse"
        return "all"

    def grant_authorization(self, task_version: int, hwnd: int, scope: str, *, kind: Optional[str] = None) -> None:
        eff_kind = kind or self._infer_auth_kind(scope)
        now = _now_ms()
        with self._submit_lock:
            if self.auth.granted and self.auth.hwnd == int(hwnd) and self.auth.task_version == int(task_version):
                scopes = dict(self.auth.granted_scopes)
            else:
                scopes = {}
            scopes[eff_kind] = now
            self.auth = DesktopAuthorization(
                granted=True,
                task_version=int(task_version),
                hwnd=int(hwnd),
                scope=scope,
                kind=eff_kind,
                granted_at_ms=now,
                granted_scopes=scopes,
            )

    def is_authorized_for(self, hwnd: int, *, kind: Optional[str] = None) -> bool:
        with self._submit_lock:
            if not (self.auth.granted and self.auth.hwnd == int(hwnd)):
                return False
            if kind is None:
                return True
            if "all" in self.auth.granted_scopes:
                return True
            return kind in self.auth.granted_scopes

    @staticmethod
    def _key_input(vk: int, scan: int, flags: int) -> _INPUT:
        return _INPUT(
            type=1,
            u=_INPUT_UNION(
                ki=_KEYBDINPUT(
                    wVk=vk,
                    wScan=scan,
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=PILOT_INPUT_EXTRA_INFO,
                )
            ),
        )

    def release_pilot_held_inputs(self) -> int:
        """Release ONLY inputs previously pressed by Pilot itself (never sends mouse SendInput)."""
        released = 0
        with self._submit_lock:
            vks = list(reversed(self._held_vks))
            self._held_vks.clear()
            post_mouse = list(reversed(self._held_post_mouse))
            self._held_post_mouse.clear()
            cdp_mouse = list(reversed(self._held_cdp_mouse))
            self._held_cdp_mouse.clear()
        for entry in post_mouse:
            child_hwnd, local_xy = entry[0], entry[1]
            btn = entry[2] if len(entry) > 2 else "left"
            try:
                ok_rel = self.direct_mouse_driver.release_held_mouse(child_hwnd, local_xy, button=btn)
            except TypeError:
                ok_rel = self.direct_mouse_driver.release_held_mouse(child_hwnd, local_xy)
            if ok_rel:
                released += 1
        for entry in cdp_mouse:
            backend, cx, cy = entry[0], entry[1], entry[2]
            btn = entry[3] if len(entry) > 3 else "left"
            try:
                ok_rel = backend.release_held_mouse(cx, cy, button=btn)
            except TypeError:
                ok_rel = backend.release_held_mouse(cx, cy)
            if ok_rel:
                released += 1
        evts: List[_INPUT] = []
        for vk in vks:
            ext = 1 if (33 <= vk <= 40 or vk == 46) else 0
            evts.append(self._key_input(vk, 0, ext | 2))
        if evts:
            sent, _ = self.driver.send_inputs(evts)
            released += sent
        self.cursor_guard.restore()
        return released

    @staticmethod
    def _is_user_pressing_inside_window(target_hwnd: int) -> bool:
        if _user32 is None or not target_hwnd:
            return False
        if not any(_user32.GetAsyncKeyState(vk) & 0x8000 for vk in (1, 2)):
            return False
        pt = ctypes.wintypes.POINT()
        if not _user32.GetCursorPos(ctypes.byref(pt)):
            return False
        hit = _user32.WindowFromPoint(pt)
        root = int(_user32.GetAncestor(hit, 2) or hit or 0) if hit else 0
        return root == int(target_hwnd)

    def _preflight_and_enter(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        auth_rect: Optional[Tuple[int, int, int, int]] = None,
        auth_dpi: Optional[int] = None,
        point_px: Optional[Tuple[int, int]] = None,
        require_auth: bool = True,
        auth_kind: Optional[str] = None,
        require_foreground: bool = True,
        auth_fg_hwnd: Optional[int] = None,
        auth_focus_hwnd: Optional[int] = None,
        require_visible: bool = True,
        allow_parallel_user_mouse: bool = False,
    ) -> Tuple[bool, str]:
        check(token)
        if self.gate.frozen or self.partial_receipt_frozen:
            return False, "not_sent:frozen"
        if not self.input_monitor.is_healthy:
            return False, "not_sent:input_monitor_unhealthy"
        if allow_parallel_user_mouse:
            if self._is_user_pressing_inside_window(target_hwnd):
                return False, "not_sent:user_active_same_target"
        elif not self.input_monitor.is_user_idle():
            return False, "not_sent:user_active_yield"
        if require_auth and not self.is_authorized_for(target_hwnd, kind=auth_kind):
            return False, "not_sent:desktop_input_unauthorized"
        if not self.driver.is_window(target_hwnd):
            return False, "not_sent:window_unavailable"
        if require_visible and (not self.driver.is_window_visible(target_hwnd) or self.driver.is_iconic(target_hwnd)):
            return False, "not_sent:window_unavailable"
        if self.driver.get_window_pid(target_hwnd) != int(target_pid):
            return False, "not_sent:pid_changed"
        live_fg = self.driver.get_foreground_hwnd()
        if require_foreground and live_fg != int(target_hwnd):
            return False, "not_sent:not_foreground_window"
        if not require_foreground and auth_fg_hwnd is not None and live_fg != int(auth_fg_hwnd):
            return False, "not_sent:focus_changed"
        focus_fn = getattr(self.driver, "get_window_focus_hwnd", get_window_focus_hwnd)
        if auth_focus_hwnd is not None and focus_fn(target_hwnd) != int(auth_focus_hwnd):
            return False, "not_sent:focus_changed"
        if auth_rect is not None:
            live_rect = self.driver.get_client_rect_screen(target_hwnd)
            if live_rect != auth_rect:
                return False, "not_sent:window_moved_or_resized"
            if auth_dpi is not None and self.driver.get_window_dpi(target_hwnd) != auth_dpi:
                return False, "not_sent:dpi_changed"
            if point_px is not None:
                csize = (auth_rect[2] - auth_rect[0], auth_rect[3] - auth_rect[1])
                if not (0 <= point_px[0] < csize[0] and 0 <= point_px[1] < csize[1]):
                    return False, "not_sent:point_out_of_client_bounds"
                occ, detail = self.driver.check_occlusion(target_hwnd, auth_rect, point_px, csize)
                if occ:
                    return False, f"not_sent:occluded:{detail}"
        return True, ""

    def _submit_atomic(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        inputs: List[_INPUT],
        op_name: str,
        auth_rect: Optional[Tuple[int, int, int, int]] = None,
        auth_dpi: Optional[int] = None,
        point_px: Optional[Tuple[int, int]] = None,
        track_held_vks: Tuple[int, ...] = (),
    ) -> Tuple[bool, str]:
        # Hard guard: SendInput path is keyboard-only!
        if any(int(ev.type) != 1 for ev in inputs):
            self.rejected_log.append({"op": op_name, "reason": "not_sent:forbidden_system_mouse_sendinput", "ts_ms": _now_ms()})
            return False, "not_sent:forbidden_system_mouse_sendinput"
        with self._submit_lock:
            if token.is_set() or self.gate.frozen or self.partial_receipt_frozen:
                self.rejected_log.append({"op": op_name, "reason": "not_sent:cancelled_before_send", "ts_ms": _now_ms()})
                return False, "not_sent:cancelled_before_send"
            ok, reason = self._preflight_and_enter(
                token=token,
                target_hwnd=target_hwnd,
                target_pid=target_pid,
                auth_rect=auth_rect,
                auth_dpi=auth_dpi,
                point_px=point_px,
                auth_kind="keyboard",
                require_foreground=True,
            )
            if not ok:
                self.rejected_log.append({"op": op_name, "reason": reason, "ts_ms": _now_ms()})
                return False, reason
            self.in_flight_send = True
            for vk in track_held_vks:
                self._held_vks.append(vk)

        send_t0 = _now_ms()
        try:
            sent, total = self.driver.send_inputs(inputs)
        except Exception as exc:
            sent, total = 0, len(inputs)
            err = f"send_exception:{exc}"
        else:
            err = ""
        send_t1 = _now_ms()

        with self._submit_lock:
            self.in_flight_send = False
            self.last_send_ms = send_t1
            if sent == total:
                for vk in track_held_vks:
                    if vk in self._held_vks:
                        self._held_vks.remove(vk)

        self.send_log.append({
            "op": op_name,
            "delivery": "keyboard_sendinput",
            "system_mouse_sent": False,
            "sent": sent,
            "total": total,
            "start_ms": round(send_t0, 3),
            "ack_ms": round(send_t1, 3),
            "err": err,
        })

        if sent == 0:
            return False, err or "not_sent:sendinput_returned_0"
        if sent != total:
            self.partial_receipt_frozen = True
            self.gate.change(freeze=True)
            self.release_pilot_held_inputs()
            return False, f"partial_sendinput:{sent}/{total}:frozen"
        return True, ""

    def _safe_precheck_fn(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        auth_rect: Tuple[int, int, int, int],
        auth_dpi: int,
        point_px: Optional[Tuple[int, int]],
        auth_fg_hwnd: Optional[int],
        auth_focus_hwnd: Optional[int],
        require_visible: bool,
        allow_parallel_user_mouse: bool = False,
    ) -> Callable[[], Tuple[bool, str]]:
        def _chk() -> Tuple[bool, str]:
            try:
                return self._preflight_and_enter(
                    token=token,
                    target_hwnd=target_hwnd,
                    target_pid=target_pid,
                    auth_rect=auth_rect,
                    auth_dpi=auth_dpi,
                    point_px=point_px,
                    auth_kind="mouse",
                    require_foreground=False,
                    auth_fg_hwnd=auth_fg_hwnd,
                    auth_focus_hwnd=auth_focus_hwnd,
                    require_visible=require_visible,
                    allow_parallel_user_mouse=allow_parallel_user_mouse,
                )
            except Cancelled:
                return False, "not_sent:cancelled_before_send"
        return _chk

    def submit_click(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        screen_xy: Tuple[int, int],
        auth_rect: Tuple[int, int, int, int],
        auth_dpi: int,
        point_px: Tuple[int, int],
        button: str = "left",
        clicks: int = 1,
        auth_fg_hwnd: Optional[int] = None,
        auth_focus_hwnd: Optional[int] = None,
        client_size: Optional[Tuple[int, int]] = None,
        require_visible: bool = True,
        allow_parallel_user_mouse: bool = False,
    ) -> Tuple[bool, str]:
        """
        Independent target-directed click.
        NEVER moves, clicks, or hides the OS mouse cursor and NEVER calls SendInput.
        Returns `(True, "posted_unverified:...")` when posted (caller MUST verify effect!).
        """
        sx, sy = int(screen_xy[0]), int(screen_xy[1])
        self.pointer_tracker.record_pilot_planned(sx, sy)

        with self._submit_lock:
            if token.is_set() or self.gate.frozen or self.partial_receipt_frozen:
                self.rejected_log.append({"op": "independent_click", "reason": "not_sent:cancelled_before_send", "ts_ms": _now_ms()})
                return False, "not_sent:cancelled_before_send"
            try:
                ok, reason = self._preflight_and_enter(
                    token=token,
                    target_hwnd=target_hwnd,
                    target_pid=target_pid,
                    auth_rect=auth_rect,
                    auth_dpi=auth_dpi,
                    point_px=point_px,
                    auth_kind="mouse",
                    require_foreground=False,
                    auth_fg_hwnd=auth_fg_hwnd,
                    auth_focus_hwnd=auth_focus_hwnd,
                    require_visible=require_visible,
                    allow_parallel_user_mouse=allow_parallel_user_mouse,
                )
            except Cancelled:
                self.rejected_log.append({"op": "independent_click", "reason": "not_sent:cancelled_before_send", "ts_ms": _now_ms()})
                return False, "not_sent:cancelled_before_send"
            if not ok:
                self.rejected_log.append({"op": "independent_click", "reason": reason, "ts_ms": _now_ms()})
                return False, reason
            cdp = self._cdp_sessions.get(int(target_hwnd))
            self.in_flight_send = True

        pre_fn = self._safe_precheck_fn(
            token=token,
            target_hwnd=target_hwnd,
            target_pid=target_pid,
            auth_rect=auth_rect,
            auth_dpi=auth_dpi,
            point_px=point_px,
            auth_fg_hwnd=auth_fg_hwnd,
            auth_focus_hwnd=auth_focus_hwnd,
            require_visible=require_visible,
            allow_parallel_user_mouse=allow_parallel_user_mouse,
        )

        send_t0 = _now_ms()
        css_x, css_y = float(point_px[0]), float(point_px[1])
        if cdp is not None:
            ok_id, st, err_id = cdp.verify_identity()
            if not ok_id:
                receipt = DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (int(css_x), int(css_y)), 0, err_id)
            else:
                ok_map, (css_x, css_y), err_map = cdp.screen_to_css((sx, sy), auth_rect, state=st)
                if not ok_map:
                    receipt = DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (int(round(css_x)), int(round(css_y))), 0, err_map)
                else:
                    try:
                        receipt = cdp.dispatch_click(target_hwnd, css_x, css_y, button=button, clicks=clicks, pre_check=pre_fn)
                    except TypeError:
                        receipt = cdp.dispatch_click(target_hwnd, css_x, css_y, pre_check=pre_fn)
        else:
            resolved = self.direct_mouse_driver.resolve_child_target(target_hwnd, target_pid, (sx, sy))
            if button == "left" and clicks == 1:
                receipt = self.direct_mouse_driver.post_click_sequence(resolved, pre_check=pre_fn)
            else:
                receipt = self.direct_mouse_driver.post_click_sequence(resolved, button=button, clicks=clicks, pre_check=pre_fn)
        send_t1 = _now_ms()

        with self._submit_lock:
            self.in_flight_send = False
            self.last_send_ms = send_t1
            self.last_receipt = receipt
            if receipt.partial:
                self.partial_receipt_frozen = True
                if receipt.delivery == "post_message" and receipt.child_hwnd:
                    self._held_post_mouse.append((receipt.child_hwnd, receipt.local_xy, button))
                elif receipt.delivery == "isolated_cdp" and cdp is not None:
                    self._held_cdp_mouse.append((cdp, css_x, css_y, button))

        self.send_log.append({
            "op": "independent_click",
            "button": button,
            "clicks": clicks,
            "delivery": receipt.delivery,
            "system_mouse_sent": False,
            "posted": receipt.posted,
            "verified": False,
            "partial": receipt.partial,
            "child_hwnd": receipt.child_hwnd,
            "child_class": receipt.child_class,
            "local_xy": list(receipt.local_xy),
            "start_ms": round(send_t0, 3),
            "ack_ms": round(send_t1, 3),
            "reason": receipt.reason,
        })

        if receipt.partial:
            self.gate.change(freeze=True)
            self.release_pilot_held_inputs()
            return False, receipt.reason
        if not receipt.ok:
            return False, receipt.reason
        return True, receipt.reason

    def submit_wheel(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        screen_xy: Tuple[int, int],
        auth_rect: Tuple[int, int, int, int],
        auth_dpi: int,
        delta: int,
        auth_fg_hwnd: Optional[int] = None,
        auth_focus_hwnd: Optional[int] = None,
        client_size: Optional[Tuple[int, int]] = None,
        require_visible: bool = True,
        allow_parallel_user_mouse: bool = False,
    ) -> Tuple[bool, str]:
        """
        Independent target-directed wheel scroll.
        NEVER moves or scrolls the OS mouse cursor and NEVER calls SendInput.
        Returns `(True, "posted_unverified:...")` when posted (caller MUST verify effect!).
        """
        sx, sy = int(screen_xy[0]), int(screen_xy[1])
        point_px = (sx - auth_rect[0], sy - auth_rect[1])

        with self._submit_lock:
            if token.is_set() or self.gate.frozen or self.partial_receipt_frozen:
                self.rejected_log.append({"op": "independent_wheel", "reason": "not_sent:cancelled_before_send", "ts_ms": _now_ms()})
                return False, "not_sent:cancelled_before_send"
            try:
                ok, reason = self._preflight_and_enter(
                    token=token,
                    target_hwnd=target_hwnd,
                    target_pid=target_pid,
                    auth_rect=auth_rect,
                    auth_dpi=auth_dpi,
                    point_px=point_px,
                    auth_kind="mouse",
                    require_foreground=False,
                    auth_fg_hwnd=auth_fg_hwnd,
                    auth_focus_hwnd=auth_focus_hwnd,
                    require_visible=require_visible,
                    allow_parallel_user_mouse=allow_parallel_user_mouse,
                )
            except Cancelled:
                self.rejected_log.append({"op": "independent_wheel", "reason": "not_sent:cancelled_before_send", "ts_ms": _now_ms()})
                return False, "not_sent:cancelled_before_send"
            if not ok:
                self.rejected_log.append({"op": "independent_wheel", "reason": reason, "ts_ms": _now_ms()})
                return False, reason
            cdp = self._cdp_sessions.get(int(target_hwnd))
            self.in_flight_send = True

        pre_fn = self._safe_precheck_fn(
            token=token,
            target_hwnd=target_hwnd,
            target_pid=target_pid,
            auth_rect=auth_rect,
            auth_dpi=auth_dpi,
            point_px=point_px,
            auth_fg_hwnd=auth_fg_hwnd,
            auth_focus_hwnd=auth_focus_hwnd,
            require_visible=require_visible,
            allow_parallel_user_mouse=allow_parallel_user_mouse,
        )

        send_t0 = _now_ms()
        if cdp is not None:
            ok_id, st, err_id = cdp.verify_identity()
            if not ok_id:
                receipt = DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (int(point_px[0]), int(point_px[1])), 0, err_id)
            else:
                ok_map, (css_x, css_y), err_map = cdp.screen_to_css((sx, sy), auth_rect, state=st)
                if not ok_map:
                    receipt = DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (int(round(css_x)), int(round(css_y))), 0, err_map)
                else:
                    # Win32 delta > 0 means scroll UP; CDP deltaY > 0 means scroll DOWN.
                    try:
                        receipt = cdp.dispatch_wheel(target_hwnd, css_x, css_y, -float(delta), pre_check=pre_fn)
                    except TypeError:
                        receipt = cdp.dispatch_wheel(target_hwnd, css_x, css_y, -float(delta))
        else:
            resolved = self.direct_mouse_driver.resolve_child_target(target_hwnd, target_pid, (sx, sy))
            try:
                receipt = self.direct_mouse_driver.post_wheel(resolved, delta, pre_check=pre_fn)
            except TypeError:
                receipt = self.direct_mouse_driver.post_wheel(resolved, delta)
        send_t1 = _now_ms()

        with self._submit_lock:
            self.in_flight_send = False
            self.last_send_ms = send_t1
            self.last_receipt = receipt

        self.send_log.append({
            "op": "independent_wheel",
            "delivery": receipt.delivery,
            "system_mouse_sent": False,
            "posted": receipt.posted,
            "verified": False,
            "child_hwnd": receipt.child_hwnd,
            "child_class": receipt.child_class,
            "start_ms": round(send_t0, 3),
            "ack_ms": round(send_t1, 3),
            "reason": receipt.reason,
        })

        if not receipt.ok:
            return False, receipt.reason
        return True, receipt.reason

    def submit_key(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        key_name: str,
    ) -> Tuple[bool, str]:
        vk_map = {
            "上": 38, "下": 40, "左": 37, "右": 39,
            "首页": 36, "末尾": 35, "翻上页": 33, "翻下页": 34,
            "回车": 13, "制表": 9, "退格": 8, "删除": 46, "保存": 83,
        }
        if key_name not in vk_map:
            return False, f"unsupported_key:{key_name}"
        code = vk_map[key_name]
        ext = 1 if (33 <= code <= 40 or code == 46) else 0
        if key_name == "保存":
            evts = [
                self._key_input(17, 0, 0),
                self._key_input(code, 0, ext),
                self._key_input(code, 0, ext | 2),
                self._key_input(17, 0, 2),
            ]
            held = (17, code)
        else:
            evts = [self._key_input(code, 0, ext), self._key_input(code, 0, ext | 2)]
            held = (code,)
        return self._submit_atomic(
            token=token,
            target_hwnd=target_hwnd,
            target_pid=target_pid,
            inputs=evts,
            op_name=f"key:{key_name}",
            track_held_vks=held,
        )

    def submit_hotkey(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        vks: List[int],
        combo_label: str = "",
    ) -> Tuple[bool, str]:
        """Foreground-verified keyboard-only hotkey submission (strictly rejects background & mouse)."""
        if not vks:
            return False, "not_sent:empty_hotkey"
        ext_set = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B}
        evts: List[_INPUT] = []
        for vk in vks:
            ext = 1 if vk in ext_set else 0
            evts.append(self._key_input(vk, 0, ext))
        for vk in reversed(vks):
            ext = 1 if vk in ext_set else 0
            evts.append(self._key_input(vk, 0, ext | 2))
        return self._submit_atomic(
            token=token,
            target_hwnd=target_hwnd,
            target_pid=target_pid,
            inputs=evts,
            op_name=f"hotkey:{combo_label or '+'.join(map(str, vks))}",
            track_held_vks=tuple(vks),
        )

    def submit_text_chunked(
        self,
        *,
        token: threading.Event,
        target_hwnd: int,
        target_pid: int,
        text: str,
        chunk_size: int = 6,
        chunk_delay_s: float = 0.02,
        on_chunk_sent: Optional[Callable[[int, int], None]] = None,
        recipient_check_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
    ) -> Tuple[bool, int, str]:
        """Send Unicode text in small chunks, checking cancel/idle/focus/recipient between every chunk."""
        clean = (text or "").replace("\r\n", "\n")
        sent_chars = 0
        eff_chunk = max(1, int(chunk_size))
        for i in range(0, len(clean), eff_chunk):
            check(token)
            if recipient_check_fn is not None:
                ok_rec, why_rec = recipient_check_fn()
                if not ok_rec:
                    return False, sent_chars, f"not_sent:{why_rec}"
            part = clean[i : i + eff_chunk]
            evts: List[_INPUT] = []
            for ch in part:
                if ch == "\n":
                    evts.append(self._key_input(13, 0, 0))
                    evts.append(self._key_input(13, 0, 2))
                else:
                    raw = ch.encode("utf-16-le")
                    for j in range(0, len(raw), 2):
                        unit = int.from_bytes(raw[j : j + 2], "little")
                        evts.append(self._key_input(0, unit, 4))  # KEYEVENTF_UNICODE
                        evts.append(self._key_input(0, unit, 6))  # KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
            ok, reason = self._submit_atomic(
                token=token,
                target_hwnd=target_hwnd,
                target_pid=target_pid,
                inputs=evts,
                op_name="type_chunk",
            )
            if not ok:
                return False, sent_chars, reason
            sent_chars += len(part)
            if on_chunk_sent:
                on_chunk_sent(sent_chars, len(clean))
            if i + eff_chunk < len(clean):
                token.wait(chunk_delay_s)
        return True, sent_chars, ""


class UnifiedTaskController:
    """
    Coordinates voice/text revisions, window handoff, UIA/OCR/VLM grounding,
    point-only highlighting, user-takeover yielding, and single-path execution.
    """

    def __init__(
        self,
        *,
        gate: Gate,
        grounder: Any,
        model: Any,
        uia: Any,
        listener: Any,
        input_monitor: PhysicalInputMonitor,
        pointer_tracker: PointerStateTracker,
        submitter: UnifiedInputSubmitter,
        ask_confirm: Callable[[threading.Event, str, Any], None],
        ask_desktop_auth: Callable[[threading.Event, str, int, str], bool],
        on_pointer: Optional[Callable[..., None]] = None,
        on_document_opened: Optional[Callable[[Any], bool]] = None,
        on_ambiguous: Optional[Callable[..., None]] = None,
        on_folder_changed: Optional[Callable[[str], None]] = None,
        on_target_rebound: Optional[Callable[[WindowInfo, str], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        on_draft_ready: Optional[Callable[[str, str, str, str], None]] = None,
        window_enumerator: Optional[Callable[[], List[WindowInfo]]] = None,
    ) -> None:
        self.gate = gate
        self.grounder = grounder
        self.ocr = grounder.ocr
        self.model = model
        self.uia = uia
        self.listener = listener
        self.input_monitor = input_monitor
        self.pointer_tracker = pointer_tracker
        self.submitter = submitter
        self.ask_confirm = ask_confirm
        self.ask_desktop_auth = ask_desktop_auth
        self.on_pointer = on_pointer
        self.on_document_opened = on_document_opened
        self.on_ambiguous = on_ambiguous
        self.on_folder_changed = on_folder_changed
        self.on_target_rebound = on_target_rebound
        self.on_status = on_status
        self.on_draft_ready = on_draft_ready
        self.window_enumerator = window_enumerator

        self.task_version: int = 0
        self.auth_root: str = ""
        self.last_explorer_target: Any = None
        self.from_explorer_handoff: bool = False
        self.binding_mode: str = "none"  # "none" | "manual" | "handoff" | "follow"
        self.active_target: Any = None
        self.excluded_hwnds: set[int] = set()
        self.last_trace: List[Dict[str, Any]] = []
        self.metrics: Dict[str, Any] = {
            "takeover_detected_ms": None,
            "last_send_before_takeover_ms": None,
            "first_ui_change_ms": None,
            "step_intervals_ms": [],
        }
        self._frame_seq: int = 0
        self._window_history: List[int] = []
        self._paused_context: Optional[Dict[str, Any]] = None
        self._last_action_sig: str = ""
        self._last_action_fp: str = ""
        self._repeat_stall_count: int = 0
        self._last_step_done_ms: float = 0.0

    def record_takeover(self, category: str) -> None:
        now = _now_ms()
        self.metrics["takeover_detected_ms"] = round(now, 3)
        self.metrics["last_takeover_category"] = category
        self.metrics["last_send_before_takeover_ms"] = round(self.submitter.last_send_ms, 3) if self.submitter.last_send_ms else None

    def record_and_check_stall(self, action_sig: str, frame_fp: str, *, max_repeats: int = 2) -> None:
        if frame_fp and action_sig == self._last_action_sig and frame_fp == self._last_action_fp:
            self._repeat_stall_count += 1
            if self._repeat_stall_count >= max_repeats:
                raise RuntimeError("相同动作与相同画面无进展，已停止以避免重复操作")
        else:
            self._last_action_sig = action_sig
            self._last_action_fp = frame_fp
            self._repeat_stall_count = 0

    def record_foreground_window(self, hwnd: int) -> None:
        h = int(hwnd or 0)
        if not h:
            return
        if h in self._window_history:
            self._window_history.remove(h)
        self._window_history.insert(0, h)
        del self._window_history[12:]

    def resolve_initial_work_window(self) -> Optional[WindowInfo]:
        return find_last_active_work_window(
            history=self._window_history,
            exclude_hwnds=self.excluded_hwnds,
        )

    def bind_target(
        self,
        target: Any,
        *,
        mode: str = "manual",
        from_explorer_handoff: bool = False,
    ) -> None:
        prev_hwnd = int(getattr(self.active_target, "hwnd", 0) or 0)
        new_hwnd = int(getattr(target, "hwnd", 0) or 0)
        if prev_hwnd != new_hwnd:
            self.submitter.revoke_authorization()
        self.active_target = target
        self.binding_mode = mode if target is not None else "none"
        self.from_explorer_handoff = bool(from_explorer_handoff)
        if not from_explorer_handoff:
            self.last_explorer_target = None
            if target is None or getattr(target, "cls", "") != "CabinetWClass":
                self.auth_root = ""

    def _uia_binding_kw(self, target: Any) -> Dict[str, Any]:
        if isinstance(self.uia, ExplorerUiaWorker):
            return {
                "expected_class": getattr(target, "cls", "") or "",
                "expected_exe": getattr(target, "exe_name", "") or "",
            }
        return {}

    def build_app_context(
        self,
        target: Any,
        *,
        uia_clues: Optional[Dict[str, Any]] = None,
    ) -> AppContext:
        hwnd = int(getattr(target, "hwnd", 0) or 0)
        pid = int(getattr(target, "pid", 0) or 0)
        title = str(getattr(target, "title", "") or "")
        cls = str(getattr(target, "cls", "") or "")
        exe_name = str(getattr(target, "exe_name", "") or "")
        if not exe_name and pid:
            exe_name, _ = get_process_image_info(pid)
        cat = str(getattr(target, "app_category", "") or "")
        disp = str(getattr(target, "display_app_name", "") or "")
        if not cat or not disp:
            c2, d2 = classify_app(exe_name, title, cls)
            cat = cat or c2
            disp = disp or d2
        is_exp = (cls == "CabinetWClass")
        clues = uia_clues if isinstance(uia_clues, dict) else {}
        labels = tuple(str(x) for x in (clues.get("control_labels") or ())[:15])
        return AppContext(
            hwnd=hwnd,
            pid=pid,
            title=title,
            cls=cls,
            exe_name=exe_name,
            app_category=cat,
            display_name=disp,
            is_explorer=is_exp,
            from_explorer_handoff=bool(self.from_explorer_handoff and not is_exp),
            has_value_pattern=bool(clues.get("has_value_pattern", False)),
            input_candidates_count=int(clues.get("input_candidates_count") or 0),
            unique_writable_input_name=str(clues.get("unique_writable_input_name", "") or ""),
            unique_writable_input_empty=clues.get("unique_writable_input_empty"),
            has_send_button=bool(clues.get("has_send_button", False)),
            control_labels=labels,
            folder_path=(self.auth_root if is_exp else ""),
        )

    def _emit_draft(self, draft_text: str, target_title: str, state: str, reason: str) -> None:
        if self.on_draft_ready is not None:
            try:
                self.on_draft_ready(draft_text, target_title, state, reason)
            except Exception:
                pass

    def _verify_switched_window_alive(self, win: WindowInfo) -> bool:
        if not self.submitter.driver.is_window(win.hwnd):
            return False
        if self.submitter.driver.get_window_pid(win.hwnd) != int(win.pid):
            return False
        if isinstance(self.submitter.driver, Win32RawInputDriver) and _user32 is not None:
            buf = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(win.hwnd, buf, len(buf))
            if buf.value != win.cls:
                return False
            if win.exe_name:
                live_exe, _ = get_process_image_info(win.pid)
                if live_exe and live_exe != win.exe_name.lower():
                    return False
        return True

    def _safe_uia_fill_text(
        self,
        actor: Any,
        step: Action,
        token: threading.Event,
        *,
        is_draft: bool,
    ) -> Tuple[Any, Dict[str, Any]]:
        target = actor.t
        val = step.value
        t_title = getattr(target, "title", "") or getattr(target, "display_app_name", "") or ""
        bkw = self._uia_binding_kw(target)

        if is_draft:
            self._emit_draft(val, t_title, "draft_preview", "草稿已生成，尚未写入输入框、未发送")

        # Ask confirmation once if sensitive keyword is present and we didn't already confirm before UIA
        confirmed_once = False
        u_info: Dict[str, Any] = {}
        try:
            u_info = self.uia.inspect_window(target.hwnd, target.pid, **bkw) or {}
        except Exception:
            u_info = {}

        uia_err = ""
        existing_len = 0
        cand_count = u_info.get("input_candidates_count")
        unique_empty = u_info.get("unique_writable_input_empty")
        if u_info.get("ok") and cand_count == 0:
            uia_err = "uia_value_target_not_found"
        elif u_info.get("ok") and isinstance(cand_count, int) and cand_count > 1:
            uia_err = "uia_value_target_ambiguous"
        elif u_info.get("ok") and cand_count == 1 and unique_empty is False:
            uia_err = "uia_target_not_empty"
        elif u_info.get("ok") and u_info.get("has_value_pattern") is False and cand_count is None:
            uia_err = "uia_value_target_not_found"
        else:
            # Target may expose a unique writable empty input box -> confirm once, then UIA safe fill!
            input_label = str(u_info.get("unique_writable_input_name") or "目标输入框")
            action_label = "草稿" if is_draft else "文字"
            prompt_msg = (
                f"对象：{t_title[:48]}\n"
                f"准备通过 UIA 安全填入「{input_label}」（不抢焦点、不改剪贴板、不覆盖已有内容、不会自动发送或按回车）：\n\n"
                f"{val}"
            )
            try:
                self.ask_confirm(token, prompt_msg, None)
                confirmed_once = True
            except Cancelled:
                raise
            except Exception as deny_exc:
                reason = f"已取消填入，{action_label}已保留（未写入、未发送）：{deny_exc}"
                self._emit_draft(val, t_title, "draft_retained", reason)
                return target, {
                    "status": "draft_retained",
                    "draft": val,
                    "filled": False,
                    "verified": False,
                    "sent": False,
                    "reason": reason,
                }
            check(token)
            actor.guard_window_alive()

            set_kw = dict(bkw)
            if isinstance(self.uia, ExplorerUiaWorker):
                set_kw["no_overwrite"] = True
            vr = self.gate.run(token, lambda: self.uia.set_value(target.hwnd, target.pid, val, **set_kw))
            if not isinstance(vr, dict):
                vr = {"ok": False, "error": "uia_set_value_unknown", "outcome_unknown": True}

            if vr.get("ok") and vr.get("verified"):
                self._emit_draft(val, t_title, "filled_unsent", "已通过 UIA 安全填入输入框（未发送、未按回车）")
                self._emit_pointer_for_target(target, "success", "已安全填入（未发送）")
                return target, {
                    "status": "draft_filled_uia" if is_draft else "typed_uia",
                    "draft": val,
                    "filled": True,
                    "verified": True,
                    "sent": False,
                    "element_name": vr.get("element_name", ""),
                    "uia": vr,
                }

            if vr.get("ok") and not vr.get("verified"):
                reason = "已调用 UIA 填入，但未能回读核验内容；已保留草稿且未重试、未发送"
                self._emit_draft(val, t_title, "unverified_retained", reason)
                self._emit_pointer_for_target(target, "waiting", "填入未核验（未重试）")
                return target, {
                    "status": "draft_retained",
                    "draft": val,
                    "filled": True,
                    "verified": False,
                    "sent": False,
                    "outcome_unknown": True,
                    "reason": reason,
                }

            if vr.get("outcome_unknown"):
                reason = "UIA 填入结果未知，已停止且不会重试或改用键盘输入；已保留草稿，未发送"
                self._emit_draft(val, t_title, "unknown_no_retry", reason)
                self._emit_pointer_for_target(target, "waiting", "结果未知已停（未重试）")
                return target, {
                    "status": "draft_retained",
                    "draft": val,
                    "filled": False,
                    "verified": False,
                    "sent": False,
                    "outcome_unknown": True,
                    "reason": reason,
                }

            uia_err = str(vr.get("error", "uia_set_value_failed"))
            existing_len = int(vr.get("existing_len") or 0)

        # Build honest Chinese explanation when UIA safe fill did not run
        if uia_err == "uia_target_not_empty":
            ex_note = f"（约 {existing_len} 字）" if existing_len else ""
            reason = f"目标输入框已有内容{ex_note}，为避免覆盖已保留草稿，未写入、未发送"
        elif uia_err == "uia_value_target_ambiguous":
            reason = "目标窗口存在多个可写输入框，无法唯一确定安全写入目标，已保留草稿，未写入、未发送"
        elif uia_err == "uia_value_target_not_found":
            reason = "目标窗口未暴露唯一可安全写入的 UIA 输入框，已保留草稿，未写入、未发送"
        else:
            reason = f"当前控件不支持 UIA 安全填入（{uia_err}），已保留草稿，未写入、未发送"

        # Chat relay drafts NEVER fall back to global keyboard injection!
        # Also NEVER overwrite non-empty box or guess among ambiguous boxes via SendInput!
        if is_draft or uia_err in ("uia_target_not_empty", "uia_value_target_ambiguous"):
            self._emit_draft(val, t_title, "draft_retained", reason)
            self._emit_pointer_for_target(target, "waiting", "已保留草稿（未输入）")
            return target, {
                "status": "draft_retained",
                "draft": val,
                "filled": False,
                "verified": False,
                "sent": False,
                "reason": reason,
            }

        # Strict safety check before even offering foreground keyboard fallback for explicit `type`:
        live_fg = self.submitter.driver.get_foreground_hwnd()
        focus_fn = getattr(self.submitter.driver, "get_window_focus_hwnd", get_window_focus_hwnd)
        live_focus = focus_fn(target.hwnd)
        if live_fg != int(target.hwnd) or not live_focus:
            bg_reason = f"{reason}（目标窗口不在前台或焦点未知，禁止后台全局键盘注入）"
            self._emit_draft(val, t_title, "draft_retained", bg_reason)
            self._emit_pointer_for_target(target, "waiting", "已保留草稿（后台未注入）")
            return target, {
                "status": "draft_retained",
                "draft": val,
                "filled": False,
                "verified": False,
                "sent": False,
                "reason": bg_reason,
            }

        if not confirmed_once and any(k in val for k in SENSITIVE_ACTION_KEYWORDS):
            try:
                self.ask_confirm(token, f"敏感内容确认：在「{t_title[:48]}」输入以下文字（不自动发送）：\n\n{val}", None)
            except Cancelled:
                raise
            except Exception as deny_exc:
                d_reason = f"已取消敏感输入，草稿已保留（未写入、未发送）：{deny_exc}"
                self._emit_draft(val, t_title, "draft_retained", d_reason)
                return target, {"status": "draft_retained", "draft": val, "filled": False, "verified": False, "sent": False, "reason": d_reason}

        if self.submitter.is_authorized_for(target.hwnd, kind="keyboard") or self._ensure_desktop_auth(
            token, target, f"在「{t_title}」当前已知焦点进行前景键盘输入（不移动系统鼠标、不自动回车）", kind="keyboard",
        ):
            if not self.wait_until_user_idle(token):
                self._emit_draft(val, t_title, "draft_retained", "用户正在操作，已让路并保留草稿")
                self._emit_pointer_for_target(target, "paused_yield", "用户操作中，已让路")
                raise RuntimeError("用户正在操作，已让路")
            ok, n_sent, k_reason = self.submitter.submit_text_chunked(
                token=token,
                target_hwnd=target.hwnd,
                target_pid=target.pid,
                text=val,
            )
            if not ok:
                fail_reason = f"前景键盘输入已停止（已发 {n_sent} 字）：{k_reason}，已保留草稿"
                self._emit_draft(val, t_title, "draft_retained", fail_reason)
                self._emit_pointer_for_target(target, "failed", k_reason[:24])
                raise RuntimeError(k_reason)
            self._emit_pointer_for_target(target, "success", f"已输入 {n_sent} 字（未发送）")
            return target, {"status": "typed_sendinput", "chars": n_sent, "sent": False}

        self._emit_draft(val, t_title, "draft_retained", reason + "（未授权前景键盘输入）")
        return target, {
            "status": "draft_retained",
            "draft": val,
            "filled": False,
            "verified": False,
            "sent": False,
            "reason": reason + "（未授权前景键盘输入）",
        }

    def bump_task_version(self, *, freeze: bool = False) -> threading.Event:
        self.task_version += 1
        self._paused_context = None
        tok = self.gate.change(freeze=freeze)
        if freeze:
            self.submitter.release_pilot_held_inputs()
            self.submitter.revoke_authorization()
        return tok

    def capture_observed_frame(self, target: Any, *, task_version: Optional[int] = None) -> ObservedFrame:
        self._frame_seq += 1
        tv = self.task_version if task_version is None else task_version
        viewer = PureVisualPilotObserver(target.pid, target.hwnd, self.grounder)
        cap = viewer.capture_frame()
        crect = cap.client_rect_screen
        mon = get_monitor_info_at_point((crect[0] + crect[2]) // 2, (crect[1] + crect[3]) // 2) if crect != (0, 0, 0, 0) else {"rect": (0, 0, 1920, 1080), "dpi": cap.dpi}
        fg = self.submitter.driver.get_foreground_hwnd()
        focus_h = get_window_focus_hwnd(target.hwnd)
        return ObservedFrame(
            task_version=tv,
            pid=cap.pid or target.pid,
            hwnd=target.hwnd,
            frame_seq=self._frame_seq,
            capture_ts_ms=cap.capture_ts_ms,
            client_rect_screen=crect,
            client_size=cap.client_size,
            dpi=cap.dpi,
            monitor_rect=tuple(mon["rect"]),
            monitor_dpi=int(mon["dpi"]),
            foreground_hwnd=fg,
            focus_hwnd=focus_h,
            is_visible=cap.is_visible,
            is_iconic=cap.is_iconic,
            occluded=cap.occluded,
            jpeg_bytes=cap.jpeg_bytes,
            frame_fingerprint=cap.frame_fingerprint,
            unavailable_reason=cap.unavailable_reason,
        )

    def pre_observe_while_listening(self, target: Any) -> Optional[ObservedFrame]:
        """Read-only observation before utterance finishes; NEVER executes any action."""
        if target is None or self.gate.frozen:
            return None
        try:
            return self.capture_observed_frame(target)
        except Exception:
            return None

    def _emit_pointer_for_target(
        self,
        target: Any,
        state: str,
        label: str,
        *,
        bbox_client: Optional[Tuple[int, int, int, int]] = None,
        bbox_screen: Optional[Tuple[int, int, int, int]] = None,
    ) -> None:
        if not self.on_pointer:
            return
        client_xy = None
        screen_xy = None
        if bbox_client is not None:
            w_box = bbox_client[2] - bbox_client[0]
            px = bbox_client[0] + min(68, max(12, w_box // 2)) if w_box > 180 else (bbox_client[0] + bbox_client[2]) // 2
            py = (bbox_client[1] + bbox_client[3]) // 2
            client_xy = (px, py)
        if client_xy is not None:
            crect = get_client_rect_screen(target.hwnd)
            screen_xy = (crect[0] + client_xy[0], crect[1] + client_xy[1])
        elif bbox_screen is not None:
            screen_xy = ((bbox_screen[0] + bbox_screen[2]) // 2, (bbox_screen[1] + bbox_screen[3]) // 2)
        if screen_xy is not None:
            self.pointer_tracker.record_pilot_planned(screen_xy[0], screen_xy[1])
        self.on_pointer(state, label, client_xy, bbox_client, screen_xy, bbox_screen)

    def _ensure_desktop_auth(self, token: threading.Event, target: Any, scope_desc: str, *, kind: Optional[str] = None) -> bool:
        eff_kind = kind or self.submitter._infer_auth_kind(scope_desc)
        if self.submitter.is_authorized_for(target.hwnd, kind=eff_kind):
            return True
        ok = bool(self.ask_desktop_auth(token, getattr(target, "title", ""), int(target.hwnd), scope_desc))
        check(token)
        if ok:
            self.submitter.grant_authorization(self.task_version, target.hwnd, scope_desc, kind=eff_kind)
            return True
        return False

    def _locate_visual_target(
        self,
        target: Any,
        query: str,
        token: threading.Event,
        *,
        allow_vlm_icon: bool = True,
    ) -> Tuple[Optional[Tuple[int, int]], Optional[Tuple[int, int, int, int]], ObservedFrame, str]:
        """Locate a UI element or text visually via UIA -> WinRT OCR -> Local VLM."""
        # 1. Try UIA TextPattern / UIA Control element first (works even occluded/background)
        try:
            u_info = self.uia.inspect_window(target.hwnd, target.pid, query)
            if u_info.get("ok") and u_info.get("control_bbox_client"):
                bc = tuple(int(v) for v in u_info["control_bbox_client"])
                bs = tuple(int(v) for v in u_info["control_bbox_screen"]) if u_info.get("control_bbox_screen") else None
                frame = self.capture_observed_frame(target)
                pt = ((bc[0] + bc[2]) // 2, (bc[1] + bc[3]) // 2)
                return pt, bc, frame, "uia_control"
        except Exception:
            pass

        # 2. Capture frame & run WinRT OCR
        frame = self.capture_observed_frame(target)
        if not frame.jpeg_bytes:
            return None, None, frame, "no_frame"

        from .assistant_windows import read_label
        try:
            pt = read_label(self.ocr, frame.jpeg_bytes, query)
        except ValueError:
            raise
        if pt is not None:
            bc = (
                max(0, pt[0] - 44),
                max(0, pt[1] - 14),
                min(frame.client_size[0], pt[0] + 44),
                min(frame.client_size[1], pt[1] + 14),
            )
            return pt, bc, frame, "winrt_ocr"

        # 3. Fallback to Local VLM (qwen3-vl:4b) for icon-only / custom-canvas targets!
        if allow_vlm_icon and self.model is not None:
            try:
                nx, ny = self.model.icon(query, frame.jpeg_bytes, token)
                cw, ch = max(1, frame.client_size[0]), max(1, frame.client_size[1])
                px = int(round(nx * (cw - 1) / 1000.0))
                py = int(round(ny * (ch - 1) / 1000.0))
                bc = (max(0, px - 24), max(0, py - 24), min(cw, px + 24), min(ch, py + 24))
                return (px, py), bc, frame, "local_vlm"
            except Cancelled:
                raise
            except Exception:
                pass

        return None, None, frame, "not_found"

    def wait_until_user_idle(
        self,
        token: threading.Event,
        *,
        idle_ms: float = 600.0,
        max_wait_s: float = 8.0,
    ) -> bool:
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            check(token)
            if self.gate.frozen:
                raise Cancelled
            if self.input_monitor.is_user_idle(idle_ms=idle_ms):
                return True
            token.wait(0.05)
        return False

    def execute_step(
        self,
        actor: Any,
        step: Action,
        token: threading.Event,
        *,
        prefer_external: bool = False,
    ) -> Tuple[Any, Dict[str, Any]]:
        """
        Execute ONE action with bounded replan/stall guards and single-path input discipline.
        Returns `(updated_target, result_dict)`.
        """
        target = actor.t
        op, val = step.op, step.value

        # Check sensitive confirmation first (draft_message/type confirm inside safe UIA flow with full draft preview!)
        if op in ("click", "icon") and any(k in val for k in SENSITIVE_ACTION_KEYWORDS):
            self.ask_confirm(token, f"敏感动作确认：执行「{val}」\n对象：{getattr(target, 'title', '')}", None)
        elif op in ("type", "draft_message") and any(k in val for k in SENSITIVE_ACTION_KEYWORDS):
            # Still ask sensitive confirmation clearly even before any fallback!
            pass

        # 0. Explicit switch to an already-open app/window (auto-match + disambiguation, NO SetForegroundWindow!)
        if op == "switch_window":
            wins = (
                self.window_enumerator()
                if self.window_enumerator is not None
                else enumerate_work_windows(exclude_hwnds=self.excluded_hwnds, include_minimized=True)
            )
            w_res = resolve_open_window(val, wins, exclude_pids={os.getpid()}, exclude_hwnds=self.excluded_hwnds)
            if w_res.status == "ambiguous":
                self._emit_pointer_for_target(target, "waiting", f"重名窗口待选择（{len(w_res.choices)}个）")
                if self.on_ambiguous:
                    self.on_ambiguous(w_res.choices, "switch_window", "")
                return target, {
                    "status": "ambiguous",
                    "choice_kind": "window",
                    "choices": [f"{w.display_app_name or w.exe_name}: {w.title}" for w in w_res.choices],
                    "reason": w_res.reason,
                }
            if w_res.status in ("blocked", "not_found") or w_res.window is None:
                self._emit_pointer_for_target(target, "failed", w_res.reason[:24])
                raise ValueError(w_res.reason)
            win = w_res.window
            if not self._verify_switched_window_alive(win):
                msg = f"目标窗口「{win.title[:30]}」已关闭或身份变化，已停止切换（未执行后续操作）"
                self._emit_pointer_for_target(target, "failed", "目标窗口已失效")
                raise RuntimeError(msg)
            self.bind_target(win, mode="manual", from_explorer_handoff=False)
            if self.on_target_rebound:
                self.on_target_rebound(win, w_res.reason)
            self._emit_pointer_for_target(win, "pointing", f"已切换：{win.display_app_name or win.title[:16]}")
            return win, {
                "status": "window_switched",
                "target_hwnd": win.hwnd,
                "target_pid": win.pid,
                "target_title": win.title,
                "app_name": win.display_app_name or win.exe_name or win.title,
                "evidence": w_res.reason,
            }

        # 1. Point-only ("在哪" / "帮我指一下") -> ZERO clicks / ZERO inputs!
        if op == "locate_only":
            pt, bc, frame, via = self._locate_visual_target(target, val, token, allow_vlm_icon=True)
            if pt is None or bc is None:
                # Also try UIA TextPattern find if locating text inside an editor/browser
                ft = self.uia.find_text(target.hwnd, target.pid, val)
                if ft.get("ok") and ft.get("bbox_client"):
                    bc = tuple(int(v) for v in ft["bbox_client"])
                    bs = tuple(int(v) for v in ft["bbox_screen"]) if ft.get("bbox_screen") else None
                    self._emit_pointer_for_target(target, "pointing", f"在这里：{val}", bbox_client=bc, bbox_screen=bs)
                    return target, {"status": "located_only", "query": val, "via": "uia_text", "bbox_client": list(bc)}
                self._emit_pointer_for_target(target, "failed", f"未找到 {val}")
                raise ValueError(f"未在当前画面找到「{val}」")
            crect = frame.client_rect_screen
            bs = (crect[0] + bc[0], crect[1] + bc[1], crect[0] + bc[2], crect[1] + bc[3])
            self._emit_pointer_for_target(target, "pointing", f"在这里：{val}", bbox_client=bc, bbox_screen=bs)
            return target, {"status": "located_only", "query": val, "via": via, "bbox_client": list(bc)}

        # 2. Find text inside editor/browser (UIA TextPattern -> OCR + bounded scroll)
        if op == "find_text":
            seen_fps: set[str] = set()
            for attempt in range(5):
                check(token)
                actor.guard_window_alive()
                ft = self.uia.find_text(target.hwnd, target.pid, val)
                if ft.get("ok") and ft.get("bbox_client"):
                    bc = tuple(int(v) for v in ft["bbox_client"])
                    bs = tuple(int(v) for v in ft["bbox_screen"]) if ft.get("bbox_screen") else None
                    self._emit_pointer_for_target(target, "pointing", f"找到「{val}」", bbox_client=bc, bbox_screen=bs)
                    return target, {
                        "status": "found_text",
                        "query": val,
                        "via": "uia_text",
                        "snippet": ft.get("snippet", ""),
                        "bbox_client": list(bc),
                    }
                if int(ft.get("doc_len") or 0) == 0 and attempt < 2:
                    # Newly opened editor may still be populating its text surface
                    token.wait(0.18)
                    continue
                frame = self.capture_observed_frame(target)
                if frame.jpeg_bytes:
                    from .assistant_windows import read_label
                    pt = read_label(self.ocr, frame.jpeg_bytes, val)
                    if pt is not None:
                        bc = (max(0, pt[0] - 80), max(0, pt[1] - 16), min(frame.client_size[0], pt[0] + 120), min(frame.client_size[1], pt[1] + 16))
                        crect = frame.client_rect_screen
                        bs = (crect[0] + bc[0], crect[1] + bc[1], crect[0] + bc[2], crect[1] + bc[3])
                        self._emit_pointer_for_target(target, "pointing", f"找到「{val}」", bbox_client=bc, bbox_screen=bs)
                        return target, {"status": "found_text", "query": val, "via": "winrt_ocr", "bbox_client": list(bc)}
                if frame.frame_fingerprint and frame.frame_fingerprint in seen_fps and attempt > 0:
                    # Same frame, same scroll, zero progress -> stop honestly!
                    break
                if frame.frame_fingerprint:
                    seen_fps.add(frame.frame_fingerprint)
                sr = self.uia.scroll(target.hwnd, target.pid, "下")
                if not sr.get("ok"):
                    break
                token.wait(0.15)
            self._emit_pointer_for_target(target, "failed", f"未找到「{val}」")
            raise ValueError(f"在当前文档/页面中未找到「{val}」")

        # 3. Guard Explorer-only ops on non-Explorer targets BEFORE touching any Explorer window!
        if op in EXPLORER_ONLY_OPS:
            cur_cat = getattr(target, "app_category", "") or classify_app(
                getattr(target, "exe_name", ""),
                getattr(target, "title", ""),
                getattr(target, "cls", ""),
            )[0]
            is_exp_tgt = (getattr(target, "cls", "") == "CabinetWClass")
            allow_hist_explorer = self.from_explorer_handoff or (
                self.binding_mode == "none" and cur_cat != "chat"
            )
            if not is_exp_tgt and not (allow_hist_explorer and self.last_explorer_target is not None):
                disp = getattr(target, "display_app_name", "") or getattr(target, "exe_name", "") or getattr(target, "title", "")
                raise ValueError(f"当前对象「{disp}」不是文件资源管理器，已阻止回退到历史文件夹窗口")

        # 3b. Real external associated application open & cross-window handoff
        if op == "open_external" or (prefer_external and op in ("open_document", "open_selected")):
            ex_target = target
            snap = self.uia.inspect_explorer(ex_target.hwnd, ex_target.pid)
            cur_cat = getattr(target, "app_category", "") or classify_app(
                getattr(target, "exe_name", ""),
                getattr(target, "title", ""),
                getattr(target, "cls", ""),
            )[0]
            allow_hist_explorer = self.from_explorer_handoff or (
                self.binding_mode == "none" and cur_cat != "chat"
            )
            if not (snap.ok and snap.is_explorer) and allow_hist_explorer and self.last_explorer_target is not None:
                # Preserve folder context ONLY when we handed off from Explorer to a document editor (never chat/unrelated apps)!
                cand = self.last_explorer_target
                snap2 = self.uia.inspect_explorer(cand.hwnd, cand.pid)
                if snap2.ok and snap2.is_explorer:
                    ex_target = cand
                    snap = snap2
            if not (snap.ok and snap.is_explorer):
                disp = getattr(target, "display_app_name", "") or getattr(target, "exe_name", "") or getattr(target, "title", "")
                raise ValueError(f"当前对象「{disp}」不是文件资源管理器，已阻止回退到历史文件夹窗口")
            if snap.ok and snap.is_explorer:
                self.last_explorer_target = ex_target
                root_dir = self.auth_root or actor.auth_root or snap.folder_path
                if not self.auth_root:
                    self.auth_root = snap.folder_path
                actor.auth_root = root_dir
                res_mode = "open_selected" if op == "open_selected" else "open_document"
                res: Resolution = resolve_explorer_target(val, snap.items, snap.selected_items, root_dir, mode=res_mode)
                if res.status == "ambiguous":
                    self._emit_pointer_for_target(ex_target, "waiting", f"重名待选择（{len(res.choices)}项）")
                    if self.on_ambiguous:
                        self.on_ambiguous(res.choices, "open_external", root_dir)
                    return ex_target, {"status": "ambiguous", "choices": [x.display_label for x in res.choices], "reason": res.reason}
                if res.status in ("blocked", "not_found", "no_selection"):
                    self._emit_pointer_for_target(ex_target, "failed", res.reason[:24])
                    raise ValueError(res.reason)
                assert res.item is not None
                if res.item.is_folder:
                    r = actor.open_resolved_item(res.item, token, mode="open_folder", auth_root=root_dir, src_client_size=snap.client_size)
                    return ex_target, r
                # Point + select in Explorer, then launch real associated app & hand off window
                bc, bs = actor._rescale_bbox_to_local_client(res.item.bbox_client, snap.client_size)
                self._emit_pointer_for_target(ex_target, "pointing", f"指向 {res.item.name}", bbox_client=bc, bbox_screen=bs)
                self.uia.select_item(ex_target.hwnd, ex_target.pid, res.item.name, res.item.stem)
                self._emit_pointer_for_target(ex_target, "opening", f"在系统软件打开 {res.item.name}", bbox_client=bc, bbox_screen=bs)
                hr: HandoffResult = launch_associated_app_and_bind(
                    res.item.path,
                    root_dir,
                    uia=self.uia,
                    is_cancelled=lambda: token.is_set() or self.gate.frozen,
                )
                if not hr.ok or hr.target is None:
                    self._emit_pointer_for_target(ex_target, "failed", "未确认新窗口")
                    raise RuntimeError(hr.reason)
                new_t = WindowInfo(
                    hr.target.hwnd, hr.target.pid, hr.target.title, hr.target.cls,
                    exe_name=hr.target.exe_name, exe_path=hr.target.exe_path,
                    app_category=hr.target.app_category, display_app_name=hr.target.display_app_name,
                )
                self.bind_target(new_t, mode="handoff", from_explorer_handoff=True)
                self.last_explorer_target = ex_target
                self.auth_root = root_dir
                if self.on_target_rebound:
                    self.on_target_rebound(new_t, hr.identity_evidence)
                self._emit_pointer_for_target(ex_target, "success", f"已切换至 {hr.target.title[:16]}")
                return new_t, {
                    "status": "handoff_opened",
                    "name": res.item.name,
                    "path": res.item.path,
                    "app": hr.app_name,
                    "new_hwnd": hr.target.hwnd,
                    "new_pid": hr.target.pid,
                    "new_title": hr.target.title,
                    "evidence": hr.identity_evidence,
                }

        # 4. Internal safe reader ("看一下..." / explicit open_internal)
        if op == "open_internal":
            r = actor.perform(Action("open_document", val), token)
            return target, r

        # 5. Click / Icon (Semantic UIA first -> Independent target-directed click, ZERO system mouse!)
        if op in ("click", "icon"):
            if op == "click":
                try:
                    r = actor.perform(step, token)
                    return target, r
                except Cancelled:
                    raise
                except Exception as uia_exc:
                    if getattr(uia_exc, "outcome_unknown", False):
                        raise
                    # Only a definitive miss permits another route. A label or
                    # localized message can contain arbitrary text, including an error code.
                    code = getattr(uia_exc, "uia_code", str(uia_exc))
                    if code not in ("uia_control_not_found", "uia_no_background_pattern"):
                        raise
            # Visual / non-UIA fallback (isolated CDP session or zero-config direct child HWND PostMessage)
            pt, bc, frame_before, via = self._locate_visual_target(target, val, token, allow_vlm_icon=True)
            if pt is None or bc is None:
                self._emit_pointer_for_target(target, "failed", f"未找到 {val}")
                raise ValueError(f"未在当前画面定位到「{val}」（未动系统鼠标）")
            crect = frame_before.client_rect_screen
            bs = (crect[0] + bc[0], crect[1] + bc[1], crect[0] + bc[2], crect[1] + bc[3])
            self._emit_pointer_for_target(target, "pending_click", f"准备独立点击 {val}", bbox_client=bc, bbox_screen=bs)
            cdp = self.submitter.get_isolated_cdp_session(target.hwnd)
            mode_label = "受控隔离网页会话" if cdp is not None else "独立窗口消息投递"
            if not self._ensure_desktop_auth(
                token,
                target,
                f"在「{getattr(target, 'title', '')}」内通过{mode_label}点击「{val}」（不移动/点击系统鼠标）",
                kind="mouse",
            ):
                self._emit_pointer_for_target(target, "pointing", f"已指路：{val}（未授权，未执行）", bbox_client=bc, bbox_screen=bs)
                raise ValueError(f"未授权独立窗口输入，已为您标出「{val}」位置（未执行，未动系统鼠标）")
            if not self.wait_until_user_idle(token):
                self._emit_pointer_for_target(target, "paused_yield", "用户操作中，已让路")
                raise RuntimeError("用户正在操作鼠标或键盘，已暂停等待")
            # Re-verify latest frame, geometry, DPI, and target coordinates before posting!
            # Snapshot focus at post-dialog pre-send time so the auth modal itself does not cause false rejection,
            # while still aborting on any focus drift during message delivery.
            pt2, bc2, frame_chk, _ = self._locate_visual_target(target, val, token, allow_vlm_icon=(via == "local_vlm"))
            if (
                pt2 is None
                or frame_chk.client_rect_screen != crect
                or frame_chk.dpi != frame_before.dpi
                or abs(pt2[0] - pt[0]) > 4
                or abs(pt2[1] - pt[1]) > 4
            ):
                self._emit_pointer_for_target(target, "failed", "目标位置已变化，未执行")
                raise RuntimeError("目标位置或缩放在授权后发生变化，已取消（未动系统鼠标）")
            sig_before = cdp.capture_signature() if cdp is not None else frame_chk.frame_fingerprint
            sx2, sy2 = frame_chk.client_rect_screen[0] + pt2[0], frame_chk.client_rect_screen[1] + pt2[1]
            # Decoupled from unrelated foreground/focus: target identity (HWND+PID), geometry, DPI,
            # occlusion, and child-HWND identity are still strictly verified before posting!
            ok, reason = self.submitter.submit_click(
                token=token,
                target_hwnd=target.hwnd,
                target_pid=target.pid,
                screen_xy=(sx2, sy2),
                auth_rect=frame_chk.client_rect_screen,
                auth_dpi=frame_chk.dpi,
                point_px=pt2,
                auth_fg_hwnd=None,
                auth_focus_hwnd=None,
                client_size=frame_chk.client_size,
            )
            receipt = self.submitter.last_receipt
            delivery = receipt.delivery if receipt is not None else ("isolated_cdp" if cdp is not None else "post_message")
            if not ok:
                # Never retry uncertain/unsupported delivery; annotate location honestly.
                if "partial_" in reason:
                    self._emit_pointer_for_target(target, "failed", "部分投递已冻结，未重试", bbox_client=bc2, bbox_screen=bs)
                else:
                    self._emit_pointer_for_target(target, "pointing", f"未执行：{val}（不支持独立点击）", bbox_client=bc2, bbox_screen=bs)
                raise RuntimeError(f"独立点击未完成（未动系统鼠标，未重试）：{reason}")
            # Delivery ("posted") != execution success: wait briefly and verify state/frame change!
            token.wait(0.15)
            check(token)
            if cdp is not None:
                sig_after = cdp.capture_signature()
                changed = bool(sig_before and sig_after and sig_after != sig_before)
            else:
                frame_after = self.capture_observed_frame(target)
                changed = bool(sig_before and frame_after.frame_fingerprint and frame_after.frame_fingerprint != sig_before)
            if changed:
                self._emit_pointer_for_target(target, "success", f"已独立点击 {val}", bbox_client=bc2, bbox_screen=bs)
                return target, {
                    "status": "clicked_independent",
                    "target": val,
                    "via": via,
                    "delivery": delivery,
                    "posted": True,
                    "verified": True,
                    "frame_changed": True,
                    "system_mouse_moved": False,
                    "screen_xy": [sx2, sy2],
                }
            # No observable change -> NEVER retry; report honestly as posted_unverified!
            self._emit_pointer_for_target(target, "waiting", f"已投递未确认：{val}（未重试）", bbox_client=bc2, bbox_screen=bs)
            return target, {
                "status": "posted_unverified",
                "target": val,
                "via": via,
                "delivery": delivery,
                "posted": True,
                "verified": False,
                "frame_changed": False,
                "system_mouse_moved": False,
                "screen_xy": [sx2, sy2],
                "reason": "已投递独立窗口消息，但未检测到目标画面变化，已停止且未重试、未移动系统鼠标",
            }

        # 6. Drafts & Typing: ALWAYS prefer approved safe UIA fill (no overwrite, no focus steal, no auto-send!)
        if op == "draft_message":
            return self._safe_uia_fill_text(actor, step, token, is_draft=True)

        if op == "type":
            return self._safe_uia_fill_text(actor, step, token, is_draft=False)

        if op == "key":
            if val in {"回车", "删除", "保存", "退格"}:
                self.ask_confirm(token, f"确认按键「{val}」？可能提交、保存或删除内容", None)
            if not self._ensure_desktop_auth(
                token, target,
                f"在「{getattr(target, 'title', '')}」前景发送键盘按键「{val}」（不移动系统鼠标）",
                kind="keyboard",
            ):
                raise ValueError(f"未授权发送按键「{val}」")
            ok, reason = self.submitter.submit_key(
                token=token,
                target_hwnd=target.hwnd,
                target_pid=target.pid,
                key_name=val,
            )
            if not ok:
                raise RuntimeError(reason)
            self._emit_pointer_for_target(target, "success", f"已按 {val}")
            return target, {"status": "key_sent", "key": val}

        # 7. Scroll (UIA ScrollPattern first -> Independent wheel message/CDP, ZERO system mouse!)
        if op == "scroll":
            try:
                r = actor.perform(step, token)
                return target, r
            except Cancelled:
                raise
            except Exception as uia_exc:
                if getattr(uia_exc, "outcome_unknown", False):
                    raise
                if getattr(uia_exc, "uia_code", str(uia_exc)) != "uia_scroll_unsupported":
                    raise
            frame = self.capture_observed_frame(target)
            if not frame.jpeg_bytes or frame.client_size[0] <= 0 or frame.client_size[1] <= 0:
                raise RuntimeError("目标窗口当前不可滚动或无可用画面（未动系统鼠标）")
            cdp = self.submitter.get_isolated_cdp_session(target.hwnd)
            mode_label = "受控隔离网页会话" if cdp is not None else "独立窗口滚轮消息"
            if not self._ensure_desktop_auth(
                token,
                target,
                f"在「{getattr(target, 'title', '')}」通过{mode_label}向{val}滚动（不移动/滚动系统鼠标）",
                kind="mouse",
            ):
                raise ValueError("当前窗口不支持 UIA 后台滚动，且未授权独立滚轮消息（未执行，未动系统鼠标）")
            if not self.wait_until_user_idle(token):
                self._emit_pointer_for_target(target, "paused_yield", "用户操作中，已让路")
                raise RuntimeError("用户正在操作，已让路")
            frame_chk = self.capture_observed_frame(target)
            if frame_chk.client_rect_screen != frame.client_rect_screen or frame_chk.dpi != frame.dpi or frame_chk.client_size[0] <= 0 or frame_chk.client_size[1] <= 0:
                raise RuntimeError("目标窗口位置或缩放在授权后发生变化，已取消滚动（未动系统鼠标）")
            crect = frame_chk.client_rect_screen
            cx = (crect[0] + crect[2]) // 2
            cy = (crect[1] + crect[3]) // 2
            delta = 360 if val == "上" else -360
            sig_before = cdp.capture_signature() if cdp is not None else frame_chk.frame_fingerprint
            ok, reason = self.submitter.submit_wheel(
                token=token,
                target_hwnd=target.hwnd,
                target_pid=target.pid,
                screen_xy=(cx, cy),
                auth_rect=crect,
                auth_dpi=frame_chk.dpi,
                delta=delta,
                auth_fg_hwnd=None,
                auth_focus_hwnd=None,
                client_size=frame_chk.client_size,
            )
            receipt = self.submitter.last_receipt
            delivery = receipt.delivery if receipt is not None else ("isolated_cdp" if cdp is not None else "post_message")
            if not ok:
                raise RuntimeError(f"独立滚动未完成（未动系统鼠标，未重试）：{reason}")
            token.wait(0.15)
            check(token)
            if cdp is not None:
                sig_after = cdp.capture_signature()
                changed = bool(sig_before and sig_after and sig_after != sig_before)
            else:
                frame_after = self.capture_observed_frame(target)
                changed = bool(sig_before and frame_after.frame_fingerprint and frame_after.frame_fingerprint != sig_before)
            if changed:
                self._emit_pointer_for_target(target, "success", f"已独立向{val}滚动")
                return target, {
                    "status": "scrolled_independent",
                    "direction": val,
                    "delivery": delivery,
                    "posted": True,
                    "verified": True,
                    "frame_changed": True,
                    "system_mouse_moved": False,
                }
            self._emit_pointer_for_target(target, "waiting", f"已投递滚动未确认（未重试）")
            return target, {
                "status": "scrolled_posted_unverified",
                "direction": val,
                "delivery": delivery,
                "posted": True,
                "verified": False,
                "frame_changed": False,
                "system_mouse_moved": False,
                "reason": "已投递独立滚轮消息，但未检测到画面变化，未重试、未移动系统鼠标",
            }

        # 8. Default: Explorer / UIA background operations via actor
        r = actor.perform(step, token)
        return target, r
