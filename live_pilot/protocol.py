"""Core protocol types, 8-state task machine, action stages, version locks, and evidence models."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Set


class TaskState(str, Enum):
    CREATED = "created"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


TERMINAL_STATES: Set[TaskState] = {
    TaskState.CANCELLED,
    TaskState.SUCCEEDED,
    TaskState.FAILED,
}


ALLOWED_TRANSITIONS: Dict[TaskState, Set[TaskState]] = {
    TaskState.CREATED: {
        TaskState.RUNNING,
        TaskState.PAUSED,
        TaskState.CANCELLING,
        TaskState.FAILED,
    },
    TaskState.RUNNING: {
        TaskState.WAITING_APPROVAL,
        TaskState.PAUSED,
        TaskState.CANCELLING,
        TaskState.SUCCEEDED,
        TaskState.FAILED,
    },
    TaskState.WAITING_APPROVAL: {
        TaskState.RUNNING,
        TaskState.PAUSED,
        TaskState.CANCELLING,
        TaskState.FAILED,
    },
    TaskState.PAUSED: {
        TaskState.RUNNING,
        TaskState.CANCELLING,
        TaskState.FAILED,
    },
    TaskState.CANCELLING: {
        TaskState.CANCELLED,
        TaskState.FAILED,
    },
    TaskState.CANCELLED: set(),
    TaskState.SUCCEEDED: set(),
    TaskState.FAILED: set(),
}


class PauseReason(str, Enum):
    AGENT_REQUESTED = "agent_requested"
    FOCUS_LOST = "focus_lost"
    TARGET_CHANGED_AFTER_APPROVAL = "target_changed_after_approval"
    USER_TAKEOVER = "user_takeover"
    EMERGENCY_STOP = "emergency_stop"


LOCAL_ONLY_RESUME_REASONS: Set[PauseReason] = {
    PauseReason.USER_TAKEOVER,
    PauseReason.EMERGENCY_STOP,
}


class ActionStage(str, Enum):
    """Explicit lifecycle stage separating pre-checked, committed/in-flight, applied, and aborted actions."""

    PENDING = "pending"
    COMMITTED = "committed"
    APPLIED = "applied"
    ABORTED = "aborted"
    UNKNOWN_IN_FLIGHT = "unknown_in_flight"


@dataclass(frozen=True)
class TaskVersion:
    """Four-tuple version lock attached to every observation, approval, and action."""

    task_id: str
    revision: int
    window_id: str = ""
    observation_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "revision": self.revision,
            "window_id": self.window_id,
            "observation_id": self.observation_id,
        }


@dataclass
class SideEffectRecord:
    call_id: str
    revision: int
    action: str
    target: Dict[str, Any]
    window_id: str
    observation_id: str
    executed: bool
    ok: bool
    stage: ActionStage = ActionStage.PENDING
    pixel_changed: Optional[bool] = None
    error: Optional[str] = None
    timed_out: bool = False
    result_received: bool = False
    ts_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "call_id": self.call_id,
            "revision": self.revision,
            "action": self.action,
            "target": self.target,
            "window_id": self.window_id,
            "observation_id": self.observation_id,
            "stage": self.stage.value,
            "executed": self.executed,
            "ok": self.ok,
            "pixel_changed": self.pixel_changed,
            "error": self.error,
            "timed_out": self.timed_out,
            "result_received": self.result_received,
            "ts_ms": round(self.ts_ms, 3),
        }


@dataclass
class ApprovalRequest:
    request_id: str
    call_id: str
    task_id: str
    revision: int
    window_id: str
    observation_id: str
    action: str
    target: Dict[str, Any]
    source: str
    resolved: bool = False
    allowed: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "request_id": self.request_id,
            "call_id": self.call_id,
            "task_id": self.task_id,
            "revision": self.revision,
            "window_id": self.window_id,
            "observation_id": self.observation_id,
            "action": self.action,
            "target": self.target,
            "source": self.source,
            "resolved": self.resolved,
            "allowed": self.allowed,
        }


@dataclass
class EvidenceReport:
    """Explicitly separates pixel change, protocol completeness, and semantic goal achievement."""

    goal_achieved: bool
    pixel_changed_observed: bool
    communication_integrity: str  # "complete" | "incomplete_missing_tool_result" | "timeout_occurred" | "unknown_in_flight"
    window_snapshot: Dict[str, Any] = field(default_factory=dict)
    unfinished: List[str] = field(default_factory=list)
    semantic_wrong_clicks: int = 0
    duplicate_click_avoided: bool = False
    notes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "goal_achieved": self.goal_achieved,
            "pixel_changed_observed": self.pixel_changed_observed,
            "communication_integrity": self.communication_integrity,
            "window_snapshot": self.window_snapshot,
            "unfinished": list(self.unfinished),
            "semantic_wrong_clicks": self.semantic_wrong_clicks,
            "duplicate_click_avoided": self.duplicate_click_avoided,
            "notes": list(self.notes),
        }
