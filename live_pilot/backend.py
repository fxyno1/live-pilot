"""Decoupled backend abstractions + reserved extension points for local Grounding and realtime decision."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class BackendCapability:
    """Declares what level of底层 interception a backend actually supports."""

    level: int  # 1 = session control, 2 = pre-action approval gate, 3 = pre-input version & window check
    name: str
    supports_interrupt: bool = True
    supports_approval_hook: bool = False
    supports_pre_input_version_check: bool = False
    supports_grounding_override: bool = False
    supports_action_chunking: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level,
            "name": self.name,
            "supports_interrupt": self.supports_interrupt,
            "supports_approval_hook": self.supports_approval_hook,
            "supports_pre_input_version_check": self.supports_pre_input_version_check,
            "supports_grounding_override": self.supports_grounding_override,
            "supports_action_chunking": self.supports_action_chunking,
        }


@dataclass
class GroundingResult:
    """Output contract for future fast local UIA / CDP / dedicated Grounding models."""

    ok: bool
    x_norm: Optional[float] = None  # 0..1000 normalized X
    y_norm: Optional[float] = None  # 0..1000 normalized Y
    confidence: float = 0.0
    source: str = ""  # "cdp" | "uia" | "local_grounder" | "cloud_grounder"
    elapsed_ms: float = 0.0
    error: Optional[str] = None


class GroundingProvider(ABC):
    """Reserved extension point: fast local or cloud coordinate grounding decoupled from planner."""

    @abstractmethod
    def locate(self, query: str, window_meta: Dict[str, Any], frame_bytes: Optional[bytes] = None) -> GroundingResult:
        raise NotImplementedError


class RealtimeDecisionBackend(ABC):
    """Reserved extension point: future independent parallel real-time visual decision engine."""

    @abstractmethod
    def on_frame(self, observation_id: str, window_meta: Dict[str, Any], frame_bytes: bytes) -> None:
        raise NotImplementedError

    @abstractmethod
    def on_partial_transcript(self, revision: int, text: str, is_final: bool) -> None:
        raise NotImplementedError


@dataclass
class WindowSnapshot:
    """Independent ground-truth window state returned by WindowObserver (separate from executor)."""

    window_id: str
    app_name: str
    title: str
    observation_id: str
    is_foreground: bool = True
    latest_event_seq: int = 0
    state: Dict[str, Any] = field(default_factory=dict)
    events: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "window_id": self.window_id,
            "app_name": self.app_name,
            "title": self.title,
            "observation_id": self.observation_id,
            "is_foreground": self.is_foreground,
            "latest_event_seq": self.latest_event_seq,
            "state": dict(self.state),
        }


class WindowObserver(ABC):
    """Independent observer used to verify focus, observation freshness, and task completion evidence."""

    @abstractmethod
    def get_snapshot(self) -> WindowSnapshot:
        raise NotImplementedError

    @abstractmethod
    def evaluate_goal(
        self,
        goal_spec: Dict[str, Any],
        snapshot: WindowSnapshot,
        since_event_seq: int = 0,
    ) -> Tuple[bool, List[str], int, List[str]]:
        """
        Evaluate whether goal_spec is satisfied using ONLY events with seq > since_event_seq
        (preventing cross-task / stale-revision evidence pollution while preserving full audit log).
        Returns: (goal_achieved, unfinished_items, semantic_wrong_clicks, notes)
        """
        raise NotImplementedError


class HostEventCallbacks:
    """Callbacks invoked by an ExecutionBackend into the single-instance LivePilotHost."""

    def __init__(
        self,
        on_action_request: Callable[[Dict[str, Any]], Dict[str, Any]],
        on_tool_result: Callable[[Dict[str, Any]], None],
        on_backend_done: Callable[[str, int, str], None],
        on_backend_error: Callable[[str, int, str, bool], None],
        on_approval_request: Callable[[Dict[str, Any]], None],
        commit_action: Optional[Callable[[str, int, str, Callable[[], None]], Dict[str, Any]]] = None,
    ) -> None:
        self.on_action_request = on_action_request
        self.on_tool_result = on_tool_result
        self.on_backend_done = on_backend_done
        self.on_backend_error = on_backend_error
        self.on_approval_request = on_approval_request
        self.commit_action = commit_action


class ExecutionBackend(ABC):
    """Pluggable execution backend contract (iCode Dive sidecar, Race Harness, or future parallel backend)."""

    @property
    @abstractmethod
    def capability(self) -> BackendCapability:
        raise NotImplementedError

    @abstractmethod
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
        raise NotImplementedError

    @abstractmethod
    def update_task(self, task_id: str, revision: int, goal: str, constraints: Optional[List[str]] = None) -> None:
        raise NotImplementedError

    @abstractmethod
    def pause_task(self, task_id: str, revision: int, reason: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def resume_task(
        self,
        task_id: str,
        revision: int,
        goal: Optional[str] = None,
        constraints: Optional[List[str]] = None,
        resume_context: Optional[Dict[str, Any]] = None,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def interrupt(self, task_id: str, revision: int, reason: str) -> None:
        raise NotImplementedError

    @abstractmethod
    def resolve_approval(self, request_id: str, allow: bool) -> None:
        raise NotImplementedError

    @abstractmethod
    def stop_task(self, task_id: str, timeout_sec: float = 3.0) -> bool:
        """Stop backend execution. Returns True ONLY when backend shutdown is confirmed."""
        raise NotImplementedError

    def is_active(self) -> bool:
        """Return True if the backend process/session is still running or unconfirmed."""
        return False

    def is_callback_thread(self) -> bool:
        """Return True if current thread is the backend's own stdout/event reader thread."""
        return False

    def release_own_inputs(self) -> List[str]:
        """Software emergency stop hook: release ONLY keys/buttons pressed by this backend."""
        return []
