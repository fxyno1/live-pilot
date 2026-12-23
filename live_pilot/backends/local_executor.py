"""
Phase 1B/1C: Level-3 Local Executor with unified ObservationHub commit boundary,
cross-instance desktop mutex, strict step/target policy enforcement, authoritative observation
verification, approval binding & expiry checks, and UNKNOWN_IN_FLIGHT freeze semantics.
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..backend import BackendCapability
from ..observation_wait import ObservationHub, ObservationRecord, locate_unique_target, normalize_ocr_text
from ..protocol import ActionStage, SideEffectRecord, TaskVersion

ALLOWED_STEP_NAMES = ("refresh_list", "select_draft", "open_preview")
_REFRESH_TARGETS = {"刷新", "刷新列表"}
_PREVIEW_TARGETS = {"打开预览"}
_DRAFT_TARGET_RE = re.compile(r"^草稿([a-e])$")

# Process-wide mutex shared across ALL LocalStepExecutor instances (no concurrent clicks!)
_GLOBAL_DESKTOP_LOCK = threading.Lock()


def _now_ms() -> float:
    return time.perf_counter() * 1000.0


def validate_step_policy(
    step_name: str,
    target_query: str,
    requires_approval: bool,
) -> Tuple[bool, str, bool]:
    """
    Validate allowed step name, target grammar, and non-downgradeable approval policy.
    Returns (ok, reason, effective_requires_approval).
    """
    if step_name not in ALLOWED_STEP_NAMES:
        return False, f"disallowed_step:{step_name}", bool(requires_approval)
    q_norm = normalize_ocr_text(target_query)
    if step_name == "refresh_list":
        if q_norm not in _REFRESH_TARGETS:
            return False, f"disallowed_target_for_refresh:{target_query}", bool(requires_approval)
        return True, "", bool(requires_approval)
    if step_name == "select_draft":
        if not _DRAFT_TARGET_RE.fullmatch(q_norm):
            return False, f"disallowed_target_for_select_draft:{target_query}", bool(requires_approval)
        return True, "", bool(requires_approval)
    if step_name == "open_preview":
        if q_norm not in _PREVIEW_TARGETS:
            return False, f"disallowed_target_for_open_preview:{target_query}", True
        # Policy invariant: open_preview ALWAYS requires single-action approval!
        return True, "", True
    return False, f"disallowed_step:{step_name}", bool(requires_approval)


def parse_draft_letter_from_query(target_query: str) -> Optional[str]:
    q_norm = normalize_ocr_text(target_query)
    m = _DRAFT_TARGET_RE.fullmatch(q_norm)
    return m.group(1).upper() if m else None


@dataclass(frozen=True)
class ApprovalBinding:
    task_id: str
    revision: int
    window_id: str
    frame_id: str
    observation_seq: int
    step_name: str
    target_query: str
    expires_at_ms: Optional[float] = None


@dataclass
class LocalActionRequest:
    call_id: str
    step_name: str
    action: str
    target_query: str
    point_norm: Dict[str, float]
    point_px: Tuple[int, int]
    version: TaskVersion
    observation_seq: int
    requires_approval: bool = False
    approval_token: str = ""
    approval_binding: Optional[ApprovalBinding] = None
    target_bounds_norm: Optional[Dict[str, float]] = None
    allowed_region_norm: Optional[Tuple[float, float, float, float]] = None
    expected_pid: Optional[int] = None
    expected_hwnd: Optional[int] = None
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class CommitOutcome:
    ok: bool
    stage: ActionStage
    record: SideEffectRecord
    reason: str = ""
    commit_ts_ms: Optional[float] = None
    input_ack_ts_ms: Optional[float] = None


ApprovalChecker = Callable[[LocalActionRequest], bool]
InputDispatcher = Callable[[LocalActionRequest], Tuple[bool, str]]
FocusChecker = Callable[[str], bool]
PointOcclusionChecker = Callable[[Tuple[int, int], Optional[Dict[str, float]], int, int], Tuple[bool, str]]


class LocalStepExecutor:
    """
    Level-3 single-desktop executor serialized with `ObservationHub`.

    Safety invariants at the commit boundary:
    - Slow approval checks run OUTSIDE both `_GLOBAL_DESKTOP_LOCK` and `hub._cond`
      so concurrent cancel/estop/focus-loss/revision/window updates NEVER block or slip past!
    - Final check reads the authoritative latest observation from `hub` (never trusts caller hints).
    - Cross-instance `_GLOBAL_DESKTOP_LOCK` prevents concurrent clicks across executor instances.
    - Enforces step policy, target grammar, bounds check, PID/HWND binding, approval binding & expiry,
      and single-use redacted token consumption atomically before marking COMMITTED.
    - Dispatcher exceptions or uncertain `False` returns mark `UNKNOWN_IN_FLIGHT` and freeze the hub.
    """

    capability = BackendCapability(
        level=3,
        name="local_step_executor",
        supports_interrupt=True,
        supports_approval_hook=True,
        supports_pre_input_version_check=True,
        supports_grounding_override=True,
        supports_action_chunking=False,
    )

    def __init__(
        self,
        hub: ObservationHub,
        dispatcher: InputDispatcher,
        *,
        focus_checker: Optional[FocusChecker] = None,
        approval_checker: Optional[ApprovalChecker] = None,
        point_occlusion_checker: Optional[PointOcclusionChecker] = None,
        is_cancelled: Optional[Callable[[str, int], bool]] = None,
        bound_pid: Optional[int] = None,
        bound_hwnd: Optional[int] = None,
    ) -> None:
        self.hub = hub
        self._dispatcher = dispatcher
        self._focus_checker = focus_checker
        self._approval_checker = approval_checker
        self._point_occlusion_checker = point_occlusion_checker
        self._is_cancelled = is_cancelled
        self._bound_pid = int(bound_pid) if bound_pid is not None else None
        self._bound_hwnd = int(bound_hwnd) if bound_hwnd is not None else None
        self._records_lock = threading.Lock()
        self.records: List[SideEffectRecord] = []

    def invalidate_observation(self, obs_seq: int) -> None:
        self.hub.with_state_lock(lambda: self.hub.mark_observation_consumed_locked(int(obs_seq)))

    def _append_record(self, rec: SideEffectRecord) -> None:
        with self._records_lock:
            self.records.append(rec)

    def _abort(self, req: LocalActionRequest, reason: str) -> CommitOutcome:
        rec = SideEffectRecord(
            call_id=req.call_id,
            revision=req.version.revision,
            action=f"{req.step_name}:{req.action}",
            target={"query": req.target_query, "point_norm": req.point_norm, "point_px": list(req.point_px)},
            window_id=req.version.window_id,
            observation_id=req.version.observation_id,
            executed=False,
            ok=False,
            stage=ActionStage.ABORTED,
            error=reason,
            result_received=True,
            ts_ms=_now_ms(),
        )
        self._append_record(rec)
        return CommitOutcome(ok=False, stage=ActionStage.ABORTED, record=rec, reason=reason)

    def _check_bounds(
        self,
        req: LocalActionRequest,
        auth_obs: ObservationRecord,
        auth_target_bounds_norm: Optional[Dict[str, float]] = None,
    ) -> Optional[str]:
        if auth_obs.img_w <= 0 or auth_obs.img_h <= 0:
            return "invalid_observation_dimensions"
        px, py = int(req.point_px[0]), int(req.point_px[1])
        if not (0 <= px < auth_obs.img_w and 0 <= py < auth_obs.img_h):
            return "point_px_out_of_bounds"
        nx = float(req.point_norm.get("x", -1.0))
        ny = float(req.point_norm.get("y", -1.0))
        if not (0.0 <= nx <= 1000.0 and 0.0 <= ny <= 1000.0):
            return "point_norm_out_of_bounds"
        exp_px = (auth_obs.img_w - 1) * nx / 1000.0
        exp_py = (auth_obs.img_h - 1) * ny / 1000.0
        if abs(px - exp_px) > 3.0 or abs(py - exp_py) > 3.0:
            return "point_px_norm_mismatch"
        # Authoritative OCR bounds derived inside commit lock (NEVER trust optional caller bounds alone!)
        if auth_target_bounds_norm is None:
            return "missing_authoritative_target_bounds"
        bx = float(auth_target_bounds_norm["x"])
        by = float(auth_target_bounds_norm["y"])
        bw = float(auth_target_bounds_norm["width"])
        bh = float(auth_target_bounds_norm["height"])
        if not (bx - 2.0 <= nx <= bx + bw + 2.0 and by - 2.0 <= ny <= by + bh + 2.0):
            return "point_outside_authoritative_target_bounds"
        apx0 = bx * (auth_obs.img_w - 1) / 1000.0 - 3.0
        apy0 = by * (auth_obs.img_h - 1) / 1000.0 - 3.0
        apx1 = (bx + bw) * (auth_obs.img_w - 1) / 1000.0 + 3.0
        apy1 = (by + bh) * (auth_obs.img_h - 1) / 1000.0 + 3.0
        if not (apx0 <= px <= apx1 and apy0 <= py <= apy1):
            return "point_px_outside_authoritative_target_bounds"
        if req.allowed_region_norm is not None:
            rx0, ry0, rx1, ry1 = req.allowed_region_norm
            if not (rx0 <= nx <= rx1 and ry0 <= ny <= ry1):
                return "point_outside_allowed_region"
        return None

    def _check_approval_binding(self, req: LocalActionRequest) -> Optional[str]:
        b = req.approval_binding
        if b is None:
            return None
        if b.task_id != req.version.task_id or b.revision != req.version.revision:
            return "approval_binding_revision_mismatch"
        if b.window_id != req.version.window_id:
            return "approval_binding_window_mismatch"
        if b.frame_id != req.version.observation_id or b.observation_seq != req.observation_seq:
            return "approval_binding_observation_mismatch"
        if b.step_name != req.step_name or normalize_ocr_text(b.target_query) != normalize_ocr_text(req.target_query):
            return "approval_binding_target_mismatch"
        if b.expires_at_ms is not None and _now_ms() > b.expires_at_ms:
            return "approval_expired"
        return None

    def commit(self, req: LocalActionRequest, latest_obs: Optional[ObservationRecord] = None) -> CommitOutcome:
        """
        Verify policy, run approval outside locks, then atomically re-validate against the
        authoritative hub state under `_GLOBAL_DESKTOP_LOCK` + `hub._cond` before dispatching.
        """
        del latest_obs  # Authoritative observation is ALWAYS fetched inside hub lock; caller cannot self-attest.

        if req.action != "click":
            return self._abort(req, f"disallowed_action:{req.action}")

        # 1. Step & target policy (non-downgradeable approval requirement)
        pol_ok, pol_reason, eff_requires_approval = validate_step_policy(
            req.step_name, req.target_query, req.requires_approval
        )
        if not pol_ok:
            return self._abort(req, pol_reason)

        # 2. Pre-check approval token presence/binding and invoke slow approval_checker OUTSIDE locks!
        if eff_requires_approval:
            if not req.approval_token:
                return self._abort(req, "missing_approval_token")
            bind_err = self._check_approval_binding(req)
            if bind_err is not None:
                return self._abort(req, bind_err)
            already_used = self.hub.with_state_lock(
                lambda: self.hub.is_approval_token_used_locked(req.approval_token)
            )
            if already_used:
                return self._abort(req, "approval_token_reused")
            if self._approval_checker is None or not self._approval_checker(req):
                return self._abort(req, "approval_denied_or_expired")

        # 3. Unified atomic commit gate: cross-instance desktop lock + hub state lock
        with _GLOBAL_DESKTOP_LOCK:
            def _gate() -> Tuple[Optional[str], Optional[SideEffectRecord], Optional[float]]:
                abort_status = self.hub._abort_status_locked(
                    req.version.task_id, req.version.revision, req.version.window_id
                )
                if abort_status is not None:
                    return f"hub_aborted:{abort_status.value}", None, None
                if self._is_cancelled is not None and self._is_cancelled(req.version.task_id, req.version.revision):
                    return "cancelled_before_commit", None, None

                auth_obs = self.hub.latest_locked()
                if auth_obs is None:
                    return "no_authoritative_observation", None, None
                if auth_obs.seq != req.observation_seq:
                    return f"observation_seq_mismatch:{req.observation_seq}!={auth_obs.seq}", None, None
                if auth_obs.frame_id != req.version.observation_id:
                    return "observation_frame_id_mismatch", None, None
                if self.hub.is_observation_consumed_locked(auth_obs.seq):
                    return f"observation_invalidated:{auth_obs.seq}", None, None
                if auth_obs.task_id != req.version.task_id or auth_obs.revision != req.version.revision:
                    return "stale_observation_revision", None, None
                if auth_obs.window_id != req.version.window_id:
                    return f"window_mismatch:{auth_obs.window_id}!={req.version.window_id}", None, None

                # Trusted PID / HWND binding: NEVER let caller request override executor/hub binding,
                # and NEVER accept missing PID/HWND on the observation when a binding is configured!
                hub_pid, hub_hwnd = self.hub.active_binding_locked()
                trusted_pid = self._bound_pid if self._bound_pid is not None else hub_pid
                trusted_hwnd = self._bound_hwnd if self._bound_hwnd is not None else hub_hwnd
                if self._bound_pid is not None and hub_pid is not None and hub_pid != self._bound_pid:
                    return f"hub_pid_binding_conflict:{hub_pid}!={self._bound_pid}", None, None
                if self._bound_hwnd is not None and hub_hwnd is not None and hub_hwnd != self._bound_hwnd:
                    return f"hub_hwnd_binding_conflict:{hub_hwnd}!={self._bound_hwnd}", None, None
                if trusted_pid is not None:
                    if auth_obs.pid is None:
                        return "missing_obs_pid", None, None
                    if int(auth_obs.pid) != int(trusted_pid):
                        return f"pid_mismatch:{auth_obs.pid}!={trusted_pid}", None, None
                    if req.expected_pid is not None and int(req.expected_pid) != int(trusted_pid):
                        return f"request_pid_mismatch:{req.expected_pid}!={trusted_pid}", None, None
                if trusted_hwnd is not None:
                    if auth_obs.hwnd is None:
                        return "missing_obs_hwnd", None, None
                    if int(auth_obs.hwnd) != int(trusted_hwnd):
                        return f"hwnd_mismatch:{auth_obs.hwnd}!={trusted_hwnd}", None, None
                    if req.expected_hwnd is not None and int(req.expected_hwnd) != int(trusted_hwnd):
                        return f"request_hwnd_mismatch:{req.expected_hwnd}!={trusted_hwnd}", None, None

                if not auth_obs.is_foreground:
                    return "observation_not_foreground", None, None
                if not auth_obs.content_available:
                    return "content_not_available", None, None
                if auth_obs.effective_is_loading:
                    return "loading_overlay_active", None, None

                # Independently re-locate `req.target_query` inside `auth_obs.ocr_lines`!
                # Never trust caller-supplied optional `target_bounds_norm` or click coordinates alone.
                t_status, t_payload = locate_unique_target(
                    req.target_query,
                    auth_obs.ocr_lines,
                    auth_obs.img_w,
                    auth_obs.img_h,
                    require_exact_match=True,
                    allowed_region_norm=req.allowed_region_norm,
                )
                if t_status != "unique":
                    return f"authoritative_target_{t_status}:{req.target_query}", None, None
                auth_bounds = t_payload.get("bounds")
                if not isinstance(auth_bounds, dict):
                    return "missing_authoritative_target_bounds", None, None

                bounds_err = self._check_bounds(req, auth_obs, auth_target_bounds_norm=auth_bounds)
                if bounds_err is not None:
                    return bounds_err, None, None

                if self._focus_checker is not None and not self._focus_checker(req.version.window_id):
                    return "focus_lost_at_commit", None, None

                if self._point_occlusion_checker is not None:
                    occ, occ_reason = self._point_occlusion_checker(
                        req.point_px, auth_bounds, auth_obs.img_w, auth_obs.img_h
                    )
                    if occ:
                        return f"target_point_occluded:{occ_reason or 'foreign_window'}", None, None

                # Re-verify approval binding, expiry & single-use consumption inside commit lock!
                if eff_requires_approval:
                    if not req.approval_token:
                        return "missing_approval_token", None, None
                    bind_err2 = self._check_approval_binding(req)
                    if bind_err2 is not None:
                        return bind_err2, None, None
                    if self.hub.is_approval_token_used_locked(req.approval_token):
                        return "approval_token_reused", None, None
                    self.hub.mark_approval_token_used_locked(req.approval_token)

                # Point-of-no-return: consume observation & register COMMITTED atomically!
                req.meta["authoritative_target_bounds"] = dict(auth_bounds)
                commit_ts = _now_ms()
                self.hub.mark_observation_consumed_locked(auth_obs.seq)
                rec = SideEffectRecord(
                    call_id=req.call_id,
                    revision=req.version.revision,
                    action=f"{req.step_name}:{req.action}",
                    target={"query": req.target_query, "point_norm": req.point_norm, "point_px": list(req.point_px)},
                    window_id=req.version.window_id,
                    observation_id=req.version.observation_id,
                    executed=True,
                    ok=False,
                    stage=ActionStage.COMMITTED,
                    ts_ms=commit_ts,
                )
                return None, rec, commit_ts

            err_reason, rec, commit_ts = self.hub.with_state_lock(_gate)
            if err_reason is not None or rec is None:
                return self._abort(req, err_reason or "commit_rejected")

            self._append_record(rec)

            # 4. Dispatch outside hub._cond (so external cancel/publish won't block) while holding desktop lock.
            try:
                ok, err = self._dispatcher(req)
            except Exception as exc:
                err_msg = f"dispatch_exception:{type(exc).__name__}:{exc}"
                rec.stage = ActionStage.UNKNOWN_IN_FLIGHT
                rec.error = err_msg
                rec.result_received = False
                self.hub.freeze_unknown_in_flight(err_msg)
                return CommitOutcome(
                    ok=False,
                    stage=ActionStage.UNKNOWN_IN_FLIGHT,
                    record=rec,
                    reason=err_msg,
                    commit_ts_ms=commit_ts,
                )

            ack_ts = _now_ms()
            if ok:
                rec.ok = True
                rec.error = None
                rec.result_received = True
                rec.stage = ActionStage.APPLIED
                return CommitOutcome(
                    ok=True,
                    stage=ActionStage.APPLIED,
                    record=rec,
                    reason="",
                    commit_ts_ms=commit_ts,
                    input_ack_ts_ms=ack_ts,
                )

            # Explicit non-dispatch proof uses "not_sent:" prefix; anything else is treated as uncertain!
            err_str = str(err or "dispatch_returned_false")
            if err_str.startswith("not_sent:"):
                rec.executed = False
                rec.ok = False
                rec.error = err_str
                rec.result_received = True
                rec.stage = ActionStage.ABORTED
                return CommitOutcome(
                    ok=False,
                    stage=ActionStage.ABORTED,
                    record=rec,
                    reason=err_str,
                    commit_ts_ms=commit_ts,
                    input_ack_ts_ms=ack_ts,
                )

            rec.executed = True
            rec.ok = False
            rec.error = err_str
            rec.result_received = True
            rec.stage = ActionStage.UNKNOWN_IN_FLIGHT
            self.hub.freeze_unknown_in_flight(err_str)
            return CommitOutcome(
                ok=False,
                stage=ActionStage.UNKNOWN_IN_FLIGHT,
                record=rec,
                reason=err_str,
                commit_ts_ms=commit_ts,
                input_ack_ts_ms=ack_ts,
            )
