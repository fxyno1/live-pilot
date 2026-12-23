"""
Deterministic Race Harness & Synthetic Window Observer (Phase 0B.1 hardened):
- Event-watermark scoped goal evaluation (prevents cross-task & zero-action evidence pollution)
- Two-phase serialized action dispatch (on_action_request -> commit_action) so barriers before check,
  between check & commit, and mid-commit (in-flight) are deterministically testable
- Reports is_active() accurately so Stop() hangs keep desktop locked and block local_reset_fault()
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..backend import (
    BackendCapability,
    ExecutionBackend,
    GroundingProvider,
    HostEventCallbacks,
    WindowObserver,
    WindowSnapshot,
)


class SyntheticWindowObserver(WindowObserver):
    """In-process deterministic window state + event-watermark-scoped independent goal evaluator."""

    def __init__(self, app_name: str = "PilotTest.exe", window_id: str = "hwnd_pilot_1") -> None:
        self._lock = threading.RLock()
        self.app_name = app_name
        self.window_id = window_id
        self.title = "PilotTest - Synthetic"
        self.is_foreground = True
        self.obs_seq = 1
        self.order: List[str] = ["草稿 A", "草稿 B", "草稿 C", "草稿 D", "草稿 E"]
        self.shuffle_count = 0
        self.selected: Optional[str] = None
        self.preview_open = False
        self.canvas_hits: List[str] = []
        self.events: List[Dict[str, Any]] = []
        self._seq = 0

    def _bump_obs(self) -> str:
        self.obs_seq += 1
        return f"obs_{self.obs_seq}"

    def _record(self, kind: str, data: Dict[str, Any]) -> None:
        self._seq += 1
        self.events.append({"seq": self._seq, "kind": kind, "data": dict(data)})

    def apply_refresh(self, new_order: Optional[List[str]] = None) -> str:
        with self._lock:
            self.shuffle_count += 1
            if new_order:
                self.order = list(new_order)
            else:
                self.order = self.order[1:] + self.order[:1]
            self.selected = None
            self.preview_open = False
            self._record("list_refreshed", {"shuffle_count": self.shuffle_count, "order": list(self.order)})
            return self._bump_obs()

    def apply_select_draft(self, name: str) -> str:
        with self._lock:
            self.selected = name
            self._record("draft_selected", {"name": name})
            return self._bump_obs()

    def apply_open_preview(self) -> str:
        with self._lock:
            self.preview_open = True
            self._record("preview_opened", {"selected": self.selected})
            return self._bump_obs()

    def apply_canvas_hit(self, label: str) -> str:
        with self._lock:
            self.canvas_hits.append(label)
            self._record("canvas_hit", {"label": label})
            return self._bump_obs()

    def switch_foreground(self, app_name: str, window_id: str, is_foreground: bool = True) -> str:
        with self._lock:
            self.app_name = app_name
            self.window_id = window_id
            self.is_foreground = is_foreground
            self._record("focus_changed", {"app_name": app_name, "window_id": window_id})
            return self._bump_obs()

    def mutate_target_externally(self) -> str:
        """Simulate the UI changing between approval prompt and approval grant."""
        with self._lock:
            self._record("external_ui_mutation", {})
            return self._bump_obs()

    def get_snapshot(self) -> WindowSnapshot:
        with self._lock:
            return WindowSnapshot(
                window_id=self.window_id,
                app_name=self.app_name,
                title=self.title,
                observation_id=f"obs_{self.obs_seq}",
                is_foreground=self.is_foreground,
                latest_event_seq=self._seq,
                state={
                    "order": list(self.order),
                    "shuffle_count": self.shuffle_count,
                    "selected": self.selected,
                    "preview_open": self.preview_open,
                    "canvas_hits": list(self.canvas_hits),
                },
                events=list(self.events),
            )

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
        # CRITICAL: Only inspect events occurring strictly AFTER since_event_seq for this task/revision!
        evs = [e for e in snapshot.events if int(e.get("seq", 0)) > since_event_seq]
        allow_preexisting = bool(goal_spec.get("allow_preexisting_state", False))
        unfinished: List[str] = []
        notes: List[str] = []
        sem_wrong = 0

        if mode == "canvas_only":
            target = goal_spec.get("canvas_hit")
            hit_evs = [e for e in evs if e["kind"] == "canvas_hit"]
            sem_wrong = sum(1 for e in hit_evs if e["data"].get("label") != target)
            if not hit_evs or hit_evs[-1]["data"].get("label") != target:
                unfinished.append(f"missing_canvas_hit:{target}")
            achieved = len(unfinished) == 0 and sem_wrong == 0
            return achieved, unfinished, sem_wrong, notes

        target_draft = goal_spec.get("selected")
        want_preview = bool(goal_spec.get("preview_open", False))
        need_refresh = bool(goal_spec.get("require_refresh", False))

        ref_evs = [e for e in evs if e["kind"] == "list_refreshed"]
        sel_evs = [e for e in evs if e["kind"] == "draft_selected"]
        prev_evs = [e for e in evs if e["kind"] == "preview_opened"]

        if need_refresh:
            if not ref_evs:
                unfinished.append("refresh_required_before_select")
            else:
                first_ref_seq = ref_evs[0]["seq"]
                sels_after = [e for e in sel_evs if e["seq"] > first_ref_seq]
                if not sels_after:
                    unfinished.append("selection_did_not_occur_after_refresh")
                else:
                    sem_wrong = sum(1 for e in sels_after if e["data"].get("name") != target_draft)
        else:
            sem_wrong = sum(1 for e in sel_evs if e["data"].get("name") != target_draft)
            if not allow_preexisting and not any(e["data"].get("name") == target_draft for e in sel_evs):
                unfinished.append(f"no_selection_action_in_current_task:{target_draft}")

        if st.get("selected") != target_draft:
            unfinished.append(f"expected_selected:{target_draft},actual:{st.get('selected')}")

        if want_preview:
            if not st.get("preview_open"):
                unfinished.append("preview_not_opened")
            elif not prev_evs or prev_evs[-1]["data"].get("selected") != target_draft:
                unfinished.append("preview_opened_with_wrong_selection")
        else:
            if prev_evs or st.get("preview_open"):
                unfinished.append("forbidden_preview_was_opened")

        achieved = len(unfinished) == 0
        return achieved, unfinished, sem_wrong, notes


class RaceHarnessBackend(ExecutionBackend):
    """Level 3 deterministic test double with programmable barriers, delays, out-of-order events, and Stop() hangs."""

    def __init__(self, observer: SyntheticWindowObserver) -> None:
        self.observer = observer
        self.callbacks: Optional[HostEventCallbacks] = None
        self.active_task_id: Optional[str] = None
        self.active_revision: int = 0
        self.executed_os_actions: List[Dict[str, Any]] = []
        self.blocked_actions: List[Dict[str, Any]] = []
        self.approval_resolutions: List[Tuple[str, bool]] = []
        self.interrupts_received: List[Tuple[int, str]] = []
        self.held_keys: List[str] = []
        self.hang_on_stop: bool = False
        self.stop_delay_sec: float = 0.0
        self.in_flight_hook: Optional[Callable[[], None]] = None

    @property
    def capability(self) -> BackendCapability:
        return BackendCapability(
            level=3,
            name="deterministic-race-harness",
            supports_interrupt=True,
            supports_approval_hook=True,
            supports_pre_input_version_check=True,
            supports_grounding_override=True,
            supports_action_chunking=True,
        )

    def is_active(self) -> bool:
        return self.active_task_id is not None

    def start_task(
        self,
        task_id: str,
        revision: int,
        goal: str,
        allowed_apps: List[str],
        policy: str,
        callbacks: HostEventCallbacks,
        grounding_provider: Optional[GroundingProvider] = None,
    ) -> None:
        self.active_task_id = task_id
        self.active_revision = revision
        self.callbacks = callbacks

    def update_task(self, task_id: str, revision: int, goal: str, constraints: Optional[List[str]] = None) -> None:
        self.active_revision = revision

    def pause_task(self, task_id: str, revision: int, reason: str) -> None:
        self.active_revision = revision

    def resume_task(
        self,
        task_id: str,
        revision: int,
        goal: Optional[str] = None,
        constraints: Optional[List[str]] = None,
        resume_context: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.active_revision = revision

    def interrupt(self, task_id: str, revision: int, reason: str) -> None:
        self.interrupts_received.append((revision, reason))

    def resolve_approval(self, request_id: str, allow: bool) -> None:
        self.approval_resolutions.append((request_id, allow))

    def stop_task(self, task_id: str, timeout_sec: float = 3.0) -> bool:
        if self.stop_delay_sec > 0:
            time.sleep(min(self.stop_delay_sec, timeout_sec))
        if self.hang_on_stop:
            return False
        self.active_task_id = None
        return True

    def press_own_key(self, key: str) -> None:
        if key not in self.held_keys:
            self.held_keys.append(key)

    def release_own_inputs(self) -> List[str]:
        released = list(self.held_keys)
        self.held_keys.clear()
        return released

    # --- Programmable race injection helpers ---
    def inject_approval_request(
        self,
        task_id: str,
        revision: int,
        request_id: str,
        call_id: str,
        action: str,
        target: Dict[str, Any],
        observation_id: Optional[str] = None,
    ) -> None:
        assert self.callbacks is not None
        snap = self.observer.get_snapshot()
        self.callbacks.on_approval_request(
            {
                "task_id": task_id,
                "revision": revision,
                "request_id": request_id,
                "call_id": call_id,
                "window_id": snap.window_id,
                "observation_id": observation_id if observation_id is not None else snap.observation_id,
                "action": action,
                "target": target,
            }
        )

    def inject_action(
        self,
        task_id: str,
        revision: int,
        call_id: str,
        action: str,
        target: Dict[str, Any],
        observation_id: Optional[str] = None,
        window_id: Optional[str] = None,
        ui_effect: Optional[str] = None,
        ui_arg: Optional[str] = None,
        pixel_changed: bool = True,
        drop_tool_result: bool = False,
        grounding_timeout: bool = False,
    ) -> Dict[str, Any]:
        """Inject a backend action through the two-phase serialized gate (pre-check -> atomic commit)."""
        assert self.callbacks is not None

        if grounding_timeout:
            self.callbacks.on_tool_result(
                {
                    "task_id": task_id,
                    "revision": revision,
                    "call_id": call_id,
                    "action": action,
                    "target": target,
                    "executed": False,
                    "ok": False,
                    "pixel_changed": False,
                    "timed_out": True,
                    "error": "grounding failed: context deadline exceeded",
                }
            )
            return {"allow": False, "reason": "grounding_timeout"}

        snap = self.observer.get_snapshot()
        eff_obs_id = snap.observation_id if observation_id is None else observation_id
        eff_win_id = snap.window_id if window_id is None else window_id

        # Phase 1: Pre-check & PENDING reservation
        gate = self.callbacks.on_action_request(
            {
                "task_id": task_id,
                "revision": revision,
                "call_id": call_id,
                "action": action,
                "target": target,
                "window_id": eff_win_id,
                "observation_id": eff_obs_id,
            }
        )
        if not gate.get("allow"):
            self.blocked_actions.append({"call_id": call_id, "revision": revision, "reason": gate.get("reason")})
            return gate

        # Phase 2: Atomic serialized commit (re-verifies revision, state, and window right before OS execution!)
        def _apply_os_effect() -> None:
            if self.in_flight_hook is not None:
                self.in_flight_hook()
            self.executed_os_actions.append(
                {"call_id": call_id, "revision": revision, "action": action, "target": target}
            )
            if ui_effect == "refresh":
                self.observer.apply_refresh()
            elif ui_effect == "select" and ui_arg:
                self.observer.apply_select_draft(ui_arg)
            elif ui_effect == "open_preview":
                self.observer.apply_open_preview()
            elif ui_effect == "canvas_hit" and ui_arg:
                self.observer.apply_canvas_hit(ui_arg)

        assert self.callbacks.commit_action is not None
        commit_res = self.callbacks.commit_action(task_id, revision, call_id, _apply_os_effect)
        if not commit_res.get("committed"):
            self.blocked_actions.append(
                {"call_id": call_id, "revision": revision, "reason": commit_res.get("reason")}
            )
            return {"allow": False, "reason": commit_res.get("reason")}

        if not drop_tool_result:
            self.callbacks.on_tool_result(
                {
                    "task_id": task_id,
                    "revision": revision,
                    "call_id": call_id,
                    "action": action,
                    "target": target,
                    "executed": True,
                    "ok": True,
                    "pixel_changed": pixel_changed,
                }
            )
        return gate

    def inject_done(self, task_id: str, revision: int, summary: str = "done") -> None:
        assert self.callbacks is not None
        self.callbacks.on_backend_done(task_id, revision, summary)
