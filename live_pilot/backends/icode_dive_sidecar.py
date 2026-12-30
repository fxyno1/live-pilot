"""
Backend A: iCode Dive Sidecar Adapter (Level 2 capability, Phase 0B.1 hardened)
- Uses the configured iCode Dive sidecar executable
- Binds every reader thread and session to immutable (proc_generation, session_id, task_id, revision)
- Rotates session on update_task so late events from pre-update turns are deterministically isolated & dropped
- Exposes is_callback_thread() and is_active() so terminal teardown never deadlocks on stdout reader thread
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..paths import configured_path, installed_exe
from ..backend import (
    BackendCapability,
    ExecutionBackend,
    GroundingProvider,
    HostEventCallbacks,
)

DEFAULT_SIDECAR_EXE = configured_path(
    "LIVE_PILOT_SIDECAR", installed_exe("iCode Dive/resources/sidecar/icode-dive-sidecar.exe")
)


class ICodeDiveSidecarBackend(ExecutionBackend):
    """ExecutionBackend backed by the untouched iCode Dive Go sidecar over NDJSON stdio."""

    def __init__(
        self,
        data_dir: Path,
        sidecar_exe: Path = DEFAULT_SIDECAR_EXE,
        provider: str = "mock",
        model: str = "mock-live",
        bridge: str = "mock",
        enable_mock_provider: bool = True,
        region: str = "",
        workspace_id: str = "",
        min_action_interval: Optional[str] = None,
        grounding_mode: Optional[str] = None,
        grounding_url: Optional[str] = None,
        grounding_model: Optional[str] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.sidecar_exe = Path(sidecar_exe)
        self.provider = provider
        self.model = model
        self.bridge = bridge
        self.enable_mock_provider = enable_mock_provider
        self.region = region
        self.workspace_id = workspace_id
        self.min_action_interval = min_action_interval
        self.grounding_mode = grounding_mode
        self.grounding_url = grounding_url
        self.grounding_model = grounding_model

        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._proc_generation: int = 0
        self._rpc_id = 0
        self._pending: Dict[int, "queue.Queue[Dict[str, Any]]"] = {}
        self._session_id: Optional[str] = None
        self._stopping_session_id: Optional[str] = None
        self._task_id: Optional[str] = None
        self._revision: int = 1
        self._active_cmd_task_id: Optional[str] = None
        self._latest_cmd_rev: int = 0
        self._frozen_cmd_rev: int = 0
        # Maps active session_id -> immutable (proc_generation, task_id, revision)
        self._session_bindings: Dict[str, Tuple[int, str, int]] = {}
        self._callbacks: Optional[HostEventCallbacks] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self.observed_events: List[Dict[str, Any]] = []
        self.dropped_stale_events: int = 0
        self.ready_event = threading.Event()
        self.closed_event = threading.Event()

    @property
    def capability(self) -> BackendCapability:
        return BackendCapability(
            level=2,
            name="icode-dive-sidecar",
            supports_interrupt=True,
            supports_approval_hook=True,
            supports_pre_input_version_check=False,
            supports_grounding_override=True,
            supports_action_chunking=False,
        )

    def is_active(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def is_callback_thread(self) -> bool:
        return self._reader_thread is not None and threading.current_thread() is self._reader_thread

    def _build_start_params(self) -> Dict[str, Any]:
        start_params: Dict[str, Any] = {
            "provider": self.provider,
            "model": self.model,
            "outputAudio": False,
            "video": {"enabled": True, "fps": 1},
        }
        if self.provider != "mock":
            start_params["vadMode"] = "manual"
        if self.region:
            start_params["region"] = self.region
        if self.workspace_id:
            start_params["workspaceId"] = self.workspace_id
        return start_params

    def _spawn(self, policy: str) -> int:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        cmd: List[str] = [
            str(self.sidecar_exe),
            "--bridge", self.bridge,
            "--policy", policy,
            "--data-dir", str(self.data_dir),
        ]
        if self.enable_mock_provider:
            cmd.append("--enable-mock-provider")
        if self.min_action_interval:
            cmd += ["--min-action-interval", self.min_action_interval]
        if self.grounding_mode:
            cmd += ["--grounding-mode", self.grounding_mode]
        if self.grounding_url:
            cmd += ["--grounding-url", self.grounding_url]
        if self.grounding_model:
            cmd += ["--grounding-model", self.grounding_model]

        env = os.environ.copy()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )
        with self._lock:
            self._proc_generation += 1
            gen = self._proc_generation
            self._proc = proc
            self.ready_event.clear()
            self.closed_event.clear()

        self._reader_thread = threading.Thread(target=self._read_stdout, args=(proc, gen), daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, args=(proc,), daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()
        return gen

    def _read_stdout(self, proc: subprocess.Popen[str], bound_gen: int) -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except Exception:
                continue
            if "id" in msg and msg["id"] is not None:
                req_id = int(msg["id"])
                with self._lock:
                    if bound_gen != self._proc_generation:
                        continue
                    q = self._pending.pop(req_id, None)
                if q is not None:
                    q.put(msg)
            elif msg.get("method") == "live.event":
                params = msg.get("params") or {}
                self.observed_events.append(params)
                self._dispatch_live_event(params, proc_gen=bound_gen)

    def _read_stderr(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stderr is not None
        for _ in proc.stderr:
            pass

    def _dispatch_live_event(self, ev: Dict[str, Any], proc_gen: Optional[int] = None) -> None:
        ev_sid = str(ev.get("sessionId") or "")
        et = ev.get("type")

        with self._lock:
            if proc_gen is not None and proc_gen != self._proc_generation:
                self.dropped_stale_events += 1
                return
            if et == "closed" and ev_sid and (ev_sid == self._session_id or ev_sid == self._stopping_session_id):
                self.closed_event.set()
            active_sid = self._session_id
            # Require strict sessionId match so late events from rotated/closed sessions never leak!
            if not active_sid or not ev_sid or ev_sid != active_sid:
                if not (et == "closed" and ev_sid == self._stopping_session_id):
                    self.dropped_stale_events += 1
                return
            binding = self._session_bindings.get(active_sid)
            if binding is not None:
                bound_gen, bound_task_id, bound_rev = binding
                if proc_gen is not None and proc_gen != bound_gen:
                    self.dropped_stale_events += 1
                    return
            else:
                if self._task_id is None:
                    self.dropped_stale_events += 1
                    return
                bound_task_id = self._task_id
                bound_rev = self._revision
            cb = self._callbacks

        if et == "state" and ev.get("state") in ("ready", "listening", "idle"):
            self.ready_event.set()
        elif et == "closed":
            self.closed_event.set()

        if cb is None or not bound_task_id:
            return

        if et == "approval_request":
            cb.on_approval_request(
                {
                    "task_id": bound_task_id,
                    "revision": bound_rev,
                    "request_id": ev.get("requestId"),
                    "call_id": ev.get("callId"),
                    "action": ev.get("name"),
                    "target": ev.get("input") or {},
                }
            )
        elif et == "tool_call":
            if ev.get("name") == "done":
                summary = ""
                if isinstance(ev.get("arguments"), dict):
                    summary = str(ev["arguments"].get("summary", ""))
                cb.on_backend_done(bound_task_id, bound_rev, summary)
        elif et == "tool_result":
            cb.on_tool_result(
                {
                    "task_id": bound_task_id,
                    "revision": bound_rev,
                    "call_id": ev.get("callId"),
                    "action": ev.get("name"),
                    "ok": bool(ev.get("ok", False)),
                    "executed": ev.get("status") in ("executed", "verified"),
                    "pixel_changed": ev.get("changed"),
                    "error": ev.get("error"),
                }
            )
        elif et == "error":
            cb.on_backend_error(
                bound_task_id,
                bound_rev,
                str(ev.get("message", "sidecar_error")),
                not bool(ev.get("retryable", False)),
            )

    def _write_rpc_locked(self, method: str, params: Optional[Dict[str, Any]] = None) -> "queue.Queue[Dict[str, Any]]":
        """Must be called while holding self._lock. Writes JSON-RPC frame to sidecar stdin and registers response queue."""
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("sidecar process is not running")
        self._rpc_id += 1
        req_id = self._rpc_id
        q: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._pending[req_id] = q
        payload: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        return q

    def _await_rpc_response(self, method: str, q: "queue.Queue[Dict[str, Any]]", timeout: float) -> Dict[str, Any]:
        """Must be called OUTSIDE self._lock so waiting on sidecar reply never blocks emergency stop or callbacks."""
        msg = q.get(timeout=timeout)
        if "error" in msg and msg["error"] is not None:
            raise RuntimeError(f"sidecar RPC error in {method}: {msg['error']}")
        return msg.get("result", {})

    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 10.0) -> Dict[str, Any]:
        with self._lock:
            q = self._write_rpc_locked(method, params)
        return self._await_rpc_response(method, q, timeout)

    def _rpc_guarded(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: float = 10.0,
        *,
        guard_task_id: str,
        guard_revision: int,
        guard_session_id: Optional[str] = None,
        allow_frozen: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Atomically performs the final version/session check AND writes the RPC frame under the
        SAME self._lock critical section, then releases self._lock before waiting for the RPC reply.
        Returns None (without writing anything) if superseded/frozen before write.
        """
        use_instance_mock = "_rpc" in self.__dict__
        with self._lock:
            if self._is_stale_command_locked(guard_task_id, guard_revision, allow_frozen=allow_frozen):
                return None
            if guard_session_id is not None and self._session_id != guard_session_id:
                return None
            if use_instance_mock:
                return self._rpc(method, params, timeout=timeout)
            q = self._write_rpc_locked(method, params)
        return self._await_rpc_response(method, q, timeout)

    def _is_stale_command_locked(self, task_id: str, revision: int, allow_frozen: bool = False) -> bool:
        if self._active_cmd_task_id is not None and task_id != self._active_cmd_task_id:
            return True
        if revision < self._latest_cmd_rev:
            return True
        if not allow_frozen and revision <= self._frozen_cmd_rev:
            return True
        return False

    def _wait_ready_or_closed(self, timeout: float = 15.0) -> bool:
        """Wait for ready_event while aborting early if closed_event fires (e.g. transient WS EOF)."""
        import time as _time
        deadline = _time.monotonic() + timeout
        while _time.monotonic() < deadline:
            if self.ready_event.is_set():
                return True
            if self.closed_event.is_set():
                return False
            self.ready_event.wait(timeout=0.05)
        return self.ready_event.is_set()

    def _start_bound_session(self, task_id: str, revision: int, gen: int, has_real_proc: bool) -> Optional[str]:
        """Start and bind a session with 1 automatic retry on transient real-provider WS connect EOF."""
        import time as _time
        attempts = 2 if (has_real_proc and self.provider != "mock") else 1
        last_err = "iCode Dive sidecar session did not become ready"
        for attempt in range(attempts):
            with self._lock:
                if has_real_proc:
                    self.ready_event.clear()
                    self.closed_event.clear()

            res = self._rpc_guarded(
                "live.start",
                self._build_start_params(),
                guard_task_id=task_id,
                guard_revision=revision,
            )
            if res is None:
                return None
            new_sid = str(res.get("sessionId") or f"live_rev_{revision}")

            with self._lock:
                if self._is_stale_command_locked(task_id, revision):
                    stale_sid = new_sid
                    self._stopping_session_id = stale_sid
                else:
                    stale_sid = None
                    self._session_id = new_sid
                    self._session_bindings[new_sid] = (gen, task_id, revision)

            if stale_sid is not None:
                try:
                    self._rpc("live.stop", {"sessionId": stale_sid}, timeout=2.0)
                except Exception:
                    pass
                with self._lock:
                    if self._stopping_session_id == stale_sid:
                        self._stopping_session_id = None
                return None

            if not has_real_proc:
                return new_sid

            if self._wait_ready_or_closed(timeout=15.0):
                return new_sid

            last_err = "sidecar session closed before ready (transient connect EOF)" if self.closed_event.is_set() else "sidecar session ready timeout"
            with self._lock:
                if self._session_id == new_sid:
                    self._session_id = None
                self._session_bindings.pop(new_sid, None)
            try:
                self._rpc("live.stop", {"sessionId": new_sid}, timeout=2.0)
            except Exception:
                pass
            if attempt + 1 < attempts:
                _time.sleep(0.6)

        raise TimeoutError(last_err)

    def _rotate_session_and_send(self, task_id: str, revision: int, text: str) -> None:
        """
        Rotate to a fresh realtime session bound to (proc_gen, task_id, revision).
        Every version-sensitive RPC (live.start, live.text) combines its final version check and
        frame write inside the same self._lock critical section, while awaiting replies unlocked.
        """
        with self._lock:
            if self._is_stale_command_locked(task_id, revision):
                return
            self._latest_cmd_rev = revision
            old_sid = self._session_id
            self._stopping_session_id = old_sid
            self._session_id = None
            if old_sid:
                self._session_bindings.pop(old_sid, None)
            self._task_id = task_id
            self._revision = revision
            gen = self._proc_generation
            has_real_proc = self._proc is not None

        if old_sid:
            try:
                self._rpc("live.stop", {"sessionId": old_sid}, timeout=3.0)
            except Exception:
                pass

        with self._lock:
            self._stopping_session_id = None

        new_sid = self._start_bound_session(task_id, revision, gen, has_real_proc)
        if new_sid is None:
            return
        if has_real_proc and self.provider != "mock":
            import time as _time
            _time.sleep(1.1)

        # Atomic check + stdin write under self._lock; awaits RPC reply outside self._lock
        self._rpc_guarded(
            "live.text",
            {"sessionId": new_sid, "text": text},
            guard_task_id=task_id,
            guard_revision=revision,
            guard_session_id=new_sid,
        )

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
        with self._lock:
            self._task_id = task_id
            self._revision = revision
            self._active_cmd_task_id = task_id
            self._latest_cmd_rev = revision
            self._frozen_cmd_rev = 0
            self._callbacks = callbacks
            self._session_id = None
            self._stopping_session_id = None
            self._session_bindings.clear()
            self.observed_events = []

        gen = self._spawn(policy=policy)
        self._rpc("ping")

        has_real_proc = self._proc is not None
        sid = self._start_bound_session(task_id, revision, gen, has_real_proc=has_real_proc)
        if sid is None:
            return
        if self.provider != "mock" and has_real_proc:
            import time as _time
            _time.sleep(1.1)
        self._rpc_guarded(
            "live.text",
            {"sessionId": sid, "text": goal},
            guard_task_id=task_id,
            guard_revision=revision,
            guard_session_id=sid,
        )

    def update_task(self, task_id: str, revision: int, goal: str, constraints: Optional[List[str]] = None) -> None:
        text = goal
        if constraints:
            text = f"{goal} (约束: {'; '.join(constraints)})"
        self._rotate_session_and_send(task_id, revision, text)

    def pause_task(self, task_id: str, revision: int, reason: str) -> None:
        with self._lock:
            if self._is_stale_command_locked(task_id, revision, allow_frozen=True):
                return
            self._latest_cmd_rev = max(self._latest_cmd_rev, revision)
            self._frozen_cmd_rev = max(self._frozen_cmd_rev, revision)
            self._revision = revision
            sid = self._session_id
        if sid:
            try:
                self._rpc("live.interrupt", {"sessionId": sid}, timeout=3.0)
            except Exception:
                pass

    def resume_task(
        self,
        task_id: str,
        revision: int,
        goal: Optional[str] = None,
        constraints: Optional[List[str]] = None,
        resume_context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Rotate to a brand-new session on resume so late events (e.g. pre-pause done) from the old
        session can NEVER affect the resumed task, and send explicit continuation instructions with
        current window state and completed actions so finished steps are not repeated.
        """
        parts: List[str] = []
        if goal:
            parts.append(f"继续任务目标：{goal}")
        else:
            parts.append("继续执行当前未完成任务")
        if constraints:
            parts.append(f"约束：{'; '.join(constraints)}")
        if resume_context:
            done_acts = resume_context.get("already_executed_actions") or []
            if done_acts:
                parts.append(f"已完成动作（不要重复执行）：{json.dumps(done_acts, ensure_ascii=False)}")
            win_st = resume_context.get("window_state")
            if win_st:
                parts.append(f"当前窗口状态：{json.dumps(win_st, ensure_ascii=False)}")
            rem = resume_context.get("remaining_steps") or []
            if rem:
                parts.append(f"待完成检查项：{'; '.join(rem)}")
        parts.append("请基于当前画面继续完成剩余步骤，不要重复已完成动作。")
        self._rotate_session_and_send(task_id, revision, "；".join(parts))

    def interrupt(self, task_id: str, revision: int, reason: str) -> None:
        with self._lock:
            if self._is_stale_command_locked(task_id, revision, allow_frozen=True):
                return
            self._latest_cmd_rev = max(self._latest_cmd_rev, revision)
            if reason != "task_updated":
                self._frozen_cmd_rev = max(self._frozen_cmd_rev, revision)
            self._revision = revision
            sid = self._session_id
        if sid:
            try:
                self._rpc("live.interrupt", {"sessionId": sid}, timeout=3.0)
            except Exception:
                pass

    def resolve_approval(self, request_id: str, allow: bool) -> None:
        try:
            self._rpc("confirm.response", {"requestId": request_id, "allow": allow}, timeout=3.0)
        except Exception:
            pass

    def stop_task(self, task_id: str, timeout_sec: float = 3.0) -> bool:
        with self._lock:
            self._latest_cmd_rev += 1
            self._frozen_cmd_rev = max(self._frozen_cmd_rev, self._latest_cmd_rev)
            sid = self._session_id
            self._stopping_session_id = sid
            self._session_id = None
            self._session_bindings.clear()
            proc = self._proc
            if sid:
                self.closed_event.clear()

        if proc is None:
            return True

        rpc_ok = False
        try:
            if sid:
                self._rpc("live.stop", {"sessionId": sid}, timeout=timeout_sec)
                rpc_ok = True
            else:
                rpc_ok = True
        except Exception:
            rpc_ok = False

        closed_seen = self.closed_event.wait(timeout=min(1.5, timeout_sec)) if (rpc_ok and sid) else rpc_ok

        with self._lock:
            self._proc = None

        exited = True
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            exited = False
            proc.kill()
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        finally:
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
        return bool(rpc_ok and closed_seen and exited)
