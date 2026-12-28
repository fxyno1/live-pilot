"""
Unified Phase 1C-2 Controlled Mouse Session (shared by dry-run rehearsal, regression tests, and live mode).

Key guarantees:
1. Single-point geometry binding: screenshot's authoritative `(pid, hwnd, client_rect_screen, client_size, dpi)`
   produces ONE exact `checked_screen_xy`. Before sending, live Win32 checks confirm ZERO move, resize,
   DPI change, focus loss, window replacement, or target-point occlusion — and the EXACT SAME `checked_screen_xy`
   is passed to `system.send_left_click(...)` (never recomputed from a second rect read!).
2. Synchronized emergency-stop vs send ordering (deadlock-free):
   - `on_emergency_stop` records `estop_requested_ms`, sets `stop_ev`, cancels Runner revision, triggers
     `hub.trigger_emergency_stop`, and stops active frame polling.
   - Right before entering `send_left_click`, the dispatcher enters `hub.with_state_lock(...)` to atomically
     check estop/cancel/freeze and flip `in_flight_send=True` + record `send_start_ms`.
   - If estop finished first -> returns `"not_sent:emergency_stop_before_send"` with **0** `send_left_click` calls!
   - If send already started -> estop does NOT block/deadlock; records `in_flight_at_estop=True`, lets the
     in-flight call return its honest receipt, freezes the hub, and blocks ALL subsequent clicks!
   - NEVER self-resumes after estop/cancel/unknown_in_flight.
3. Continuous on-demand frame polling per action (`request_id`-correlated):
   - Polls `observer.capture_and_publish(...)` until the waiter finishes, deadline expires, or estop fires.
   - Joins & terminates the prior action's poller before the next step starts so late frames never cross steps.
   - Read-only retries ONLY — never re-clicks!
4. Unique window lookup by PID (`find_unique_hwnd_for_pid`) and named Windows desktop mutex helper.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from .backends.local_executor import LocalActionRequest, LocalStepExecutor
from .observation_wait import ObservationHub, ObservationRecord, locate_unique_target
from .observers.pure_visual_pilot import (
    check_target_point_occlusion,
    client_point_to_screen,
    get_client_rect_screen,
    get_window_dpi,
    get_window_pid,
)
from .safety import DoubleEscEmergencyListener
from .step_runner import ChainResult, LocalStepRunner, StepSpec

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None
_ERROR_ALREADY_EXISTS = 183


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


def find_matching_hwnds_for_pid(pid: int, title_substr: str = "PilotTest") -> List[int]:
    if _user32 is None:
        return []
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
        return True

    _user32.EnumWindows(_cb, 0)
    return matches


def find_unique_hwnd_for_pid(pid: int, title_substr: str = "PilotTest") -> Tuple[Optional[int], str]:
    matches = find_matching_hwnds_for_pid(pid, title_substr)
    if len(matches) == 0:
        return None, f"window_not_found_for_pid:{pid}"
    if len(matches) > 1:
        return None, f"multiple_windows_for_pid:{pid}:{[hex(h) for h in matches]}"
    return matches[0], ""


class NamedDesktopMutex:
    """Windows named mutex preventing two desktop-control instances from operating concurrently."""

    def __init__(self, name: str = "Local\\LivePilot_DesktopControl_v1") -> None:
        self.name = name
        self._handle: Any = None
        self.acquired = False

    def acquire(self) -> Tuple[bool, str]:
        if _kernel32 is None:
            return False, "kernel32_unavailable"
        _kernel32.SetLastError.argtypes = [ctypes.wintypes.DWORD]
        _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
        _kernel32.CreateMutexW.restype = ctypes.c_void_p
        _kernel32.GetLastError.restype = ctypes.wintypes.DWORD
        _kernel32.SetLastError(0)
        h = _kernel32.CreateMutexW(None, False, self.name)
        if not h:
            return False, "create_mutex_failed"
        err = int(_kernel32.GetLastError())
        if err == _ERROR_ALREADY_EXISTS:
            _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            _kernel32.CloseHandle(h)
            return False, f"another_instance_running:{self.name}"
        self._handle = h
        self.acquired = True
        return True, ""

    def release(self) -> None:
        if self._handle is not None and _kernel32 is not None:
            try:
                _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                _kernel32.CloseHandle(self._handle)
            except Exception:
                pass
        self._handle = None
        self.acquired = False


class SystemOps(Protocol):
    def is_window(self, hwnd: int) -> bool: ...
    def is_window_visible(self, hwnd: int) -> bool: ...
    def is_iconic(self, hwnd: int) -> bool: ...
    def get_window_pid(self, hwnd: int) -> int: ...
    def get_foreground_hwnd(self) -> int: ...
    def get_client_rect_screen(self, hwnd: int) -> Tuple[int, int, int, int]: ...
    def get_window_dpi(self, hwnd: int) -> int: ...
    def check_target_point_occlusion(
        self,
        hwnd: int,
        client_rect_screen: Tuple[int, int, int, int],
        target_px: Tuple[int, int],
        target_bounds_norm: Optional[Dict[str, float]],
        img_w: int,
        img_h: int,
    ) -> Tuple[bool, str]: ...
    def send_left_click(self, screen_x: int, screen_y: int) -> Tuple[bool, str]: ...


class Win32SystemOps:
    """Real Win32 inspection + optional real SendInput (disabled unless allow_real_input=True)."""

    def __init__(self, *, allow_real_input: bool = False) -> None:
        self.allow_real_input = bool(allow_real_input)

    def is_window(self, hwnd: int) -> bool:
        return bool(_user32.IsWindow(hwnd)) if _user32 else False

    def is_window_visible(self, hwnd: int) -> bool:
        return bool(_user32.IsWindowVisible(hwnd)) if _user32 else False

    def is_iconic(self, hwnd: int) -> bool:
        return bool(_user32.IsIconic(hwnd)) if _user32 else True

    def get_window_pid(self, hwnd: int) -> int:
        return get_window_pid(hwnd)

    def get_foreground_hwnd(self) -> int:
        return int(_user32.GetForegroundWindow()) if _user32 else 0

    def get_client_rect_screen(self, hwnd: int) -> Tuple[int, int, int, int]:
        return get_client_rect_screen(hwnd)

    def get_window_dpi(self, hwnd: int) -> int:
        return get_window_dpi(hwnd)

    def check_target_point_occlusion(
        self,
        hwnd: int,
        client_rect_screen: Tuple[int, int, int, int],
        target_px: Tuple[int, int],
        target_bounds_norm: Optional[Dict[str, float]],
        img_w: int,
        img_h: int,
    ) -> Tuple[bool, str]:
        occ, hits = check_target_point_occlusion(
            hwnd,
            client_rect_screen,
            target_px,
            target_bounds_norm=target_bounds_norm,
            img_w=img_w,
            img_h=img_h,
        )
        if occ:
            return True, f"foreign_hwnds:{[hex(h[2]) for h in hits[:3]]}"
        return False, ""

    def send_left_click(self, screen_x: int, screen_y: int) -> Tuple[bool, str]:
        if not self.allow_real_input:
            return False, "not_sent:real_input_disabled"
        INPUT_MOUSE = 0
        MOUSEEVENTF_MOVE = 0x0001
        MOUSEEVENTF_LEFTDOWN = 0x0002
        MOUSEEVENTF_LEFTUP = 0x0004
        MOUSEEVENTF_VIRTUALDESK = 0x4000
        MOUSEEVENTF_ABSOLUTE = 0x8000
        SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", ctypes.wintypes.LONG),
                ("dy", ctypes.wintypes.LONG),
                ("mouseData", ctypes.wintypes.DWORD),
                ("dwFlags", ctypes.wintypes.DWORD),
                ("time", ctypes.wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT)]

        class _INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.wintypes.DWORD), ("u", _INPUT_UNION)]

        vx = _user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        vy = _user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        vw = max(1, _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) - 1)
        vh = max(1, _user32.GetSystemMetrics(SM_CYVIRTUALSCREEN) - 1)
        ax = int(round((int(screen_x) - vx) * 65535.0 / vw))
        ay = int(round((int(screen_y) - vy) * 65535.0 / vh))
        flags_move = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        evts = (_INPUT * 3)(
            _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(dx=ax, dy=ay, mouseData=0, dwFlags=flags_move, time=0, dwExtraInfo=0))),
            _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(dx=ax, dy=ay, mouseData=0, dwFlags=MOUSEEVENTF_LEFTDOWN, time=0, dwExtraInfo=0))),
            _INPUT(type=INPUT_MOUSE, u=_INPUT_UNION(mi=_MOUSEINPUT(dx=ax, dy=ay, mouseData=0, dwFlags=MOUSEEVENTF_LEFTUP, time=0, dwExtraInfo=0))),
        )
        sent = int(_user32.SendInput(3, evts, ctypes.sizeof(_INPUT)))
        if sent == 0:
            return False, "not_sent:sendinput_returned_0"
        if sent != 3:
            return False, f"partial_sendinput:{sent}/3"
        return True, ""


@dataclass
class SendAuditEvent:
    step_name: str
    target_query: str
    request_id: str
    point_norm: Dict[str, float]
    point_px: List[int]
    checked_screen_xy: List[int]
    sent_screen_xy: List[int]
    bound_client_rect: List[int]
    live_client_rect: List[int]
    bound_dpi: int
    live_dpi: int
    send_start_ms: float
    send_ack_ms: float
    ok: bool
    err: str
    in_flight_at_estop: bool = False


class _ActionPoller:
    """Scoped per-action read-only frame poller correlated to one `request_id`."""

    def __init__(
        self,
        *,
        observer: Any,
        hub: ObservationHub,
        task_id: str,
        revision: int,
        window_id: str,
        request_id: str,
        deadline_ms: float,
        stop_ev: threading.Event,
        poll_interval_ms: float,
        save_dir: Optional[Path],
        on_capture: Callable[[str, Any, Optional[ObservationRecord]], None],
    ) -> None:
        self.observer = observer
        self.hub = hub
        self.task_id = task_id
        self.revision = revision
        self.window_id = window_id
        self.request_id = request_id
        self.deadline_ms = deadline_ms
        self.stop_ev = stop_ev
        self.done_ev = threading.Event()
        self.poll_interval_ms = max(0.0, float(poll_interval_ms))
        self.save_dir = save_dir
        self.on_capture = on_capture
        self.capture_count = 0
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self, timeout_s: float = 1.5) -> None:
        self.done_ev.set()
        self.thread.join(timeout=timeout_s)

    def _run(self) -> None:
        while not self.done_ev.is_set() and not self.stop_ev.is_set() and _now_ms() < self.deadline_ms:
            if self.hub.is_aborted(self.task_id, self.revision, self.window_id) is not None:
                break
            cap, obs, _ = self.observer.capture_and_publish(
                self.hub,
                task_id=self.task_id,
                revision=self.revision,
                request_id=self.request_id,
            )
            self.capture_count += 1
            self.on_capture(self.request_id, cap, obs)
            if self.save_dir is not None and getattr(cap, "jpeg_bytes", None):
                (self.save_dir / f"{self.request_id}_c{self.capture_count}.jpg").write_bytes(cap.jpeg_bytes)
            if self.done_ev.is_set() or self.stop_ev.is_set():
                break
            if self.poll_interval_ms > 0:
                self.done_ev.wait(self.poll_interval_ms / 1000.0)


class ControlledMouseSession:
    """
    Runs the exact same 2-step `refresh_list -> select_draft` pipeline for both
    no-input rehearsal and authorized live clicking.
    """

    def __init__(
        self,
        *,
        hub: ObservationHub,
        observer: Any,
        system: SystemOps,
        bound_pid: int,
        bound_hwnd: int,
        task_id: str,
        revision: int = 1,
        poll_interval_ms: float = 25.0,
        save_dir: Optional[Path] = None,
        require_listener_running: bool = True,
        listener_factory: Optional[Callable[[Callable[[str], None]], DoubleEscEmergencyListener]] = None,
    ) -> None:
        self.hub = hub
        self.observer = observer
        self.system = system
        self.bound_pid = int(bound_pid)
        self.bound_hwnd = int(bound_hwnd)
        self.window_id = f"hwnd_{self.bound_hwnd:x}"
        self.task_id = task_id
        self.revision = int(revision)
        self.poll_interval_ms = poll_interval_ms
        self.save_dir = save_dir
        self.require_listener_running = require_listener_running

        self.stop_ev = threading.Event()
        self.estop_requested_ms: Optional[float] = None
        self.frozen_ms: Optional[float] = None
        self.estop_reason: str = ""
        self.in_flight_send: bool = False
        self.in_flight_at_estop: bool = False
        self.system_send_calls: int = 0
        self.send_audit: List[SendAuditEvent] = []
        self.rejected_before_send: List[Dict[str, Any]] = []
        self.capture_log: List[Dict[str, Any]] = []
        self._active_pollers: Dict[str, _ActionPoller] = {}
        self._poller_lock = threading.Lock()
        self._req_counter = 0

        self.hub.set_active_context(self.task_id, self.revision, self.window_id, pid=self.bound_pid, hwnd=self.bound_hwnd)
        self.runner: Optional[LocalStepRunner] = None
        factory = listener_factory or (lambda cb: DoubleEscEmergencyListener(cb))
        self.listener = factory(self._on_emergency_stop)

    def _next_request_id(self, step_name: str) -> str:
        self._req_counter += 1
        return f"act{self._req_counter}_{step_name}_{uuid.uuid4().hex[:6]}"

    def _on_emergency_stop(self, reason: str) -> None:
        t_now = _now_ms()
        # Synchronized strictly under hub._cond with the final send gate (never blocks on send_left_click!)
        def _mark() -> None:
            if self.estop_requested_ms is None:
                self.estop_requested_ms = t_now
                self.estop_reason = reason or "double_esc"
            self.stop_ev.set()
            if self.in_flight_send:
                self.in_flight_at_estop = True
            else:
                if self.frozen_ms is None:
                    self.frozen_ms = _now_ms()

        self.hub.with_state_lock(_mark)
        if self.runner is not None:
            self.runner.cancel_and_freeze(self.task_id, self.revision, reason or "double_esc")
        self.hub.trigger_emergency_stop(reason or "double_esc")
        self._stop_all_pollers(join=False)

    def _stop_poller(self, request_id: str, *, outcome: str = "", join: bool = True) -> None:
        with self._poller_lock:
            poller = self._active_pollers.pop(request_id, None)
        if poller is not None:
            if join:
                poller.stop(timeout_s=1.5)
            else:
                poller.done_ev.set()

    def _stop_all_pollers(self, *, join: bool = True) -> None:
        with self._poller_lock:
            pollers = list(self._active_pollers.values())
            self._active_pollers.clear()
        for p in pollers:
            if join:
                p.stop(timeout_s=1.5)
            else:
                p.done_ev.set()

    def _verify_live_geometry_and_occlusion(
        self,
        *,
        auth_rect: Tuple[int, int, int, int],
        auth_size: Tuple[int, int],
        auth_dpi: int,
        point_px: Tuple[int, int],
        auth_bounds: Dict[str, float],
    ) -> Tuple[bool, str, Tuple[int, int, int, int], int, Tuple[int, int]]:
        """
        Single authoritative pre-send verification returning `(ok, reason, live_rect, live_dpi, checked_screen_xy)`.
        Never recomputes another click coordinate after this returns!
        """
        checked_xy = client_point_to_screen(auth_rect, point_px[0], point_px[1])
        if not self.system.is_window(self.bound_hwnd):
            return False, "not_sent:window_destroyed", (0, 0, 0, 0), 0, checked_xy
        if not self.system.is_window_visible(self.bound_hwnd):
            return False, "not_sent:window_hidden", (0, 0, 0, 0), 0, checked_xy
        if self.system.is_iconic(self.bound_hwnd):
            return False, "not_sent:window_minimized", (0, 0, 0, 0), 0, checked_xy
        live_pid = int(self.system.get_window_pid(self.bound_hwnd))
        if live_pid != self.bound_pid:
            return False, f"not_sent:pid_changed:{live_pid}!={self.bound_pid}", (0, 0, 0, 0), 0, checked_xy
        live_fg = int(self.system.get_foreground_hwnd())
        if live_fg != self.bound_hwnd:
            return False, f"not_sent:focus_lost:{hex(live_fg)}!={hex(self.bound_hwnd)}", (0, 0, 0, 0), 0, checked_xy
        live_rect = tuple(int(v) for v in self.system.get_client_rect_screen(self.bound_hwnd))
        if live_rect != auth_rect:
            return False, f"not_sent:client_rect_changed:{list(auth_rect)}->{list(live_rect)}", live_rect, 0, checked_xy
        live_size = (live_rect[2] - live_rect[0], live_rect[3] - live_rect[1])
        if live_size != auth_size:
            return False, f"not_sent:client_size_changed:{list(auth_size)}->{list(live_size)}", live_rect, 0, checked_xy
        live_dpi = int(self.system.get_window_dpi(self.bound_hwnd))
        if live_dpi != auth_dpi:
            return False, f"not_sent:dpi_changed:{auth_dpi}->{live_dpi}", live_rect, live_dpi, checked_xy

        occ, occ_detail = self.system.check_target_point_occlusion(
            self.bound_hwnd,
            auth_rect,
            point_px,
            auth_bounds,
            auth_size[0],
            auth_size[1],
        )
        if occ:
            return False, f"not_sent:target_point_occluded:{occ_detail}", live_rect, live_dpi, checked_xy

        return True, "", live_rect, live_dpi, checked_xy

    def _dispatch(self, req: LocalActionRequest) -> Tuple[bool, str]:
        # Make sure no previous poller is still active before issuing the next click!
        self._stop_all_pollers(join=True)

        # Read screenshot's bound geometry recorded when the authoritative observation was published
        raw_rect = req.meta.get("bound_client_rect_screen")
        raw_dpi = req.meta.get("bound_dpi")
        if not isinstance(raw_rect, (list, tuple)) or len(raw_rect) != 4 or raw_dpi is None:
            self.rejected_before_send.append({"step": req.step_name, "reason": "not_sent:missing_bound_geometry"})
            return False, "not_sent:missing_bound_geometry"
        auth_rect = (int(raw_rect[0]), int(raw_rect[1]), int(raw_rect[2]), int(raw_rect[3]))
        auth_size = (auth_rect[2] - auth_rect[0], auth_rect[3] - auth_rect[1])
        auth_dpi = int(raw_dpi)
        auth_bounds = req.meta.get("authoritative_target_bounds")
        if not isinstance(auth_bounds, dict):
            auth_bounds = req.target_bounds_norm or {}

        # Step A: Check live Win32 invariants + exact target-point occlusion on `auth_rect` -> ONE `checked_screen_xy`
        ok_geo, geo_err, live_rect, live_dpi, checked_xy = self._verify_live_geometry_and_occlusion(
            auth_rect=auth_rect,
            auth_size=auth_size,
            auth_dpi=auth_dpi,
            point_px=req.point_px,
            auth_bounds=auth_bounds,
        )
        if not ok_geo:
            self.rejected_before_send.append({"step": req.step_name, "reason": geo_err, "checked_screen_xy": list(checked_xy)})
            return False, geo_err

        # Step B: Final atomic estop/cancel gate under `hub._cond` immediately before entering `send_left_click`!
        def _enter_send() -> Tuple[Optional[str], float]:
            if self.stop_ev.is_set() or self.estop_requested_ms is not None:
                return "not_sent:emergency_stop_before_send", 0.0
            abort = self.hub._abort_status_locked(self.task_id, self.revision, self.window_id)
            if abort is not None:
                return f"not_sent:hub_aborted_before_send:{abort.value}", 0.0
            self.in_flight_send = True
            return None, _now_ms()

        gate_err, send_start_ms = self.hub.with_state_lock(_enter_send)
        if gate_err is not None:
            self.rejected_before_send.append({"step": req.step_name, "reason": gate_err, "checked_screen_xy": list(checked_xy)})
            return False, gate_err

        # Step C: Invoke `system.send_left_click` with the EXACT SAME `checked_xy` (NO recomputation!)
        send_ok = False
        send_err = ""
        in_flight_estop_hit = False
        try:
            self.system_send_calls += 1
            send_ok, send_err = self.system.send_left_click(checked_xy[0], checked_xy[1])
        except Exception as exc:
            send_ok = False
            send_err = f"send_exception:{type(exc).__name__}:{exc}"
        finally:
            send_ack_ms = _now_ms()

            def _exit_send() -> None:
                nonlocal in_flight_estop_hit
                self.in_flight_send = False
                in_flight_estop_hit = bool(self.in_flight_at_estop)
                if in_flight_estop_hit and self.frozen_ms is None:
                    self.frozen_ms = send_ack_ms

            self.hub.with_state_lock(_exit_send)

        self.send_audit.append(
            SendAuditEvent(
                step_name=req.step_name,
                target_query=req.target_query,
                request_id=str(req.meta.get("capture_request_id", "")),
                point_norm=dict(req.point_norm),
                point_px=list(req.point_px),
                checked_screen_xy=list(checked_xy),
                sent_screen_xy=list(checked_xy),
                bound_client_rect=list(auth_rect),
                live_client_rect=list(live_rect),
                bound_dpi=auth_dpi,
                live_dpi=live_dpi,
                send_start_ms=round(send_start_ms, 3),
                send_ack_ms=round(send_ack_ms, 3),
                ok=bool(send_ok),
                err=send_err,
                in_flight_at_estop=in_flight_estop_hit,
            )
        )

        # Start scoped continuous on-demand read-only frame poller ONLY after a confirmed receipt (3/3)!
        if send_ok and not self.stop_ev.is_set() and not in_flight_estop_hit:
            rid = str(req.meta.get("capture_request_id", ""))
            wait_ms = float(req.meta.get("wait_timeout_ms", 2000.0))
            if rid:
                poller = _ActionPoller(
                    observer=self.observer,
                    hub=self.hub,
                    task_id=self.task_id,
                    revision=self.revision,
                    window_id=self.window_id,
                    request_id=rid,
                    deadline_ms=_now_ms() + max(100.0, wait_ms + 50.0),
                    stop_ev=self.stop_ev,
                    poll_interval_ms=self.poll_interval_ms,
                    save_dir=self.save_dir,
                    on_capture=lambda r_id, cap, obs: self.capture_log.append(
                        {
                            "request_id": r_id,
                            "ts_ms": round(_now_ms(), 3),
                            "frame_id": getattr(obs, "frame_id", ""),
                            "is_loading": bool(obs.effective_is_loading) if obs else None,
                            "order": list(obs.effective_order) if obs else [],
                        }
                    ),
                )
                with self._poller_lock:
                    self._active_pollers[rid] = poller
                poller.start()

        return send_ok, send_err

    def _on_wait_done(self, request_id: str, outcome: str) -> None:
        self._stop_poller(request_id, outcome=outcome, join=True)

    def run_two_step(
        self,
        *,
        initial_obs: ObservationRecord,
        target_draft: str,
        wait_timeout_ms: float = 2000.0,
    ) -> ChainResult:
        """Execute the shared 2-step `refresh_list -> select_draft` pipeline."""
        self.listener.start()
        if self.require_listener_running and not self.listener.is_running:
            return ChainResult(
                ok=False,
                status="aborted",
                task_id=self.task_id,
                revision=self.revision,
                reason=f"estop_listener_unavailable:{self.listener.start_error or 'not_alive'}",
            )

        try:
            executor = LocalStepExecutor(
                self.hub,
                self._dispatch,
                focus_checker=lambda wid: wid == self.window_id and int(self.system.get_foreground_hwnd()) == self.bound_hwnd,
                is_cancelled=lambda tid, rev: self.stop_ev.is_set(),
                bound_pid=self.bound_pid,
                bound_hwnd=self.bound_hwnd,
            )
            self.runner = LocalStepRunner(
                self.hub,
                executor,
                request_id_provider=self._next_request_id,
                on_action_wait_finished=self._on_wait_done,
            )
            res = self.runner.run_chain(
                task_id=self.task_id,
                revision=self.revision,
                window_id=self.window_id,
                steps=[
                    StepSpec("refresh_list", "刷新列表", wait_timeout_ms=wait_timeout_ms),
                    StepSpec("select_draft", target_draft, wait_timeout_ms=wait_timeout_ms),
                ],
                initial_obs=initial_obs,
            )
            return res
        finally:
            self._stop_all_pollers(join=True)
            self.listener.stop()

    def audit_summary(self) -> Dict[str, Any]:
        estop_ms = self.estop_requested_ms
        post_estop_sends = (
            sum(1 for e in self.send_audit if e.send_start_ms > estop_ms)
            if estop_ms is not None
            else 0
        )
        return {
            "system_send_calls": self.system_send_calls,
            "post_estop_send_calls": post_estop_sends,
            "estop_requested_ms": round(estop_ms, 3) if estop_ms is not None else None,
            "frozen_ms": round(self.frozen_ms, 3) if self.frozen_ms is not None else None,
            "estop_reason": self.estop_reason,
            "in_flight_at_estop": self.in_flight_at_estop,
            "rejected_before_send": self.rejected_before_send,
            "send_audit": [e.__dict__ for e in self.send_audit],
            "capture_count": len(self.capture_log),
            "capture_log": self.capture_log,
        }
