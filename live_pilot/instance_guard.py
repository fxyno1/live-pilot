"""
Unified single-instance desktop control guard and test-isolation registry for Live Pilot v0.6.8.

Solves concurrent user-session vs test-harness interference:
- Single Windows named mutex (`Local\\LivePilot_DesktopControl_v1`) with explicit `SetLastError(0)`.
- Runtime lockfile (`~/.live_pilot/runtime/instance.lock`) storing `{pid, session_id, instance_mode,
  started_at, heartbeat_ts, voice_active, active_turn}` with stale-PID liveness verification.
- `check_live_pilot_conflict()` lets automated desktop tests detect an active user Live Pilot
  instance, active voice capture, or active turn BEFORE creating UI or launching browsers.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_DESKTOP_MUTEX_NAME = "Local\\LivePilot_DesktopControl_v1"
DEFAULT_RUNTIME_DIR = Path.home() / ".live_pilot" / "runtime"
DEFAULT_LOCK_FILE = DEFAULT_RUNTIME_DIR / "instance.lock"

_ERROR_ALREADY_EXISTS = 183
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259

_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None


def is_pid_alive(pid: int) -> bool:
    """Return True if `pid` corresponds to a currently running OS process."""
    p = int(pid or 0)
    if p <= 0:
        return False
    if p == os.getpid():
        return True
    if _kernel32 is not None:
        try:
            _kernel32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
            _kernel32.OpenProcess.restype = ctypes.c_void_p
            _kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.wintypes.DWORD)]
            _kernel32.GetExitCodeProcess.restype = ctypes.wintypes.BOOL
            _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            h = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, p)
            if not h:
                # Access denied (e.g. elevated process) still means process exists!
                err = int(_kernel32.GetLastError() or 0)
                return err == 5  # ERROR_ACCESS_DENIED
            try:
                code = ctypes.wintypes.DWORD(0)
                if _kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return int(code.value) == _STILL_ACTIVE
                return False
            finally:
                _kernel32.CloseHandle(h)
        except Exception:
            pass
    try:
        os.kill(p, 0)
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class InstanceConflict:
    conflict: bool
    reason: str = ""
    active_pid: int = 0
    session_id: str = ""
    instance_mode: str = ""
    voice_active: bool = False
    active_turn: bool = False
    heartbeat_age_s: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "conflict": self.conflict,
            "reason": self.reason,
            "active_pid": self.active_pid,
            "session_id": self.session_id,
            "instance_mode": self.instance_mode,
            "voice_active": self.voice_active,
            "active_turn": self.active_turn,
            "heartbeat_age_s": round(self.heartbeat_age_s, 2),
        }


def read_runtime_lock(lock_path: Path = DEFAULT_LOCK_FILE) -> Optional[Dict[str, Any]]:
    try:
        if not lock_path.is_file():
            return None
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _probe_named_mutex_exists(mutex_name: str = DEFAULT_DESKTOP_MUTEX_NAME) -> bool:
    if _kernel32 is None or not mutex_name:
        return False
    try:
        _kernel32.SetLastError.argtypes = [ctypes.wintypes.DWORD]
        _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
        _kernel32.CreateMutexW.restype = ctypes.c_void_p
        _kernel32.GetLastError.restype = ctypes.wintypes.DWORD
        _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        _kernel32.SetLastError(0)
        h = _kernel32.CreateMutexW(None, False, mutex_name)
        if not h:
            return False
        err = int(_kernel32.GetLastError() or 0)
        _kernel32.CloseHandle(h)
        return err == _ERROR_ALREADY_EXISTS
    except Exception:
        return False


def check_live_pilot_conflict(
    *,
    lock_path: Path = DEFAULT_LOCK_FILE,
    mutex_name: str = DEFAULT_DESKTOP_MUTEX_NAME,
    max_heartbeat_stale_s: float = 90.0,
    ignore_self_pid: bool = True,
    probe_mutex: bool = True,
) -> InstanceConflict:
    """Detect whether an active Live Pilot desktop instance, voice session, or turn is running."""
    now = time.time()
    rec = read_runtime_lock(lock_path)
    if rec is not None:
        pid = int(rec.get("pid") or 0)
        mode = str(rec.get("instance_mode") or "desktop")
        sid = str(rec.get("session_id") or "")
        hb = float(rec.get("heartbeat_ts") or rec.get("started_at") or 0.0)
        age = max(0.0, now - hb) if hb > 0 else 9999.0
        voice_active = bool(rec.get("voice_active", False))
        active_turn = bool(rec.get("active_turn", False))
        same_self = ignore_self_pid and pid == os.getpid()
        if not same_self and pid > 0 and is_pid_alive(pid) and age <= max_heartbeat_stale_s:
            if voice_active:
                why = "active_voice_task_running"
            elif active_turn:
                why = "active_user_turn_running"
            else:
                why = "live_pilot_instance_running"
            return InstanceConflict(
                conflict=True,
                reason=why,
                active_pid=pid,
                session_id=sid,
                instance_mode=mode,
                voice_active=voice_active,
                active_turn=active_turn,
                heartbeat_age_s=age,
            )
    if probe_mutex and _probe_named_mutex_exists(mutex_name):
        return InstanceConflict(
            conflict=True,
            reason=f"desktop_mutex_held:{mutex_name}",
            active_pid=0,
            instance_mode="desktop",
        )
    return InstanceConflict(conflict=False)


class DesktopInstanceGuard:
    """Manages unified desktop mutex + runtime lockfile heartbeat for a Live Pilot instance."""

    def __init__(
        self,
        *,
        session_id: str = "",
        instance_mode: str = "desktop",
        mutex_name: str = DEFAULT_DESKTOP_MUTEX_NAME,
        lock_path: Path = DEFAULT_LOCK_FILE,
    ) -> None:
        self.session_id = str(session_id or "")
        self.instance_mode = str(instance_mode or "desktop")
        self.mutex_name = str(mutex_name or DEFAULT_DESKTOP_MUTEX_NAME)
        self.lock_path = Path(lock_path)
        self._handle: Any = None
        self._lock = threading.Lock()
        self.acquired = False
        self._started_at = 0.0
        self._voice_active = False
        self._active_turn = False

    def acquire(self) -> Tuple[bool, str]:
        if self.instance_mode == "isolated_test":
            self.acquired = True
            return True, ""
        with self._lock:
            if self.acquired:
                return True, ""
            if _kernel32 is not None:
                _kernel32.SetLastError.argtypes = [ctypes.wintypes.DWORD]
                _kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.wintypes.BOOL, ctypes.wintypes.LPCWSTR]
                _kernel32.CreateMutexW.restype = ctypes.c_void_p
                _kernel32.GetLastError.restype = ctypes.wintypes.DWORD
                _kernel32.SetLastError(0)
                h = _kernel32.CreateMutexW(None, False, self.mutex_name)
                if not h:
                    return False, "create_mutex_failed"
                err = int(_kernel32.GetLastError() or 0)
                if err == _ERROR_ALREADY_EXISTS:
                    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                    _kernel32.CloseHandle(h)
                    return False, f"another_instance_running:{self.mutex_name}"
                self._handle = h
            self._started_at = time.time()
            self.acquired = True
            self._write_lock_locked()
            return True, ""

    def update_state(
        self,
        *,
        session_id: Optional[str] = None,
        voice_active: Optional[bool] = None,
        active_turn: Optional[bool] = None,
    ) -> None:
        if self.instance_mode == "isolated_test":
            return
        with self._lock:
            if not self.acquired:
                return
            if session_id is not None:
                self.session_id = str(session_id)
            if voice_active is not None:
                self._voice_active = bool(voice_active)
            if active_turn is not None:
                self._active_turn = bool(active_turn)
            self._write_lock_locked()

    def _write_lock_locked(self) -> None:
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "pid": os.getpid(),
                "session_id": self.session_id,
                "instance_mode": self.instance_mode,
                "started_at": self._started_at or time.time(),
                "heartbeat_ts": time.time(),
                "voice_active": self._voice_active,
                "active_turn": self._active_turn,
            }
            tmp = self.lock_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.lock_path)
        except Exception:
            pass

    def release(self) -> None:
        with self._lock:
            was_acquired = self.acquired
            self.acquired = False
            if self._handle is not None and _kernel32 is not None:
                try:
                    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
                    _kernel32.CloseHandle(self._handle)
                except Exception:
                    pass
            self._handle = None
            if was_acquired and self.instance_mode != "isolated_test":
                try:
                    cur = read_runtime_lock(self.lock_path)
                    if cur is None or int(cur.get("pid") or 0) == os.getpid():
                        self.lock_path.unlink(missing_ok=True)
                except Exception:
                    pass
