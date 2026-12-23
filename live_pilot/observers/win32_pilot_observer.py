"""Real Windows WindowObserver + PilotTest HTTP ground-truth evaluator for Phase 0C."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import threading
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..backend import WindowObserver, WindowSnapshot

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def get_foreground_window_info() -> Dict[str, Any]:
    """Inspect real Windows foreground HWND, title, PID, and executable basename."""
    if _user32 is None or _kernel32 is None:
        return {"window_id": "", "app_name": "", "title": "", "pid": 0, "is_foreground": False}

    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return {"window_id": "", "app_name": "", "title": "", "pid": 0, "is_foreground": False}

    # Window title
    length = _user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    title = buf.value

    # Process ID & executable basename
    pid = ctypes.wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    app_name = ""
    if pid.value:
        hproc = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if hproc:
            try:
                pbuf = ctypes.create_unicode_buffer(1024)
                psize = ctypes.wintypes.DWORD(1024)
                if _kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(psize)):
                    app_name = Path(pbuf.value).name
            finally:
                _kernel32.CloseHandle(hproc)

    return {
        "window_id": f"hwnd_{int(hwnd):x}",
        "app_name": app_name,
        "title": title,
        "pid": int(pid.value),
        "is_foreground": True,
    }


def find_window_by_title(title_substr: str, exclude_substr: str = "Live Pilot ·") -> str:
    """Find a visible top-level Win32 window matching title_substr (excluding our own host UI)."""
    if _user32 is None or not title_substr:
        return ""
    found: List[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def _cb(hwnd: int, _lparam: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value
        if title_substr in title and (not exclude_substr or exclude_substr not in title):
            found.append(int(hwnd))
            return False
        return True

    try:
        _user32.EnumWindows(_cb, 0)
    except Exception:
        return ""
    return f"hwnd_{found[0]:x}" if found else ""


class Win32PilotWindowObserver(WindowObserver):
    """
    Phase 0C real Windows WindowObserver:
    - Reads real foreground HWND / process basename / title via Win32 API (catches focus loss & same-app different-window!)
    - Queries the authorized PilotTest window's local /state endpoint for independent ground-truth evaluation
      (never exposes ground-truth answers to the model/executor).
    """

    def __init__(
        self,
        pilot_base_url: str = "http://127.0.0.1:18765",
        expected_title_substr: str = "PilotTest",
        http_timeout_sec: float = 1.5,
    ) -> None:
        self.pilot_base_url = pilot_base_url.rstrip("/")
        self.expected_title_substr = expected_title_substr
        self.http_timeout_sec = http_timeout_sec
        self._lock = threading.Lock()
        self._obs_seq = 0
        self._last_state_fingerprint = ""

    def _fetch_pilot_state(self) -> Dict[str, Any]:
        try:
            with urllib.request.urlopen(f"{self.pilot_base_url}/state", timeout=self.http_timeout_sec) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return {}

    def get_snapshot(self) -> WindowSnapshot:
        fg = get_foreground_window_info()
        pilot = self._fetch_pilot_state()
        raw_events = pilot.get("events") or []

        # Assign deterministic 1-based monotonic seq numbers from PilotTest event list length
        indexed_events: List[Dict[str, Any]] = []
        for idx, ev in enumerate(raw_events, start=1):
            item = dict(ev)
            item["seq"] = idx
            indexed_events.append(item)

        state_summary = {
            "mode": pilot.get("mode"),
            "order": pilot.get("order") or [],
            "shuffle_count": int(pilot.get("shuffle_count") or 0),
            "selected": pilot.get("selected"),
            "preview_open": bool(pilot.get("preview_open", False)),
            "canvas_hits": list(pilot.get("canvas_clicked") or []),
            "total_clicks": int(pilot.get("total_clicks") or 0),
            "wrong_clicks": int(pilot.get("wrong_clicks") or 0),
        }

        # Fingerprint ONLY the target PilotTest UI content (NOT transient focus on our own approval UI!)
        fp = json.dumps(
            {
                "len": len(indexed_events),
                "order": state_summary["order"],
                "selected": state_summary["selected"],
                "preview": state_summary["preview_open"],
                "shuf": state_summary["shuffle_count"],
                "canvas": state_summary["canvas_hits"],
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        with self._lock:
            if fp != self._last_state_fingerprint:
                self._obs_seq += 1
                self._last_state_fingerprint = fp
            obs_id = f"win_obs_{self._obs_seq}"

        # Mark is_foreground True only when a valid foreground window exists
        return WindowSnapshot(
            window_id=fg["window_id"],
            app_name=fg["app_name"],
            title=fg["title"],
            observation_id=obs_id,
            is_foreground=bool(fg["is_foreground"]),
            latest_event_seq=len(indexed_events),
            state=state_summary,
            events=indexed_events,
        )

    def find_target_window_id(self) -> str:
        """Locate the authorized PilotTest window HWND even if another window currently has focus."""
        return find_window_by_title(self.expected_title_substr, exclude_substr="Live Pilot ·")

    def focus_window(self, window_id: str = "") -> bool:
        """Restore foreground focus to the approved target window before releasing OS input."""
        target_wid = window_id
        if not target_wid or not target_wid.startswith("hwnd_"):
            target_wid = self.find_target_window_id()
        ok = False
        if _user32 is not None and target_wid.startswith("hwnd_"):
            try:
                hwnd = int(target_wid[5:], 16)
                if _user32.IsIconic(hwnd):
                    _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                else:
                    _user32.ShowWindow(hwnd, 5)  # SW_SHOW
                _user32.BringWindowToTop(hwnd)
                ok = bool(_user32.SetForegroundWindow(hwnd))
                if not ok:
                    ok = int(_user32.GetForegroundWindow()) == hwnd
            except Exception:
                ok = False
        if not ok:
            try:
                req = urllib.request.Request(
                    f"{self.pilot_base_url}/focus",
                    data=b"{}",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=self.http_timeout_sec):
                    ok = True
            except Exception:
                pass
        return ok

    def evaluate_goal(
        self,
        goal_spec: Dict[str, Any],
        snapshot: WindowSnapshot,
        since_event_seq: int = 0,
    ) -> Tuple[bool, List[str], int, List[str]]:
        if not goal_spec:
            return False, ["no_goal_spec_provided"], 0, ["cannot_verify_without_goal_spec"]

        mode = goal_spec.get("mode", "draft_list")
        st = snapshot.state
        evs = [e for e in snapshot.events if int(e.get("seq", 0)) > since_event_seq]
        allow_preexisting = bool(goal_spec.get("allow_preexisting_state", False))
        unfinished: List[str] = []
        notes: List[str] = []
        sem_wrong = 0

        if mode == "canvas_only":
            target = goal_spec.get("canvas_hit")
            hit_evs = [e for e in evs if e.get("kind") == "canvas_hit"]
            sem_wrong = sum(1 for e in hit_evs if e.get("data", {}).get("label") != target)
            if not hit_evs or hit_evs[-1].get("data", {}).get("label") != target:
                unfinished.append(f"missing_canvas_hit:{target}")
            return (len(unfinished) == 0 and sem_wrong == 0), unfinished, sem_wrong, notes

        target_draft = goal_spec.get("selected")
        want_preview = bool(goal_spec.get("preview_open", False))
        need_refresh = bool(goal_spec.get("require_refresh", False))

        ref_evs = [e for e in evs if e.get("kind") == "list_refreshed"]
        sel_evs = [e for e in evs if e.get("kind") == "draft_selected"]
        prev_evs = [e for e in evs if e.get("kind") == "preview_opened"]

        if need_refresh:
            if not ref_evs:
                unfinished.append("refresh_required_before_select")
            else:
                first_ref_seq = ref_evs[0]["seq"]
                sels_after = [e for e in sel_evs if e["seq"] > first_ref_seq]
                if not sels_after:
                    unfinished.append("selection_did_not_occur_after_refresh")
                else:
                    sem_wrong = sum(1 for e in sels_after if e.get("data", {}).get("name") != target_draft)
        else:
            sem_wrong = sum(1 for e in sel_evs if e.get("data", {}).get("name") != target_draft)
            if not allow_preexisting and not any(e.get("data", {}).get("name") == target_draft for e in sel_evs):
                unfinished.append(f"no_selection_action_in_current_task:{target_draft}")

        if st.get("selected") != target_draft:
            unfinished.append(f"expected_selected:{target_draft},actual:{st.get('selected')}")

        if want_preview:
            if not st.get("preview_open"):
                unfinished.append("preview_not_opened")
            elif not prev_evs or prev_evs[-1].get("data", {}).get("selected") != target_draft:
                unfinished.append("preview_opened_with_wrong_selection")
        else:
            if prev_evs or st.get("preview_open"):
                unfinished.append("forbidden_preview_was_opened")

        return len(unfinished) == 0, unfinished, sem_wrong, notes
