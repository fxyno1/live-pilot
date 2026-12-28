"""
Unified Single-Instance Live Pilot Host (Phase 0B.1 hardened):
- Desktop-wide Windows Named Mutex (blocks simultaneous desktop control even across different --profile names)
- Lock-free backend I/O: state & revision mutate under _lock; slow backend RPCs run outside _lock (no deadlock, instant emergency stop)
- Serialized two-phase action gate (PENDING -> COMMITTED -> APPLIED / ABORTED / UNKNOWN_IN_FLIGHT) + (task_id, revision, call_id) dedup
- Sticky local_resume_required lock (normal pause NEVER downgrades emergency_stop / user_takeover)
- Deferred goal sync when updating while PAUSED (pushes updated goal once upon valid resume)
- Unified terminal teardown across done / fatal_error / start_failed / cancel (never releases desktop without confirmed backend exit)
- Guarded local_reset_fault (only allowed in fault state AFTER backend is verified inactive)
- Per-task & per-revision event watermarks + stale goal_spec invalidation on goal update
- Per-caller request_id scoping, parameter-mismatch conflict detection, and task ownership enforcement
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .backend import (
    ExecutionBackend,
    GroundingProvider,
    HostEventCallbacks,
    WindowObserver,
    WindowSnapshot,
)
from .protocol import (
    ALLOWED_TRANSITIONS,
    LOCAL_ONLY_RESUME_REASONS,
    TERMINAL_STATES,
    ActionStage,
    ApprovalRequest,
    EvidenceReport,
    PauseReason,
    SideEffectRecord,
    TaskState,
)


def monotonic_ms() -> float:
    return time.perf_counter() * 1000.0


def _is_host_ui_title(title: str) -> bool:
    return "Live Pilot ·" in title or "本地审批与急停控制" in title


def _canonical_fingerprint(goal: str, allowed_apps: List[str], policy: str, goal_spec: Optional[Dict[str, Any]]) -> str:
    payload = {
        "goal": goal,
        "allowed_apps": sorted(a.lower() for a in allowed_apps),
        "policy": policy,
        "goal_spec": goal_spec or {},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class SingleInstanceError(RuntimeError):
    """Raised when another Live Pilot Host already holds the desktop control mutex."""


class SingleInstanceGuard:
    """
    Windows Named Mutex single-instance lock.
    Acquires a DESKTOP-WIDE mutex (independent of profile_name) so two profiles on the same
    interactive desktop session cannot simultaneously acquire desktop input control.
    """

    ERROR_ALREADY_EXISTS = 183

    def __init__(self, profile_name: str = "default", desktop_mutex_namespace: str = "global_desktop_v1") -> None:
        self.profile_name = profile_name
        if desktop_mutex_namespace == "global_desktop_v1":
            self.mutex_name = "Local\\LivePilot_DesktopControl_v1"
        else:
            digest = hashlib.sha256(desktop_mutex_namespace.encode("utf-8")).hexdigest()[:16]
            self.mutex_name = f"Local\\LivePilotDesktopControlMutex_{digest}"
        self._handle: Optional[int] = None

    def acquire(self) -> None:
        if self._handle is not None:
            return
        if hasattr(ctypes, "windll"):
            kernel32 = ctypes.windll.kernel32
            kernel32.SetLastError(0)
            handle = kernel32.CreateMutexW(None, True, self.mutex_name)
            err = kernel32.GetLastError()
            if not handle:
                raise SingleInstanceError(f"CreateMutexW failed with error {err}")
            if err == self.ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                raise SingleInstanceError(
                    f"Another Live Pilot Host already holds desktop control ({self.mutex_name})"
                )
            self._handle = int(handle)

    def release(self) -> None:
        if self._handle is not None and hasattr(ctypes, "windll"):
            kernel32 = ctypes.windll.kernel32
            try:
                kernel32.ReleaseMutex(self._handle)
            except Exception:
                pass
            try:
                kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None


@dataclass
class TaskRecord:
    task_id: str
    request_id: str
    owner_caller_id: str
    request_fingerprint: str
    goal: str
    allowed_apps: List[str]
    policy: str
    source: str
    had_initial_goal_spec: bool = False
    goal_spec: Dict[str, Any] = field(default_factory=dict)
    goal_spec_stale_after_update: bool = False
    constraints: List[str] = field(default_factory=list)
    state: TaskState = TaskState.CREATED
    revision: int = 1
    pause_reason: Optional[PauseReason] = None
    local_resume_required: bool = False
    local_lock_reason: Optional[PauseReason] = None
    pending_goal_sync: bool = False
    bound_window_id: str = ""
    task_start_event_seq: int = 0
    revision_start_event_seq: int = 0
    created_ms: float = field(default_factory=monotonic_ms)
    updated_ms: float = field(default_factory=monotonic_ms)
    last_check: Dict[str, Any] = field(default_factory=dict)
    side_effects: List[SideEffectRecord] = field(default_factory=list)
    pending_calls: Dict[str, SideEffectRecord] = field(default_factory=dict)
    seen_call_keys: Set[Tuple[int, str]] = field(default_factory=set)
    in_flight_commits: int = 0
    pending_approvals: Dict[str, ApprovalRequest] = field(default_factory=dict)
    stale_actions_blocked: int = 0
    duplicate_calls_blocked: int = 0
    stale_approvals_blocked: int = 0
    focus_blocks: int = 0
    target_change_blocks: int = 0
    terminating: bool = False
    settled_event: threading.Event = field(default_factory=threading.Event)
    backend_shutdown_confirmed: Optional[bool] = None
    evidence: Optional[EvidenceReport] = None
    errors: List[str] = field(default_factory=list)
    released_keys: List[str] = field(default_factory=list)


class LivePilotHost:
    """Unified single-instance desktop control host."""

    def __init__(
        self,
        backend: ExecutionBackend,
        observer: WindowObserver,
        grounding_provider: Optional[GroundingProvider] = None,
        stop_timeout_sec: float = 2.0,
        in_flight_wait_sec: float = 0.5,
    ) -> None:
        self.backend = backend
        self.observer = observer
        self.grounding_provider = grounding_provider
        self.stop_timeout_sec = stop_timeout_sec
        self.in_flight_wait_sec = in_flight_wait_sec

        self._lock = threading.RLock()
        self._cmd_lock = threading.Lock()
        self._in_flight_cond = threading.Condition(self._lock)
        self._tasks: Dict[str, TaskRecord] = {}
        # Scoped by (caller_id, request_id) -> TaskRecord.task_id
        self._request_to_task: Dict[Tuple[str, str], str] = {}
        self._active_task_id: Optional[str] = None
        self._desktop_locked: bool = False
        self._faulted_reason: Optional[str] = None

        self._callbacks = HostEventCallbacks(
            on_action_request=self._on_backend_action_request,
            on_tool_result=self._on_backend_tool_result,
            on_backend_done=self._on_backend_done,
            on_backend_error=self._on_backend_error,
            on_approval_request=self._on_backend_approval_request,
            commit_action=self._commit_action_execution,
        )

    # --- Internal helpers ---
    def _transition(self, task: TaskRecord, target: TaskState) -> None:
        if task.state == target:
            return
        allowed = ALLOWED_TRANSITIONS.get(task.state, set())
        if target not in allowed:
            raise ValueError(f"Illegal state transition {task.state.value} -> {target.value} for {task.task_id}")
        task.state = target
        task.updated_ms = monotonic_ms()

    def _is_command_current(self, task_id: str, expected_rev: int, require_running: bool = True) -> bool:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.terminating or task.revision != expected_rev:
                return False
            if require_running and task.state != TaskState.RUNNING:
                return False
            return True

    def _build_resume_context(self, task: TaskRecord, snap: WindowSnapshot) -> Dict[str, Any]:
        applied = [
            {"call_id": se.call_id, "action": se.action, "target": se.target}
            for se in task.side_effects
            if se.stage == ActionStage.APPLIED or (se.executed and se.ok)
        ]
        unfinished: List[str] = []
        if task.goal_spec and not task.goal_spec_stale_after_update:
            watermark = max(task.task_start_event_seq, task.revision_start_event_seq)
            _, unfinished, _, _ = self.observer.evaluate_goal(task.goal_spec, snap, since_event_seq=watermark)
        return {
            "window_state": snap.state,
            "window_id": snap.window_id,
            "observation_id": snap.observation_id,
            "already_executed_actions": applied,
            "remaining_steps": unfinished,
        }

    def _check_owner_locked(self, task: TaskRecord, caller_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if caller_id is not None and caller_id != task.owner_caller_id:
            return {
                "error": "permission_denied_not_task_owner",
                "task_id": task.task_id,
                "message": "Caller does not own this task.",
            }
        return None

    def _abort_pending_locked(self, task: TaskRecord) -> None:
        """Abort any pre-checked actions that have NOT yet entered COMMITTED stage, and revoke approvals."""
        for se in task.side_effects:
            if se.stage == ActionStage.PENDING:
                se.stage = ActionStage.ABORTED
                se.executed = False
                task.pending_calls.pop(se.call_id, None)
        for appr in task.pending_approvals.values():
            if not appr.resolved:
                appr.resolved = True
                appr.allowed = False

    def _wait_in_flight_locked(self, task: TaskRecord) -> bool:
        """Wait boundedly for any already-COMMITTED in-flight OS action to finish."""
        deadline = time.perf_counter() + self.in_flight_wait_sec
        while task.in_flight_commits > 0:
            rem = deadline - time.perf_counter()
            if rem <= 0:
                for se in task.side_effects:
                    if se.stage == ActionStage.COMMITTED:
                        se.stage = ActionStage.UNKNOWN_IN_FLIGHT
                return False
            self._in_flight_cond.wait(timeout=rem)
        return True

    def _release_desktop_if_safe_locked(self, task: TaskRecord) -> None:
        if (
            self._active_task_id == task.task_id
            and self._faulted_reason is None
            and task.backend_shutdown_confirmed is True
        ):
            self._active_task_id = None
            self._desktop_locked = False

    def _evaluate_evidence_locked(self, task: TaskRecord, snap: WindowSnapshot, summary_note: str = "") -> EvidenceReport:
        committed_effects = [
            se for se in task.side_effects if se.stage in (ActionStage.COMMITTED, ActionStage.APPLIED, ActionStage.UNKNOWN_IN_FLIGHT)
        ]
        all_recorded = [se for se in task.side_effects if se.stage != ActionStage.ABORTED]
        pixel_changed_any = any(se.pixel_changed is True for se in all_recorded)
        unknown_in_flight = any(se.stage == ActionStage.UNKNOWN_IN_FLIGHT for se in all_recorded)
        missing_results = [se for se in committed_effects if se.executed and not se.result_received]
        timed_out_any = any(se.timed_out for se in all_recorded)

        if unknown_in_flight:
            comm_integrity = "unknown_in_flight"
        elif missing_results:
            comm_integrity = "incomplete_missing_tool_result"
        elif timed_out_any:
            comm_integrity = "timeout_occurred"
        else:
            comm_integrity = "complete"

        if task.goal_spec_stale_after_update:
            notes = ["goal_changed_without_new_goal_spec"]
            if summary_note:
                notes.append(summary_note)
            return EvidenceReport(
                goal_achieved=False,
                pixel_changed_observed=pixel_changed_any,
                communication_integrity=comm_integrity,
                window_snapshot=snap.to_dict(),
                unfinished=["goal_updated_without_new_goal_spec"],
                semantic_wrong_clicks=0,
                duplicate_click_avoided=False,
                notes=notes,
            )

        # Evaluate strictly using event watermark >= revision_start_event_seq (and > task_start_event_seq)
        watermark = max(task.task_start_event_seq, task.revision_start_event_seq)
        goal_achieved, unfinished, sem_wrong, notes = self.observer.evaluate_goal(
            task.goal_spec, snap, since_event_seq=watermark
        )
        if summary_note:
            notes.append(summary_note)

        duplicate_click_avoided = bool(missing_results and goal_achieved)
        if duplicate_click_avoided:
            notes.append("window_already_reflects_target_despite_missing_tool_result:no_duplicate_click")

        if timed_out_any and not goal_achieved:
            unfinished.append("grounding_or_tool_timeout_without_target_evidence")

        return EvidenceReport(
            goal_achieved=goal_achieved,
            pixel_changed_observed=pixel_changed_any,
            communication_integrity=comm_integrity,
            window_snapshot=snap.to_dict(),
            unfinished=unfinished,
            semantic_wrong_clicks=sem_wrong,
            duplicate_click_avoided=duplicate_click_avoided,
            notes=notes,
        )

    def _finalize_terminal_teardown(
        self,
        task: TaskRecord,
        desired_state: TaskState,
        summary_note: str,
        error_to_append: Optional[str] = None,
    ) -> None:
        """
        Unified terminal teardown executed OUTSIDE self._lock (and asynchronously if invoked from
        backend's own stdout reader thread to prevent self-waiting RPC deadlock).
        Desktop lock is released ONLY when backend.stop_task() confirms clean exit!
        """

        def _run_teardown() -> None:
            backend_ref = self.backend
            released = backend_ref.release_own_inputs()
            shutdown_ok = backend_ref.stop_task(task.task_id, timeout_sec=self.stop_timeout_sec)

            with self._lock:
                if released:
                    task.released_keys.extend(released)
                in_flight_clean = self._wait_in_flight_locked(task)

            # Take observer snapshot AFTER in-flight OS actions settle so evidence reflects final UI state
            snap = self.observer.get_snapshot()

            with self._lock:
                confirmed = bool(shutdown_ok and in_flight_clean and not backend_ref.is_active())
                task.backend_shutdown_confirmed = confirmed
                if error_to_append:
                    task.errors.append(error_to_append)
                task.evidence = self._evaluate_evidence_locked(task, snap, summary_note=summary_note)
                task.last_check = {
                    "goal_achieved": task.evidence.goal_achieved,
                    "pixel_changed_observed": task.evidence.pixel_changed_observed,
                    "communication_integrity": task.evidence.communication_integrity,
                    "unfinished": list(task.evidence.unfinished),
                }

                if not confirmed:
                    task.errors.append("backend_stop_unconfirmed_desktop_remains_locked")
                    self._faulted_reason = f"backend_stop_unconfirmed:{task.task_id}"
                    if task.state not in TERMINAL_STATES:
                        self._transition(task, TaskState.FAILED)
                else:
                    target_state = desired_state
                    if target_state == TaskState.SUCCEEDED and not task.evidence.goal_achieved:
                        task.errors.append("backend_claimed_done_without_valid_evidence")
                        target_state = TaskState.FAILED
                    if task.state not in TERMINAL_STATES:
                        self._transition(task, target_state)
                    self._release_desktop_if_safe_locked(task)

                task.terminating = False
                task.settled_event.set()

        if self.backend.is_callback_thread():
            threading.Thread(target=_run_teardown, daemon=True).start()
        else:
            _run_teardown()

    # --- External MCP 7-tool API ---
    def desktop_start_task(
        self,
        request_id: str,
        goal: str,
        allowed_apps: List[str],
        policy: str = "review",
        source: str = "mcp",
        caller_id: Optional[str] = None,
        goal_spec: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_caller = caller_id or source or "mcp"
        if not request_id or not goal:
            return {"error": "invalid_params", "message": "request_id and goal are required"}

        fp = _canonical_fingerprint(goal, allowed_apps, policy, goal_spec)
        snap0 = self.observer.get_snapshot()

        with self._lock:
            scoped_key = (eff_caller, request_id)
            if scoped_key in self._request_to_task:
                existing = self._tasks[self._request_to_task[scoped_key]]
                if existing.request_fingerprint != fp:
                    return {
                        "error": "request_id_conflict",
                        "request_id": request_id,
                        "message": "Same caller reused request_id with different task parameters.",
                    }
                return {
                    "task_id": existing.task_id,
                    "revision": existing.revision,
                    "state": existing.state.value,
                    "idempotent_replay": True,
                }

            if self._faulted_reason is not None:
                return {
                    "state": "busy",
                    "error": "host_faulted",
                    "message": f"Desktop locked pending recovery: {self._faulted_reason}",
                }

            if self._desktop_locked and self._active_task_id is not None:
                active = self._tasks[self._active_task_id]
                return {
                    "state": "busy",
                    "active_task_id": active.task_id,
                    "active_state": active.state.value,
                    "message": "Another desktop task holds control; silent preemption is forbidden.",
                }

            task_id = f"t_{uuid.uuid4().hex[:8]}"
            is_host_ui = _is_host_ui_title(snap0.title or "")
            if is_host_ui and hasattr(self.observer, "find_target_window_id"):
                bound_win = str(self.observer.find_target_window_id() or "")  # type: ignore[attr-defined]
            elif not is_host_ui and (not allowed_apps or snap0.app_name.lower() in {a.lower() for a in allowed_apps}):
                bound_win = snap0.window_id
            else:
                bound_win = ""
            task = TaskRecord(
                task_id=task_id,
                request_id=request_id,
                owner_caller_id=eff_caller,
                request_fingerprint=fp,
                goal=goal,
                allowed_apps=list(allowed_apps),
                policy=policy,
                source=source,
                had_initial_goal_spec=bool(goal_spec),
                goal_spec=dict(goal_spec or {}),
                bound_window_id=bound_win,
                task_start_event_seq=snap0.latest_event_seq,
                revision_start_event_seq=snap0.latest_event_seq,
            )
            self._tasks[task_id] = task
            self._request_to_task[scoped_key] = task_id
            self._active_task_id = task_id
            self._desktop_locked = True
            self._transition(task, TaskState.RUNNING)
            backend_ref = self.backend
            cap_dict = backend_ref.capability.to_dict()

        # Perform slow backend.start_task OUTSIDE self._lock so callbacks & emergency_stop never block!
        start_err: Optional[Exception] = None
        try:
            backend_ref.start_task(
                task_id=task.task_id,
                revision=1,
                goal=goal,
                allowed_apps=list(allowed_apps),
                policy=policy,
                callbacks=self._callbacks,
                grounding_provider=self.grounding_provider,
            )
        except Exception as exc:
            start_err = exc

        if start_err is not None:
            should_teardown = False
            with self._lock:
                if not task.terminating and task.state not in TERMINAL_STATES:
                    task.terminating = True
                    task.settled_event.clear()
                    should_teardown = True
            if should_teardown:
                self._finalize_terminal_teardown(
                    task,
                    desired_state=TaskState.FAILED,
                    summary_note=f"start_failed:{start_err}",
                    error_to_append=f"start_failed:{start_err}",
                )
            task.settled_event.wait(timeout=self.stop_timeout_sec + 0.5)
            with self._lock:
                return {
                    "task_id": task.task_id,
                    "revision": task.revision,
                    "state": task.state.value,
                    "backend_shutdown_confirmed": task.backend_shutdown_confirmed,
                    "error": str(start_err),
                }

        # Check if emergency_stop / pause / cancel happened WHILE start_task was in progress!
        need_post_start_interrupt = False
        need_post_start_stop = False
        need_post_start_rev = 1
        with self._lock:
            if task.state == TaskState.PAUSED:
                need_post_start_interrupt = True
                need_post_start_rev = task.revision
            elif task.state in (TaskState.CANCELLING, TaskState.CANCELLED, TaskState.FAILED):
                need_post_start_stop = True
                need_post_start_rev = task.revision
            cur_state = task.state.value
            cur_rev = task.revision

        if need_post_start_stop:
            backend_ref.interrupt(task.task_id, need_post_start_rev, "cancelled_during_startup")
            stopped = backend_ref.stop_task(task.task_id, timeout_sec=self.stop_timeout_sec)
            if not stopped or backend_ref.is_active():
                with self._lock:
                    task.backend_shutdown_confirmed = False
                    self._faulted_reason = f"backend_stop_unconfirmed_after_startup_cancel:{task.task_id}"
                    self._desktop_locked = True
        elif need_post_start_interrupt:
            backend_ref.interrupt(task.task_id, need_post_start_rev, "paused_during_startup")

        return {
            "task_id": task.task_id,
            "revision": cur_rev,
            "state": cur_state,
            "backend_capability": cap_dict,
        }

    def desktop_get_status(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": "task_not_found", "task_id": task_id}
            pending_app = [a.to_dict() for a in task.pending_approvals.values() if not a.resolved]
            return {
                "task_id": task.task_id,
                "owner_caller_id": task.owner_caller_id,
                "revision": task.revision,
                "state": task.state.value,
                "pause_reason": task.pause_reason.value if task.pause_reason else None,
                "local_resume_required": task.local_resume_required,
                "awaiting_user": task.state == TaskState.WAITING_APPROVAL
                or (task.state == TaskState.PAUSED and task.local_resume_required),
                "pending_approvals": pending_app,
                "backend_capability": self.backend.capability.to_dict(),
                "last_check": task.last_check,
                "stale_actions_blocked": task.stale_actions_blocked,
                "duplicate_calls_blocked": task.duplicate_calls_blocked,
                "stale_approvals_blocked": task.stale_approvals_blocked,
                "host_faulted": self._faulted_reason is not None,
            }

    def desktop_update_task(
        self,
        task_id: str,
        expected_revision: int,
        goal: str,
        constraints: Optional[List[str]] = None,
        goal_spec: Optional[Dict[str, Any]] = None,
        source: Optional[str] = None,
        caller_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff_caller = caller_id or source
        snap = self.observer.get_snapshot()

        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": "task_not_found", "task_id": task_id}
            owner_err = self._check_owner_locked(task, eff_caller)
            if owner_err:
                return owner_err
            if task.state in TERMINAL_STATES or task.state == TaskState.CANCELLING or task.terminating:
                return {"error": "task_not_updatable", "state": task.state.value, "revision": task.revision}
            if task.revision != expected_revision:
                return {
                    "error": "revision_conflict",
                    "expected_revision": expected_revision,
                    "current_revision": task.revision,
                }

            # 1. Local freeze FIRST
            goal_changed = (goal != task.goal)
            task.revision += 1
            new_rev = task.revision
            self._abort_pending_locked(task)
            task.goal = goal
            if constraints:
                task.constraints.extend(constraints)

            # Invalidate stale goal_spec if goal changed without providing a new goal_spec!
            if goal_spec is not None:
                task.goal_spec = dict(goal_spec)
                task.had_initial_goal_spec = True
                task.goal_spec_stale_after_update = False
            elif goal_changed and (task.had_initial_goal_spec or bool(task.goal_spec)):
                task.goal_spec = {}
                task.goal_spec_stale_after_update = True

            task.revision_start_event_seq = snap.latest_event_seq

            if task.state == TaskState.WAITING_APPROVAL:
                self._transition(task, TaskState.RUNNING)

            is_paused = (task.state == TaskState.PAUSED)
            if is_paused:
                # P0-1b: When PAUSED, ONLY save updated goal locally; do NOT send live.text to backend!
                task.pending_goal_sync = True
            else:
                task.pending_goal_sync = False

            cur_state = task.state.value
            cur_constraints = list(task.constraints)
            backend_ref = self.backend

        # 2. Outside _lock: notify backend ONLY while revision & RUNNING state remain current!
        if not is_paused:
            if self._is_command_current(task_id, new_rev, require_running=True):
                backend_ref.interrupt(task_id, new_rev, "task_updated")
            with self._cmd_lock:
                if self._is_command_current(task_id, new_rev, require_running=True):
                    backend_ref.update_task(task_id, new_rev, goal, cur_constraints)
                    # Post-RPC re-check: if freeze/cancel happened during update_task, ensure backend is interrupted
                    if not self._is_command_current(task_id, new_rev, require_running=True):
                        with self._lock:
                            latest_rev = self._tasks[task_id].revision
                        backend_ref.interrupt(task_id, latest_rev, "superseded_during_update")

        return {
            "task_id": task_id,
            "revision": new_rev,
            "state": cur_state,
            "constraints": cur_constraints,
            "deferred_until_resume": is_paused,
        }

    def desktop_pause_task(
        self,
        task_id: str,
        reason: str = "agent_requested",
        source: Optional[str] = None,
        caller_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff_caller = caller_id or source
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": "task_not_found", "task_id": task_id}
            owner_err = self._check_owner_locked(task, eff_caller)
            if owner_err:
                return owner_err
            if task.state in TERMINAL_STATES or task.state == TaskState.CANCELLING or task.terminating:
                return {"error": "task_not_pausable", "state": task.state.value}

            already_paused = (task.state == TaskState.PAUSED)
            task.revision += 1
            new_rev = task.revision
            self._abort_pending_locked(task)

            # P0-1a CRITICAL: NEVER downgrade emergency_stop or user_takeover!
            if task.local_resume_required and task.local_lock_reason is not None:
                task.pause_reason = task.local_lock_reason
            elif not already_paused or task.pause_reason is None:
                task.pause_reason = PauseReason.AGENT_REQUESTED

            if not already_paused:
                self._transition(task, TaskState.PAUSED)

            eff_reason = task.pause_reason.value
            backend_ref = self.backend

        if not already_paused:
            backend_ref.pause_task(task_id, new_rev, reason)

        return {
            "task_id": task_id,
            "revision": new_rev,
            "state": TaskState.PAUSED.value,
            "pause_reason": eff_reason,
            "local_resume_required": task.local_resume_required,
        }

    def desktop_resume_task(
        self,
        task_id: str,
        expected_revision: int,
        source: Optional[str] = None,
        caller_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff_caller = caller_id or source
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": "task_not_found", "task_id": task_id}
            owner_err = self._check_owner_locked(task, eff_caller)
            if owner_err:
                return owner_err
            if task.state != TaskState.PAUSED:
                return {"error": "task_not_paused", "state": task.state.value, "revision": task.revision}
            if task.revision != expected_revision:
                return {
                    "error": "revision_conflict",
                    "expected_revision": expected_revision,
                    "current_revision": task.revision,
                }
            # Enforce sticky local_resume_required lock!
            if task.local_resume_required or task.pause_reason in LOCAL_ONLY_RESUME_REASONS:
                lock_reason = (task.local_lock_reason or task.pause_reason or PauseReason.EMERGENCY_STOP).value
                return {
                    "error": "resume_denied_local_required",
                    "task_id": task.task_id,
                    "revision": task.revision,
                    "state": task.state.value,
                    "pause_reason": lock_reason,
                    "message": "External MCP clients cannot resume after local user takeover or emergency stop.",
                }

            task.revision += 1
            new_rev = task.revision
            task.pause_reason = None
            task.pending_goal_sync = False
            sync_goal = task.goal
            sync_constraints = list(task.constraints)
            self._transition(task, TaskState.RUNNING)
            backend_ref = self.backend

        # Inspect fresh window state & completed actions before resuming (outside _lock, version-gated!)
        snap = self.observer.get_snapshot()
        with self._lock:
            resume_ctx = self._build_resume_context(task, snap)

        with self._cmd_lock:
            if self._is_command_current(task_id, new_rev, require_running=True):
                backend_ref.resume_task(
                    task_id,
                    new_rev,
                    goal=sync_goal,
                    constraints=sync_constraints,
                    resume_context=resume_ctx,
                )
                if not self._is_command_current(task_id, new_rev, require_running=True):
                    with self._lock:
                        latest_rev = self._tasks[task_id].revision
                    backend_ref.interrupt(task_id, latest_rev, "superseded_during_resume")

        return {
            "task_id": task_id,
            "revision": new_rev,
            "state": TaskState.RUNNING.value,
        }

    def desktop_cancel(
        self,
        task_id: str,
        reason: str = "agent_cancelled",
        source: Optional[str] = None,
        caller_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        eff_caller = caller_id or source
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": "task_not_found", "task_id": task_id}
            owner_err = self._check_owner_locked(task, eff_caller)
            if owner_err:
                return owner_err

            if task.state in (TaskState.CANCELLED, TaskState.FAILED) and task.backend_shutdown_confirmed is not None:
                return {
                    "task_id": task.task_id,
                    "revision": task.revision,
                    "state": task.state.value,
                    "backend_shutdown_confirmed": task.backend_shutdown_confirmed,
                    "side_effects": [s.to_dict() for s in task.side_effects if s.stage != ActionStage.ABORTED],
                    "idempotent_replay": True,
                }
            if task.state == TaskState.SUCCEEDED and task.backend_shutdown_confirmed is not None:
                return {
                    "task_id": task.task_id,
                    "revision": task.revision,
                    "state": task.state.value,
                    "backend_shutdown_confirmed": task.backend_shutdown_confirmed,
                    "side_effects": [s.to_dict() for s in task.side_effects if s.stage != ActionStage.ABORTED],
                }

            # Local freeze FIRST under _lock
            task.revision += 1
            new_rev = task.revision
            self._abort_pending_locked(task)
            task.terminating = True
            task.settled_event.clear()
            self._transition(task, TaskState.CANCELLING)
            backend_ref = self.backend

        # Interrupt & stop OUTSIDE _lock, waiting for any in-flight committed OS action
        backend_ref.interrupt(task_id, new_rev, reason)
        self._finalize_terminal_teardown(
            task,
            desired_state=TaskState.CANCELLED,
            summary_note=f"cancelled:{reason}",
        )
        task.settled_event.wait(timeout=self.stop_timeout_sec + self.in_flight_wait_sec + 0.5)

        with self._lock:
            return {
                "task_id": task.task_id,
                "revision": task.revision,
                "state": task.state.value,
                "backend_shutdown_confirmed": task.backend_shutdown_confirmed,
                "desktop_locked": self._desktop_locked,
                "side_effects": [s.to_dict() for s in task.side_effects if s.stage != ActionStage.ABORTED],
            }

    def desktop_get_result(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": "task_not_found", "task_id": task_id}
            is_term = task.terminating

        if is_term:
            task.settled_event.wait(timeout=self.stop_timeout_sec + self.in_flight_wait_sec + 0.5)

        snap = self.observer.get_snapshot()
        with self._lock:
            ev = task.evidence if task.evidence is not None else self._evaluate_evidence_locked(task, snap)
            visible_effects = [s.to_dict() for s in task.side_effects if s.stage != ActionStage.ABORTED]
            return {
                "task_id": task.task_id,
                "revision": task.revision,
                "state": task.state.value,
                "backend_shutdown_confirmed": task.backend_shutdown_confirmed,
                "evidence": ev.to_dict(),
                "side_effects": visible_effects,
                "unfinished": list(ev.unfinished),
                "errors": list(task.errors),
                "stale_actions_blocked": task.stale_actions_blocked,
                "duplicate_calls_blocked": task.duplicate_calls_blocked,
                "stale_approvals_blocked": task.stale_approvals_blocked,
                "focus_blocks": task.focus_blocks,
                "target_change_blocks": task.target_change_blocks,
                "released_keys": list(task.released_keys),
            }

    def _find_approval_task_locked(
        self, request_id: str, task_id: Optional[str] = None
    ) -> Tuple[Optional[TaskRecord], Optional[ApprovalRequest]]:
        """Resolve request_id prioritizing explicit task_id -> active task -> newest task (sidecars reset apr_1 per process)."""
        if task_id is not None:
            t = self._tasks.get(task_id)
            if t is not None and request_id in t.pending_approvals:
                return t, t.pending_approvals[request_id]
            return None, None
        if self._active_task_id is not None:
            active = self._tasks.get(self._active_task_id)
            if active is not None and request_id in active.pending_approvals:
                return active, active.pending_approvals[request_id]
        for t in reversed(list(self._tasks.values())):
            if request_id in t.pending_approvals:
                return t, t.pending_approvals[request_id]
        return None, None

    # --- Local-only host operations (NEVER exposed to MCP) ---
    def local_resolve_approval(
        self, request_id: str, allow: bool, task_id: Optional[str] = None
    ) -> Dict[str, Any]:
        # If local user clicked our own approval UI, restore foreground focus back to the approved window
        # before verifying target window & observation freshness.
        snap = self.observer.get_snapshot()
        with self._lock:
            _, appr_preview = self._find_approval_task_locked(request_id, task_id=task_id)
        if (
            allow
            and appr_preview is not None
            and not appr_preview.resolved
            and _is_host_ui_title(snap.title or "")
            and hasattr(self.observer, "focus_window")
        ):
            self.observer.focus_window(appr_preview.window_id)  # type: ignore[attr-defined]
            time.sleep(0.1)
            snap = self.observer.get_snapshot()

        with self._lock:
            found_task, appr = self._find_approval_task_locked(request_id, task_id=task_id)
            if found_task is None or appr is None:
                return {"error": "approval_not_found", "request_id": request_id}

            if appr.resolved or appr.revision != found_task.revision or found_task.state != TaskState.WAITING_APPROVAL:
                found_task.stale_approvals_blocked += 1
                return {
                    "ok": False,
                    "blocked": True,
                    "reason": "stale_or_already_resolved_approval",
                    "approval_revision": appr.revision,
                    "current_revision": found_task.revision,
                    "state": found_task.state.value,
                }

            appr.resolved = True
            appr.allowed = allow
            backend_ref = self.backend

            if allow:
                if snap.window_id != appr.window_id or snap.observation_id != appr.observation_id or not snap.is_foreground:
                    found_task.target_change_blocks += 1
                    found_task.revision += 1
                    new_rev = found_task.revision
                    found_task.pause_reason = PauseReason.TARGET_CHANGED_AFTER_APPROVAL
                    self._transition(found_task, TaskState.PAUSED)
                    tid = found_task.task_id
                    exp_obs = appr.observation_id
                    cur_state = found_task.state.value
                    # Resolve False & interrupt outside _lock below
                    need_reject_after_mut = True
                else:
                    need_reject_after_mut = False
                    tid = found_task.task_id
                    new_rev = found_task.revision
                    exp_obs = appr.observation_id
                    self._transition(found_task, TaskState.RUNNING)
                    cur_state = found_task.state.value
            else:
                need_reject_after_mut = False
                tid = found_task.task_id
                new_rev = found_task.revision
                exp_obs = appr.observation_id
                self._transition(found_task, TaskState.RUNNING)
                cur_state = found_task.state.value

        if need_reject_after_mut:
            backend_ref.resolve_approval(request_id, False)
            backend_ref.interrupt(tid, new_rev, "target_changed_after_approval")
            return {
                "ok": False,
                "blocked": True,
                "reason": "target_changed_after_approval",
                "expected_observation_id": exp_obs,
                "actual_observation_id": snap.observation_id,
                "state": cur_state,
            }

        backend_ref.resolve_approval(request_id, allow)
        return {"ok": True, "request_id": request_id, "allow": allow, "state": cur_state}

    def local_emergency_stop(self, reason: str = "double_esc") -> Dict[str, Any]:
        with self._lock:
            if self._active_task_id is None:
                return {"ok": True, "active_task": None}
            task = self._tasks[self._active_task_id]
            task.revision += 1
            new_rev = task.revision
            self._abort_pending_locked(task)
            task.local_resume_required = True
            task.local_lock_reason = PauseReason.EMERGENCY_STOP
            if task.state not in TERMINAL_STATES and task.state != TaskState.CANCELLING:
                task.pause_reason = PauseReason.EMERGENCY_STOP
                self._transition(task, TaskState.PAUSED)
            tid = task.task_id
            cur_state = task.state.value
            backend_ref = self.backend

        # Release own inputs & interrupt OUTSIDE _lock so emergency stop NEVER blocks on slow start/RPC
        released = backend_ref.release_own_inputs()
        with self._lock:
            task.released_keys.extend(released)
        backend_ref.interrupt(tid, new_rev, reason)
        return {
            "ok": True,
            "task_id": tid,
            "revision": new_rev,
            "state": cur_state,
            "pause_reason": PauseReason.EMERGENCY_STOP.value,
            "local_resume_required": True,
            "released_keys": released,
        }

    def local_user_takeover(self) -> Dict[str, Any]:
        with self._lock:
            if self._active_task_id is None:
                return {"ok": True, "active_task": None}
            task = self._tasks[self._active_task_id]
            task.revision += 1
            new_rev = task.revision
            self._abort_pending_locked(task)
            task.local_resume_required = True
            task.local_lock_reason = PauseReason.USER_TAKEOVER
            if task.state not in TERMINAL_STATES and task.state != TaskState.CANCELLING:
                task.pause_reason = PauseReason.USER_TAKEOVER
                self._transition(task, TaskState.PAUSED)
            tid = task.task_id
            cur_state = task.state.value
            backend_ref = self.backend

        backend_ref.pause_task(tid, new_rev, "user_takeover")
        return {
            "ok": True,
            "task_id": tid,
            "revision": new_rev,
            "state": cur_state,
            "pause_reason": PauseReason.USER_TAKEOVER.value,
            "local_resume_required": True,
        }

    def local_resume_task(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"error": "task_not_found"}
            if task.state != TaskState.PAUSED:
                return {"error": "task_not_paused", "state": task.state.value}
            bound_win = task.bound_window_id
            prev_pause = task.pause_reason
            task.revision += 1
            new_rev = task.revision
            task.pause_reason = None
            task.local_resume_required = False
            task.local_lock_reason = None
            task.pending_goal_sync = False
            sync_goal = task.goal
            sync_constraints = list(task.constraints)
            self._transition(task, TaskState.RUNNING)
            backend_ref = self.backend

        snap = self.observer.get_snapshot()
        if (
            hasattr(self.observer, "focus_window")
            and (prev_pause == PauseReason.FOCUS_LOST or _is_host_ui_title(snap.title or ""))
            and (bound_win or hasattr(self.observer, "find_target_window_id"))
        ):
            self.observer.focus_window(bound_win)  # type: ignore[attr-defined]
            time.sleep(0.15)
            snap = self.observer.get_snapshot()
            with self._lock:
                if not task.bound_window_id and not _is_host_ui_title(snap.title or ""):
                    allowed_lower = {a.lower() for a in task.allowed_apps}
                    if not allowed_lower or snap.app_name.lower() in allowed_lower:
                        task.bound_window_id = snap.window_id
        with self._lock:
            resume_ctx = self._build_resume_context(task, snap)

        with self._cmd_lock:
            if self._is_command_current(task_id, new_rev, require_running=True):
                backend_ref.resume_task(
                    task_id,
                    new_rev,
                    goal=sync_goal,
                    constraints=sync_constraints,
                    resume_context=resume_ctx,
                )
                if not self._is_command_current(task_id, new_rev, require_running=True):
                    with self._lock:
                        latest_rev = self._tasks[task_id].revision
                    backend_ref.interrupt(task_id, latest_rev, "superseded_during_local_resume")

        return {"ok": True, "task_id": task_id, "revision": new_rev, "state": TaskState.RUNNING.value}

    def local_reset_fault(self) -> Dict[str, Any]:
        with self._lock:
            if self._faulted_reason is None:
                return {
                    "ok": False,
                    "error": "not_in_fault_state",
                    "message": "local_reset_fault is only permitted when host is in faulted protection state.",
                }
            active_tid = self._active_task_id or ""
            backend_ref = self.backend

        if backend_ref.is_active():
            # Attempt one final stop verification; refuse reset if backend still does not exit
            stopped_now = backend_ref.stop_task(active_tid, timeout_sec=self.stop_timeout_sec)
            if not stopped_now or backend_ref.is_active():
                return {
                    "ok": False,
                    "error": "backend_still_active",
                    "message": "Cannot reset fault while old backend still reports active/unstopped.",
                }

        with self._lock:
            if self._faulted_reason is None:
                return {"ok": False, "error": "not_in_fault_state"}
            self._faulted_reason = None
            self._active_task_id = None
            self._desktop_locked = False
            return {"ok": True, "desktop_locked": False}

    # --- Backend callbacks & two-phase serialized action gate ---
    def _on_backend_approval_request(self, payload: Dict[str, Any]) -> None:
        snap = self.observer.get_snapshot()
        focus_rejected: Optional[Tuple[str, str, int, ExecutionBackend]] = None
        with self._lock:
            task = self._tasks.get(payload.get("task_id", ""))
            if task is None:
                return
            rev = int(payload.get("revision", -1))
            if rev != task.revision or task.state != TaskState.RUNNING or task.terminating:
                task.stale_approvals_blocked += 1
                return
            req_id = str(payload.get("request_id") or f"apr_{uuid.uuid4().hex[:8]}")

            # Enforce foreground app & exact window binding before surfacing approval UI
            allowed_lower = {a.lower() for a in task.allowed_apps}
            app_ok = (not allowed_lower) or (snap.app_name.lower() in allowed_lower)
            win_ok = (not task.bound_window_id) or (snap.window_id == task.bound_window_id)
            if not snap.is_foreground or not app_ok or not win_ok:
                task.focus_blocks += 1
                task.revision += 1
                new_rev = task.revision
                task.pause_reason = PauseReason.FOCUS_LOST
                task.last_check = {
                    "blocked": "focus_lost",
                    "foreground_app": snap.app_name,
                    "foreground_title": snap.title[:48],
                    "foreground_window": snap.window_id,
                    "expected_window": task.bound_window_id or "(allowed_apps)",
                }
                self._transition(task, TaskState.PAUSED)
                focus_rejected = (task.task_id, req_id, new_rev, self.backend)
            else:
                appr = ApprovalRequest(
                    request_id=req_id,
                    call_id=str(payload.get("call_id", "")),
                    task_id=task.task_id,
                    revision=rev,
                    window_id=str(payload.get("window_id") or snap.window_id),
                    observation_id=str(payload.get("observation_id") or snap.observation_id),
                    action=str(payload.get("action", "")),
                    target=dict(payload.get("target") or {}),
                    source=task.source,
                )
                task.pending_approvals[req_id] = appr
                self._transition(task, TaskState.WAITING_APPROVAL)

        if focus_rejected is not None:
            tid, req_id, new_rev, backend_ref = focus_rejected

            def _reject_off_thread() -> None:
                backend_ref.resolve_approval(req_id, False)
                backend_ref.interrupt(tid, new_rev, "focus_lost")

            if backend_ref.is_callback_thread():
                threading.Thread(target=_reject_off_thread, daemon=True).start()
            else:
                _reject_off_thread()

    def _on_backend_action_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Phase 1 of two-phase serialized action gate (Pre-check & PENDING reservation):
        - Enforces (task_id, revision, state == RUNNING)
        - Deduplicates (revision, call_id)
        - Enforces allowed_apps, bound_window_id, req_window_id, and Level-3 mandatory observation_id
        - Creates a PENDING SideEffectRecord (executed=False until Phase 2 commit_action!)
        """
        snap = self.observer.get_snapshot()
        need_pause_focus = False
        pause_tid = ""
        pause_rev = 0
        backend_ref = self.backend

        with self._lock:
            task = self._tasks.get(payload.get("task_id", ""))
            if task is None:
                return {"allow": False, "reason": "task_not_found"}

            rev = int(payload.get("revision", -1))
            call_id = str(payload.get("call_id", ""))
            action = str(payload.get("action", ""))
            target = dict(payload.get("target") or {})
            req_obs_id = str(payload.get("observation_id", ""))
            req_win_id = str(payload.get("window_id", ""))

            # 1. Version & state lock
            if rev != task.revision or task.state != TaskState.RUNNING or task.terminating:
                task.stale_actions_blocked += 1
                return {
                    "allow": False,
                    "reason": "stale_revision_or_not_running",
                    "action_revision": rev,
                    "current_revision": task.revision,
                    "state": task.state.value,
                }

            # 2. Deduplicate (revision, call_id)
            if not call_id:
                return {"allow": False, "reason": "missing_call_id"}
            call_key = (rev, call_id)
            if call_key in task.seen_call_keys:
                task.duplicate_calls_blocked += 1
                return {"allow": False, "reason": "duplicate_call_id", "call_id": call_id}

            # 3. Foreground app & window identity check (catches same-app different-window too!)
            allowed_lower = {a.lower() for a in task.allowed_apps}
            app_mismatch = bool(allowed_lower and snap.app_name.lower() not in allowed_lower)
            win_mismatch = bool(
                (req_win_id and req_win_id != snap.window_id)
                or (task.bound_window_id and snap.window_id != task.bound_window_id)
            )
            if (not snap.is_foreground) or app_mismatch or win_mismatch:
                task.focus_blocks += 1
                task.revision += 1
                pause_rev = task.revision
                pause_tid = task.task_id
                self._abort_pending_locked(task)
                if not task.local_resume_required:
                    task.pause_reason = PauseReason.FOCUS_LOST
                self._transition(task, TaskState.PAUSED)
                task.last_check = {
                    "focus_lost": True,
                    "foreground_app": snap.app_name,
                    "window_id": snap.window_id,
                    "expected_window_id": req_win_id or task.bound_window_id,
                }
                need_pause_focus = True
            else:
                # 4. Level 3 mandatory observation_id & freshness check
                if backend_ref.capability.supports_pre_input_version_check and not req_obs_id:
                    task.target_change_blocks += 1
                    return {"allow": False, "reason": "missing_observation_id"}
                if req_obs_id and snap.observation_id and req_obs_id != snap.observation_id:
                    task.target_change_blocks += 1
                    return {
                        "allow": False,
                        "reason": "stale_observation_id",
                        "expected_observation_id": req_obs_id,
                        "actual_observation_id": snap.observation_id,
                    }

                if not task.bound_window_id:
                    task.bound_window_id = snap.window_id

                # 5. Reserve PENDING record (NOT yet executed!)
                task.seen_call_keys.add(call_key)
                rec = SideEffectRecord(
                    call_id=call_id,
                    revision=rev,
                    action=action,
                    target=target,
                    window_id=snap.window_id,
                    observation_id=snap.observation_id,
                    executed=False,
                    ok=False,
                    stage=ActionStage.PENDING,
                    ts_ms=monotonic_ms(),
                )
                task.side_effects.append(rec)
                task.pending_calls[call_id] = rec
                task.last_check = {
                    "last_action": action,
                    "call_id": call_id,
                    "window_id": snap.window_id,
                    "observation_id": snap.observation_id,
                }

        if need_pause_focus:
            backend_ref.pause_task(pause_tid, pause_rev, "focus_lost")
            return {"allow": False, "reason": "focus_lost", "foreground_app": snap.app_name}

        return {
            "allow": True,
            "window_id": snap.window_id,
            "observation_id": snap.observation_id,
        }

    def _commit_action_execution(
        self,
        task_id: str,
        revision: int,
        call_id: str,
        os_exec_fn: Callable[[], None],
    ) -> Dict[str, Any]:
        """
        Phase 2 of two-phase serialized action gate (Final atomic commit & in-flight tracking):
        - Serialized under _lock with freeze/cancel/pause/update!
        - If cancel/update/pause occurred AFTER Phase 1 pre-check, aborts BEFORE os_exec_fn() runs!
        - Tracks in_flight_commits while os_exec_fn() executes so desktop_cancel never returns early
          while an OS click is mid-flight.
        """
        snap = self.observer.get_snapshot()
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return {"committed": False, "reason": "task_not_found"}

            rec = task.pending_calls.get(call_id)
            if (
                rec is None
                or rec.stage != ActionStage.PENDING
                or revision != task.revision
                or task.state != TaskState.RUNNING
                or task.terminating
            ):
                if rec is not None and rec.stage == ActionStage.PENDING:
                    rec.stage = ActionStage.ABORTED
                    task.pending_calls.pop(call_id, None)
                task.stale_actions_blocked += 1
                return {"committed": False, "reason": "aborted_before_commit"}

            # Final pre-injection window & observation check
            if (
                not snap.is_foreground
                or snap.window_id != rec.window_id
                or (rec.observation_id and snap.observation_id != rec.observation_id)
            ):
                rec.stage = ActionStage.ABORTED
                task.pending_calls.pop(call_id, None)
                task.target_change_blocks += 1
                return {"committed": False, "reason": "window_or_observation_changed_before_commit"}

            rec.stage = ActionStage.COMMITTED
            rec.executed = True
            task.in_flight_commits += 1

        exec_error: Optional[Exception] = None
        try:
            os_exec_fn()
        except Exception as exc:
            exec_error = exc
            raise
        finally:
            with self._lock:
                if exec_error is not None:
                    if rec.stage == ActionStage.COMMITTED:
                        rec.stage = ActionStage.UNKNOWN_IN_FLIGHT
                    rec.error = f"exec_exception:{type(exec_error).__name__}:{exec_error}"
                    rec.result_received = False
                elif rec.stage == ActionStage.COMMITTED:
                    rec.stage = ActionStage.APPLIED
                task.in_flight_commits = max(0, task.in_flight_commits - 1)
                self._in_flight_cond.notify_all()

        return {"committed": True}

    def _on_backend_tool_result(self, payload: Dict[str, Any]) -> None:
        with self._lock:
            task = self._tasks.get(payload.get("task_id", ""))
            if task is None:
                return
            rev = int(payload.get("revision", task.revision))
            call_id = str(payload.get("call_id", ""))
            rec = task.pending_calls.pop(call_id, None)
            if rec is None:
                # Ignore late tool_result for stale revision unless it matches an existing record
                existing = next((s for s in task.side_effects if s.call_id == call_id and s.revision == rev), None)
                if existing is not None:
                    rec = existing
                elif rev != task.revision:
                    task.stale_actions_blocked += 1
                    return
                else:
                    executed_flag = bool(payload.get("executed", False))
                    rec = SideEffectRecord(
                        call_id=call_id,
                        revision=rev,
                        action=str(payload.get("action", "click")),
                        target=dict(payload.get("target") or {}),
                        window_id=str(payload.get("window_id", "")),
                        observation_id=str(payload.get("observation_id", "")),
                        executed=executed_flag,
                        ok=bool(payload.get("ok", False)),
                        stage=ActionStage.APPLIED if executed_flag else ActionStage.PENDING,
                        ts_ms=monotonic_ms(),
                    )
                    task.side_effects.append(rec)
            rec.result_received = True
            rec.ok = bool(payload.get("ok", False))
            rec.pixel_changed = payload.get("pixel_changed")
            rec.error = payload.get("error")
            rec.timed_out = bool(payload.get("timed_out", False)) or (
                rec.error is not None and ("timeout" in rec.error.lower() or "deadline exceeded" in rec.error.lower())
            )

    def _on_backend_done(self, task_id: str, revision: int, summary: str) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.state in TERMINAL_STATES or task.state == TaskState.CANCELLING or task.terminating:
                return
            if revision != task.revision:
                task.stale_actions_blocked += 1
                return
            task.terminating = True
            task.settled_event.clear()

        self._finalize_terminal_teardown(
            task,
            desired_state=TaskState.SUCCEEDED,
            summary_note=f"backend_done:{summary}",
        )

    def _on_backend_error(self, task_id: str, revision: int, message: str, fatal: bool) -> None:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.state in TERMINAL_STATES or task.terminating:
                return
            if revision != task.revision:
                task.stale_actions_blocked += 1
                return
            if not fatal:
                task.errors.append(message)
                return
            task.terminating = True
            task.settled_event.clear()

        self._finalize_terminal_teardown(
            task,
            desired_state=TaskState.FAILED,
            summary_note=f"fatal_error:{message}",
            error_to_append=message,
        )
