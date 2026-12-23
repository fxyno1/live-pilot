"""
Phase 0C Local Software Emergency Stop Listener (Double-Esc):
- Monitors VK_ESCAPE edge transitions via Win32 GetAsyncKeyState (no system-wide DLL injection needed)
- Triggers host.local_emergency_stop("double_esc") when Esc is pressed twice within window_ms (default 450ms)
- Supports deterministic unit-test injection via record_escape_press(ts_ms)
"""

from __future__ import annotations

import ctypes
import threading
import time
from typing import Callable, Optional

_VK_ESCAPE = 0x1B


class DoubleEscEmergencyListener:
    """Detects double Esc presses within `window_ms` and triggers a local emergency stop callback."""

    def __init__(
        self,
        on_emergency_stop: Callable[[str], None],
        window_ms: float = 450.0,
        poll_interval_sec: float = 0.02,
    ) -> None:
        self.on_emergency_stop = on_emergency_stop
        self.window_ms = window_ms
        self.poll_interval_sec = poll_interval_sec
        self._last_esc_ms: Optional[float] = None
        self._lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.trigger_count = 0
        self.last_trigger_ms: Optional[float] = None
        self.start_error: str = ""

    @property
    def is_running(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive() and not self._stop_ev.is_set())

    def record_escape_press(self, now_ms: Optional[float] = None) -> bool:
        """Record a rising-edge Esc keypress; returns True and invokes callback if double-Esc matched."""
        ts = time.perf_counter() * 1000.0 if now_ms is None else now_ms
        triggered = False
        with self._lock:
            if self._last_esc_ms is not None and (ts - self._last_esc_ms) <= self.window_ms:
                self._last_esc_ms = None
                self.trigger_count += 1
                self.last_trigger_ms = ts
                triggered = True
            else:
                self._last_esc_ms = ts
        if triggered:
            self.on_emergency_stop("double_esc")
        return triggered

    def start(self) -> None:
        if self._thread is not None:
            return
        if not hasattr(ctypes, "windll"):
            self.start_error = "win32_windll_unavailable"
            return
        try:
            _ = ctypes.windll.user32.GetAsyncKeyState
        except Exception as exc:
            self.start_error = f"getasynckeystate_unavailable:{exc}"
            return
        self.start_error = ""
        self._stop_ev.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_ev.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _poll_loop(self) -> None:
        user32 = ctypes.windll.user32
        was_down = False
        while not self._stop_ev.is_set():
            is_down = bool(user32.GetAsyncKeyState(_VK_ESCAPE) & 0x8000)
            if is_down and not was_down:
                self.record_escape_press()
            was_down = is_down
            time.sleep(self.poll_interval_sec)
