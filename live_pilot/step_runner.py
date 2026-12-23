"""
Phase 1B/1C: Local OCR Chained Step Runner (`refresh_list` -> `select_draft` -> `open_preview`).

Design invariants:
- Fixed safe step order & strict target grammar (no arbitrary targets like "删除").
- `open_preview` ALWAYS requires single-action approval bound to task/revision/window/obs/target.
- Refuses to roll back an already-advanced revision in `ObservationHub`.
- NEVER caches pre-refresh coordinates: Step 2 always re-grounds on verified post-refresh observation.
- Waits for post-action confirmation on EVERY step (including `select_draft` and final `open_preview`).
- Timeline distinguishes `baseline_seq` and `evidence_seq`, and reports `unknown_in_flight` honestly.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .backends.local_executor import (
    ALLOWED_STEP_NAMES,
    ApprovalBinding,
    LocalActionRequest,
    LocalStepExecutor,
    parse_draft_letter_from_query,
    validate_step_policy,
)
from .observation_wait import (
    ObservationHub,
    ObservationRecord,
    RefreshBaseline,
    WaitStatus,
    locate_unique_target,
)
from .protocol import ActionStage, SideEffectRecord, TaskVersion

MAX_CHAIN_STEPS = 3
_VALID_NEXT_STEPS: Dict[Optional[str], Tuple[str, ...]] = {
    None: ("refresh_list", "select_draft", "open_preview"),
    "refresh_list": ("select_draft",),
    "select_draft": ("open_preview",),
    "open_preview": (),
}


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


@dataclass(frozen=True)
class StepSpec:
    name: str
    target_query: str
    requires_approval: bool = False
    approval_token: str = ""
    approval_ttl_ms: float = 10000.0
    wait_timeout_ms: float = 3000.0
    min_confidence: float = 0.72
    allowed_region_norm: Optional[Tuple[float, float, float, float]] = None
    after_refresh_target: str = ""


@dataclass
class TimelineEntry:
    step_name: str
    phase: str
    ts_ms: float
    elapsed_ms: float
    obs_seq: int
    revision: int
    outcome: str
    evidence_kind: str = ""
    detail: str = ""
    baseline_seq: int = 0
    evidence_seq: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_name": self.step_name,
            "phase": self.phase,
            "ts_ms": round(self.ts_ms, 3),
            "elapsed_ms": round(self.elapsed_ms, 3),
            "obs_seq": self.obs_seq,
            "baseline_seq": self.baseline_seq,
            "evidence_seq": self.evidence_seq,
            "revision": self.revision,
            "outcome": self.outcome,
            "evidence_kind": self.evidence_kind,
            "detail": self.detail,
        }


@dataclass
class ChainResult:
    ok: bool
    status: str  # "succeeded" | "cancelled" | "aborted" | "ambiguous" | "wrong_target" | "timeout" | "unknown_in_flight" | "failed"
    task_id: str
    revision: int
    completed_steps: List[str] = field(default_factory=list)
    side_effects: List[SideEffectRecord] = field(default_factory=list)
    already_committed_count: int = 0
    post_cancel_submissions: int = 0
    cancel_to_freeze_ms: Optional[float] = None
    total_ms: float = 0.0
    reason: str = ""
    timeline: List[TimelineEntry] = field(default_factory=list)


ApprovalRequester = Callable[[StepSpec, ObservationRecord, TaskVersion], Tuple[bool, str]]


class LocalStepRunner:
    """Runs up to 3 policy-validated local OCR steps with post-action verification."""

    def __init__(
        self,
        hub: ObservationHub,
        executor: LocalStepExecutor,
        *,
        approval_requester: Optional[ApprovalRequester] = None,
        request_id_provider: Optional[Callable[[str], str]] = None,
        require_refresh_confirm: bool = True,
        require_select_confirm: bool = True,
        require_preview_confirm: bool = True,
        on_action_wait_finished: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self.hub = hub
        self.executor = executor
        self._approval_requester = approval_requester
        self._request_id_provider = request_id_provider
        self._require_refresh_confirm = require_refresh_confirm
        self._require_select_confirm = require_select_confirm
        self._require_preview_confirm = require_preview_confirm
        self._on_action_wait_finished = on_action_wait_finished
        self._lock = threading.Lock()
        self._cancel_requested_at: Dict[Tuple[str, int], float] = {}
        self._frozen_at: Dict[Tuple[str, int], float] = {}

    def cancel_and_freeze(self, task_id: str, old_revision: int, reason: str = "user_barge_in") -> float:
        """
        Immediately freeze `old_revision` inside the unified `ObservationHub` lock so
        pending waits and uncommitted clicks abort. Returns monotonic cancel timestamp (ms).
        """
        t_cancel = _now_ms()
        with self._lock:
            self._cancel_requested_at.setdefault((task_id, old_revision), t_cancel)
        self.hub.cancel_revision(task_id, old_revision)
        return t_cancel

    def _is_cancelled(self, task_id: str, revision: int) -> bool:
        with self._lock:
            if (task_id, revision) in self._cancel_requested_at:
                return True
        return self.hub.is_aborted(task_id, revision) is not None

    def _mark_frozen(self, task_id: str, revision: int) -> Optional[float]:
        t_now = _now_ms()
        with self._lock:
            t_cancel = self._cancel_requested_at.get((task_id, revision))
            if t_cancel is None:
                return None
            self._frozen_at.setdefault((task_id, revision), t_now)
            return round(max(0.0, self._frozen_at[(task_id, revision)] - t_cancel), 3)

    def _point_norm_to_px(self, point_norm: Dict[str, Any], img_w: int, img_h: int) -> Tuple[int, int]:
        px = int(round((img_w - 1) * float(point_norm["x"]) / 1000.0)) if img_w > 0 else 0
        py = int(round((img_h - 1) * float(point_norm["y"]) / 1000.0)) if img_h > 0 else 0
        return px, py

    def run_chain(
        self,
        *,
        task_id: str,
        revision: int,
        window_id: str,
        steps: Sequence[StepSpec],
        initial_obs: Optional[ObservationRecord] = None,
        before_commit_hook: Optional[Callable[[StepSpec, ObservationRecord], None]] = None,
        expected_draft: str = "",
    ) -> ChainResult:
        """Execute a validated sequence of up to 3 local OCR steps with full post-action checks."""
        t0 = _now_ms()
        if not steps:
            return ChainResult(ok=False, status="failed", task_id=task_id, revision=revision, reason="empty_steps")
        if len(steps) > MAX_CHAIN_STEPS:
            return ChainResult(
                ok=False,
                status="failed",
                task_id=task_id,
                revision=revision,
                reason=f"too_many_steps:{len(steps)}>{MAX_CHAIN_STEPS}",
            )

        prev_step_name: Optional[str] = None
        for st in steps:
            if st.name not in ALLOWED_STEP_NAMES:
                return ChainResult(
                    ok=False,
                    status="failed",
                    task_id=task_id,
                    revision=revision,
                    reason=f"disallowed_step:{st.name}",
                )
            if st.name not in _VALID_NEXT_STEPS[prev_step_name]:
                return ChainResult(
                    ok=False,
                    status="failed",
                    task_id=task_id,
                    revision=revision,
                    reason=f"invalid_step_order:{prev_step_name}->{st.name}",
                )
            pol_ok, pol_reason, _ = validate_step_policy(st.name, st.target_query, st.requires_approval)
            if not pol_ok:
                return ChainResult(
                    ok=False,
                    status="failed",
                    task_id=task_id,
                    revision=revision,
                    reason=pol_reason,
                )
            prev_step_name = st.name

        # Never allow rolling back an already-advanced revision for the same task_id!
        if not self.hub.set_active_context(task_id, revision, window_id):
            return ChainResult(
                ok=False,
                status="cancelled",
                task_id=task_id,
                revision=revision,
                reason="stale_revision_cannot_rollback",
                total_ms=round(_now_ms() - t0, 3),
            )

        result = ChainResult(ok=False, status="running", task_id=task_id, revision=revision)
        current_obs: Optional[ObservationRecord] = self.hub.latest() or initial_obs
        pending_refresh_baseline: Optional[RefreshBaseline] = None
        active_expected_draft = expected_draft.strip().upper().replace("草稿", "").strip()
        selected_pre_order: Tuple[str, ...] = ()
        selected_row_1based: Optional[int] = None

        def _rec(
            step_name: str,
            phase: str,
            elapsed_ms: float,
            outcome: str,
            ev_kind: str = "",
            detail: str = "",
            *,
            baseline_seq: int = 0,
            evidence_seq: int = 0,
        ) -> None:
            result.timeline.append(
                TimelineEntry(
                    step_name=step_name,
                    phase=phase,
                    ts_ms=_now_ms(),
                    elapsed_ms=elapsed_ms,
                    obs_seq=(evidence_seq or (current_obs.seq if current_obs else 0)),
                    baseline_seq=baseline_seq,
                    evidence_seq=evidence_seq,
                    revision=revision,
                    outcome=outcome,
                    evidence_kind=ev_kind,
                    detail=detail,
                )
            )

        def _finalize(status: str, reason: str, *, ok: bool = False) -> ChainResult:
            result.ok = ok
            result.status = status
            result.reason = reason
            result.total_ms = round(_now_ms() - t0, 3)
            result.already_committed_count = sum(1 for r in result.side_effects if r.executed)
            cancel_ms = self._mark_frozen(task_id, revision)
            result.cancel_to_freeze_ms = cancel_ms
            if cancel_ms is not None:
                with self._lock:
                    t_cancel = self._cancel_requested_at.get((task_id, revision), float("inf"))
                result.post_cancel_submissions = sum(
                    1 for r in result.side_effects if r.executed and r.ts_ms > t_cancel
                )
            return result

        for idx, step in enumerate(steps):
            step_t0 = _now_ms()
            abort_pre = self.hub.is_aborted(task_id, revision, window_id)
            if self._is_cancelled(task_id, revision) or abort_pre is not None:
                _rec(step.name, "precheck", _now_ms() - step_t0, "cancelled", detail=str(abort_pre or ""))
                return _finalize("cancelled", "cancelled_before_step")

            if step.name == "select_draft":
                d_letter = parse_draft_letter_from_query(step.target_query)
                if d_letter:
                    active_expected_draft = d_letter

            def _finish_wait(rid: str, outcome_name: str) -> None:
                if rid and self._on_action_wait_finished is not None:
                    self._on_action_wait_finished(rid, outcome_name)

            target_match: Optional[Dict[str, Any]] = None
            if pending_refresh_baseline is not None:
                base_seq = pending_refresh_baseline.seq
                base_rid = pending_refresh_baseline.request_id
                w_res = self.hub.wait_for_refresh_ready(
                    pending_refresh_baseline,
                    target_query=step.target_query,
                    timeout_ms=step.wait_timeout_ms,
                    min_confidence=step.min_confidence,
                    allowed_region_norm=step.allowed_region_norm,
                )
                pending_refresh_baseline = None
                _finish_wait(base_rid, w_res.status.value)
                ev_seq = w_res.observation.seq if w_res.observation is not None else 0
                if w_res.observation is not None:
                    current_obs = w_res.observation
                _rec(
                    step.name,
                    "wait_refresh",
                    w_res.wait_ms,
                    w_res.status.value,
                    w_res.evidence_kind,
                    w_res.reason,
                    baseline_seq=base_seq,
                    evidence_seq=ev_seq,
                )
                if w_res.status is WaitStatus.AMBIGUOUS:
                    return _finalize("ambiguous", w_res.reason)
                if w_res.status is WaitStatus.TIMEOUT:
                    return _finalize("timeout", w_res.reason)
                if w_res.status in (
                    WaitStatus.CANCELLED,
                    WaitStatus.STALE_REVISION,
                    WaitStatus.EMERGENCY_STOP,
                    WaitStatus.FROZEN,
                ):
                    return _finalize("cancelled", w_res.reason)
                if not w_res.ok:
                    return _finalize("aborted", w_res.reason)
                target_match = w_res.target_match
            else:
                latest = self.hub.latest()
                if latest is not None and (current_obs is None or latest.seq > current_obs.seq):
                    current_obs = latest
                if current_obs is None:
                    return _finalize("aborted", "no_observation_available")
                if not current_obs.content_available:
                    return _finalize("aborted", "content_not_available")
                if current_obs.effective_is_loading:
                    return _finalize("aborted", "loading_overlay_active")
                if not current_obs.is_foreground:
                    return _finalize("aborted", "focus_lost")
                if current_obs.window_id != window_id:
                    return _finalize("aborted", "window_changed")

                if step.name == "open_preview" and active_expected_draft:
                    cur_sel = current_obs.effective_selected_draft
                    if cur_sel is not None and cur_sel != active_expected_draft:
                        return _finalize("wrong_target", f"wrong_selected_draft:{cur_sel}!={active_expected_draft}")

                t_status, t_payload = locate_unique_target(
                    step.target_query,
                    current_obs.ocr_lines,
                    current_obs.img_w,
                    current_obs.img_h,
                    min_confidence=step.min_confidence,
                    require_exact_match=True,
                    allowed_region_norm=step.allowed_region_norm,
                )
                _rec(
                    step.name,
                    "locate",
                    _now_ms() - step_t0,
                    t_status,
                    "ocr_unique_exact",
                    str(t_payload.get("reason", "")),
                    evidence_seq=current_obs.seq,
                )
                if t_status == "ambiguous":
                    return _finalize("ambiguous", str(t_payload.get("reason", "ambiguous_target")))
                if t_status != "unique":
                    return _finalize("aborted", str(t_payload.get("reason", "target_not_found")))
                target_match = t_payload

            assert current_obs is not None and target_match is not None

            _, _, eff_requires_approval = validate_step_policy(
                step.name, step.target_query, step.requires_approval
            )
            approval_token = step.approval_token
            if eff_requires_approval and not approval_token:
                if self._approval_requester is None:
                    return _finalize("aborted", f"approval_required_no_requester:{step.name}")
                ver = TaskVersion(
                    task_id=task_id, revision=revision, window_id=window_id, observation_id=current_obs.frame_id
                )
                allowed, tok = self._approval_requester(step, current_obs, ver)
                _rec(step.name, "approval", _now_ms() - step_t0, "allowed" if allowed else "denied", evidence_seq=current_obs.seq)
                if self._is_cancelled(task_id, revision):
                    return _finalize("cancelled", "cancelled_during_approval")
                if not allowed or not tok:
                    return _finalize("aborted", f"approval_denied:{step.name}")
                approval_token = tok

            if before_commit_hook is not None:
                before_commit_hook(step, current_obs)

            if self._is_cancelled(task_id, revision):
                _rec(step.name, "pre_commit_check", _now_ms() - step_t0, "cancelled", evidence_seq=current_obs.seq)
                return _finalize("cancelled", "cancelled_before_commit")

            # Capture baseline BEFORE issuing ANY click so early post-action events are never lost!
            req_id = self._request_id_provider(step.name) if self._request_id_provider is not None else ""
            action_baseline = self.hub.capture_refresh_baseline(
                current_obs,
                action_id=f"act_{idx + 1}_{step.name}",
                request_id=req_id,
            )

            pt_norm = target_match["point"]
            pt_px = self._point_norm_to_px(pt_norm, current_obs.img_w, current_obs.img_h)
            bounds_norm = target_match.get("bounds")
            binding = (
                ApprovalBinding(
                    task_id=task_id,
                    revision=revision,
                    window_id=window_id,
                    frame_id=current_obs.frame_id,
                    observation_seq=current_obs.seq,
                    step_name=step.name,
                    target_query=step.target_query,
                    expires_at_ms=_now_ms() + max(0.0, float(step.approval_ttl_ms)),
                )
                if eff_requires_approval
                else None
            )
            req = LocalActionRequest(
                call_id=f"local_{uuid.uuid4().hex[:12]}",
                step_name=step.name,
                action="click",
                target_query=step.target_query,
                point_norm={"x": float(pt_norm["x"]), "y": float(pt_norm["y"])},
                point_px=pt_px,
                version=TaskVersion(
                    task_id=task_id,
                    revision=revision,
                    window_id=window_id,
                    observation_id=current_obs.frame_id,
                ),
                observation_seq=current_obs.seq,
                requires_approval=eff_requires_approval,
                approval_token=approval_token,
                approval_binding=binding,
                target_bounds_norm=dict(bounds_norm) if isinstance(bounds_norm, dict) else None,
                allowed_region_norm=step.allowed_region_norm,
                expected_pid=current_obs.pid,
                expected_hwnd=current_obs.hwnd,
                meta={
                    "capture_request_id": req_id,
                    "wait_timeout_ms": float(step.wait_timeout_ms),
                    "bound_client_rect_screen": current_obs.meta.get("client_rect_screen"),
                    "bound_dpi": current_obs.meta.get("dpi"),
                },
            )

            # Fast pre-check for superseded obs (authoritative check also executes inside hub lock in commit!)
            commit_obs = self.hub.latest() or current_obs
            if commit_obs.seq != current_obs.seq:
                _rec(
                    step.name,
                    "pre_commit_obs_check",
                    _now_ms() - step_t0,
                    "aborted",
                    detail=f"obs_superseded:{current_obs.seq}->{commit_obs.seq}",
                    baseline_seq=current_obs.seq,
                    evidence_seq=commit_obs.seq,
                )
                return _finalize("aborted", f"observation_changed_before_commit:{current_obs.seq}->{commit_obs.seq}")

            outcome = self.executor.commit(req)
            result.side_effects.append(outcome.record)
            _rec(
                step.name,
                "commit",
                _now_ms() - step_t0,
                outcome.stage.value,
                detail=outcome.reason,
                baseline_seq=current_obs.seq,
                evidence_seq=current_obs.seq,
            )

            if not outcome.ok:
                if outcome.stage is ActionStage.UNKNOWN_IN_FLIGHT:
                    return _finalize("unknown_in_flight", outcome.reason or "unknown_in_flight")
                if outcome.stage is ActionStage.ABORTED and (
                    "aborted" in outcome.reason
                    or "cancelled" in outcome.reason
                    or "emergency_stop" in outcome.reason
                    or "stale_revision" in outcome.reason
                    or "frozen" in outcome.reason
                ):
                    return _finalize("cancelled", outcome.reason)
                return _finalize("aborted", outcome.reason or outcome.stage.value)

            # If user cancelled while the already-COMMITTED input was in flight, freeze immediately!
            if self._is_cancelled(task_id, revision):
                return _finalize("cancelled", "cancelled_after_commit_in_flight")

            # Mandatory post-action confirmation for EVERY step (including standalone refresh_list!)
            if step.name == "refresh_list":
                if idx == len(steps) - 1 and self._require_refresh_confirm:
                    w_res = self.hub.wait_for_refresh_ready(
                        action_baseline,
                        target_query="",
                        timeout_ms=step.wait_timeout_ms,
                    )
                    _finish_wait(action_baseline.request_id, w_res.status.value)
                    ev_seq = w_res.observation.seq if w_res.observation is not None else 0
                    if w_res.observation is not None:
                        current_obs = w_res.observation
                    _rec(
                        step.name,
                        "wait_refresh",
                        w_res.wait_ms,
                        w_res.status.value,
                        w_res.evidence_kind,
                        w_res.reason,
                        baseline_seq=action_baseline.seq,
                        evidence_seq=ev_seq,
                    )
                    if w_res.status is WaitStatus.AMBIGUOUS:
                        return _finalize("ambiguous", w_res.reason)
                    if w_res.status is WaitStatus.TIMEOUT:
                        return _finalize("timeout", w_res.reason)
                    if w_res.status in (
                        WaitStatus.CANCELLED,
                        WaitStatus.STALE_REVISION,
                        WaitStatus.EMERGENCY_STOP,
                        WaitStatus.FROZEN,
                    ):
                        return _finalize("cancelled", w_res.reason)
                    if not w_res.ok:
                        return _finalize("aborted", w_res.reason)
                else:
                    pending_refresh_baseline = action_baseline
                result.completed_steps.append(step.name)
            elif step.name == "select_draft":
                selected_pre_order = action_baseline.list_order
                selected_row_1based = (
                    (selected_pre_order.index(active_expected_draft) + 1)
                    if (active_expected_draft and active_expected_draft in selected_pre_order)
                    else None
                )
                if self._require_select_confirm:
                    s_res = self.hub.wait_for_selection_confirmed(
                        action_baseline,
                        active_expected_draft,
                        timeout_ms=step.wait_timeout_ms,
                        expected_row_1based=selected_row_1based,
                        pre_select_order=selected_pre_order,
                    )
                    _finish_wait(action_baseline.request_id, s_res.status.value)
                    ev_seq = s_res.observation.seq if s_res.observation is not None else 0
                    if s_res.observation is not None:
                        current_obs = s_res.observation
                    _rec(
                        step.name,
                        "confirm_select",
                        s_res.wait_ms,
                        s_res.status.value,
                        s_res.evidence_kind,
                        s_res.reason,
                        baseline_seq=action_baseline.seq,
                        evidence_seq=ev_seq,
                    )
                    if s_res.status is WaitStatus.WRONG_TARGET:
                        return _finalize("wrong_target", s_res.reason)
                    if s_res.status is WaitStatus.TIMEOUT:
                        return _finalize("timeout", s_res.reason)
                    if s_res.status in (
                        WaitStatus.CANCELLED,
                        WaitStatus.STALE_REVISION,
                        WaitStatus.EMERGENCY_STOP,
                        WaitStatus.FROZEN,
                    ):
                        return _finalize("cancelled", s_res.reason)
                    if not s_res.ok:
                        return _finalize("aborted", s_res.reason)
                result.completed_steps.append(step.name)
            elif step.name == "open_preview":
                if self._require_preview_confirm:
                    prev_anchor_order = selected_pre_order if selected_pre_order else action_baseline.list_order
                    prev_anchor_row = selected_row_1based
                    if prev_anchor_row is None and active_expected_draft and active_expected_draft in prev_anchor_order:
                        prev_anchor_row = prev_anchor_order.index(active_expected_draft) + 1
                    p_res = self.hub.wait_for_preview_confirmed(
                        action_baseline,
                        active_expected_draft,
                        timeout_ms=step.wait_timeout_ms,
                        expected_row_1based=prev_anchor_row,
                        pre_select_order=prev_anchor_order,
                    )
                    _finish_wait(action_baseline.request_id, p_res.status.value)
                    ev_seq = p_res.observation.seq if p_res.observation is not None else 0
                    if p_res.observation is not None:
                        current_obs = p_res.observation
                    _rec(
                        step.name,
                        "confirm_preview",
                        p_res.wait_ms,
                        p_res.status.value,
                        p_res.evidence_kind,
                        p_res.reason,
                        baseline_seq=action_baseline.seq,
                        evidence_seq=ev_seq,
                    )
                    if p_res.status is WaitStatus.WRONG_TARGET:
                        return _finalize("wrong_target", p_res.reason)
                    if p_res.status is WaitStatus.TIMEOUT:
                        return _finalize("timeout", p_res.reason)
                    if p_res.status in (
                        WaitStatus.CANCELLED,
                        WaitStatus.STALE_REVISION,
                        WaitStatus.EMERGENCY_STOP,
                        WaitStatus.FROZEN,
                    ):
                        return _finalize("cancelled", p_res.reason)
                    if not p_res.ok:
                        return _finalize("aborted", p_res.reason)
                result.completed_steps.append(step.name)

        return _finalize("succeeded", "all_steps_completed", ok=True)
