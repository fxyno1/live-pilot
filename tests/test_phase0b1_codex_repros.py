"""
Phase 0B.1 Regression & True Multithreaded Interleaving Suite (from Codex 0B Review):
Every test here directly encodes a reproduction from Live-Pilot-Phase0B-Codex复核意见.md:
  1. Default Windows GBK (PYTHONUTF8=0) MCP stdio Chinese + Emoji round-trip without surrogates/mojibake
  2. P0-1a: Normal pause MUST NOT downgrade emergency_stop or user_takeover local-only resume restriction
  3. P0-1b: Updating task while PAUSED MUST NOT send live commands to backend until resumed
  4. P0-2a: Multithreaded barrier race: cancel after pre-check MUST NOT allow stale OS action after cancelled
  5. P0-2b: Duplicate call_id within (task_id, revision) MUST NOT execute twice
  6. P0-3a: Terminal done/error with hung backend Stop() MUST NOT claim shutdown_confirmed or release desktop
  7. P0-3b: local_reset_fault() while normal task is running (or backend still active) MUST be rejected
  8. P0-4: Real sidecar adapter MUST bind session/generation/revision so late events from old session/revision are dropped
  9. Cross-task evidence isolation: prior task's refresh/selection MUST NOT satisfy next task with zero actions
  10. Goal update without new goal_spec MUST invalidate stale goal_spec and report explicit unverifiable reason
  11. Multi-client isolation: request_id scoped per caller + conflict on mismatched params + non-owner mutation rejected + desktop-wide single-instance mutex
  12. Non-blocking host lock: event callback arriving before RPC return + emergency_stop while start_task is blocked MUST NOT deadlock
  13. Same app different window_id + missing observation_id in Level 3 MUST be blocked; run_host restricts 0B to mock bridge
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from live_pilot.backends.icode_dive_sidecar import ICodeDiveSidecarBackend
from live_pilot.backends.race_harness import RaceHarnessBackend, SyntheticWindowObserver
from live_pilot.host import LivePilotHost, SingleInstanceError, SingleInstanceGuard
from live_pilot.ipc import HostIPCClient, HostIPCServer


def _std_action_kwargs(obs: SyntheticWindowObserver) -> dict:
    snap = obs.get_snapshot()
    return {"observation_id": snap.observation_id}


class TestPhase0B1CodexRepros(unittest.TestCase):
    def _setup_host(self) -> tuple[LivePilotHost, RaceHarnessBackend, SyntheticWindowObserver, str]:
        obs = SyntheticWindowObserver(app_name="PilotTest.exe", window_id="hwnd_pilot_1")
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs, stop_timeout_sec=0.3)
        started = host.desktop_start_task(
            "one",
            "choose A",
            ["PilotTest.exe"],
            source="client_a",
            goal_spec={"mode": "draft_list", "selected": "A", "preview_open": False},
        )
        return host, backend, obs, started["task_id"]

    # 1. Windows default GBK (PYTHONUTF8=0) MCP Chinese + Emoji transport
    def test_01_windows_gbk_env_mcp_chinese_and_emoji_exact_roundtrip(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            desc = Path(tmp) / "host_ipc.json"
            server = HostIPCServer(host, desc)
            server.start()
            env = os.environ.copy()
            env["PYTHONUTF8"] = "0"
            env["PYTHONIOENCODING"] = "gbk"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "live_pilot.mcp_server",
                    "--descriptor",
                    str(desc),
                    "--client-name",
                    "gbk_client",
                ],
                cwd=r"E:\live-pilot",
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            try:
                goal_text = "选中「草稿 B」并检查表情 🧪🚀✨ — 不要打开预览"
                req = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "desktop_start_task",
                        "arguments": {
                            "request_id": "gbk_utf8_01",
                            "goal": goal_text,
                            "allowed_apps": ["PilotTest.exe"],
                        },
                    },
                }
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
                raw_line = proc.stdout.readline()
                self.assertTrue(raw_line, "MCP server exited without response under PYTHONUTF8=0 / GBK")
                resp = json.loads(raw_line.decode("utf-8"))
                sc = resp["result"]["structuredContent"]
                self.assertEqual(sc["state"], "running")
                tid = sc["task_id"]
                self.assertEqual(host._tasks[tid].goal, goal_text)

                # Also verify Chinese + Emoji echoed BACK over MCP stdout in desktop_update_task!
                constraint_text = "禁止点取消 🚫 只保留草稿 🧪🚀✨"
                req2 = {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "desktop_update_task",
                        "arguments": {
                            "task_id": tid,
                            "expected_revision": 1,
                            "goal": "更新后的中文目标 🎯",
                            "constraints": [constraint_text],
                        },
                    },
                }
                proc.stdin.write((json.dumps(req2, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
                raw_line2 = proc.stdout.readline()
                resp2 = json.loads(raw_line2.decode("utf-8"))
                self.assertEqual(resp2["result"]["structuredContent"]["constraints"], [constraint_text])
                host.desktop_cancel(tid)
            finally:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
                for s in (proc.stdout, proc.stderr):
                    if s:
                        s.close()
                server.stop()

    # 2. P0-1a: Normal pause must NOT downgrade emergency_stop or user_takeover
    def test_02_p0_1a_normal_pause_cannot_downgrade_emergency_stop_or_takeover(self) -> None:
        host, _b, _o, tid = self._setup_host()
        estop = host.local_emergency_stop()
        self.assertEqual(estop["pause_reason"], "emergency_stop")

        # External client calls normal pause, then update, then tries external resume
        p2 = host.desktop_pause_task(tid)
        self.assertEqual(p2["pause_reason"], "emergency_stop")
        upd = host.desktop_update_task(
            tid,
            expected_revision=p2["revision"],
            goal="choose B",
            goal_spec={"mode": "draft_list", "selected": "B", "preview_open": False},
        )
        resumed = host.desktop_resume_task(tid, expected_revision=upd["revision"])
        self.assertEqual(resumed.get("error"), "resume_denied_local_required")
        self.assertEqual(host.desktop_get_status(tid)["state"], "paused")

        # Same for user_takeover
        host.local_resume_task(tid)
        tk = host.local_user_takeover()
        p3 = host.desktop_pause_task(tid)
        self.assertEqual(p3["pause_reason"], "user_takeover")
        denied2 = host.desktop_resume_task(tid, expected_revision=p3["revision"])
        self.assertEqual(denied2.get("error"), "resume_denied_local_required")
        host.desktop_cancel(tid)

    # 3. P0-1b: Updating task while paused must NOT push live.text to backend until resumed
    def test_03_p0_1b_update_while_paused_defers_backend_sync_until_resume(self) -> None:
        host, _b, _o, tid = self._setup_host()
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            sidecar = ICodeDiveSidecarBackend(Path(tmp))
            sidecar._callbacks = host._callbacks
            sidecar._task_id = tid
            sidecar._session_id = "live_1"
            sidecar._rpc = Mock(return_value={"sessionId": "live_2"})
            host.backend = sidecar

            estop = host.local_emergency_stop()
            sidecar._rpc.reset_mock()

            upd = host.desktop_update_task(
                tid,
                expected_revision=estop["revision"],
                goal="updated goal while paused",
                goal_spec={"mode": "draft_list", "selected": "B", "preview_open": False},
            )
            self.assertEqual(upd["state"], "paused")
            self.assertTrue(upd["deferred_until_resume"])
            rpc_methods_during_pause = [c.args[0] for c in sidecar._rpc.call_args_list]
            self.assertNotIn("live.text", rpc_methods_during_pause)
            self.assertNotIn("live.start", rpc_methods_during_pause)

            # Once locally confirmed & resumed, updated goal is synced ONCE
            resumed = host.local_resume_task(tid)
            self.assertEqual(resumed["state"], "running")
            rpc_methods_after_resume = [c.args[0] for c in sidecar._rpc.call_args_list]
            self.assertEqual(rpc_methods_after_resume.count("live.text"), 1)

    # 4. P0-2a: Multithreaded barrier race between pre-check and OS execution vs cancel
    def test_04_p0_2a_barrier_between_check_and_exec_cannot_leak_action_after_cancel(self) -> None:
        host, backend, obs, tid = self._setup_host()
        entered_after_check = threading.Event()
        release_worker = threading.Event()

        assert backend.callbacks is not None
        orig_check = backend.callbacks.on_action_request

        def _intercept_after_check(payload: dict) -> dict:
            res = orig_check(payload)
            entered_after_check.set()
            release_worker.wait(timeout=2.0)
            return res

        backend.callbacks.on_action_request = _intercept_after_check
        snap = obs.get_snapshot()

        def _worker() -> None:
            backend.inject_action(
                tid,
                1,
                "click1",
                "click",
                {},
                observation_id=snap.observation_id,
                ui_effect="select",
                ui_arg="A",
            )

        th = threading.Thread(target=_worker)
        th.start()
        self.assertTrue(entered_after_check.wait(timeout=2.0))

        # Cancel while worker has already passed on_action_request but has not yet executed OS input
        cancel_res: dict = {}
        c_th = threading.Thread(target=lambda: cancel_res.update(host.desktop_cancel(tid)))
        c_th.start()
        time.sleep(0.05)
        release_worker.set()
        th.join(timeout=2.0)
        c_th.join(timeout=2.0)

        self.assertEqual(cancel_res.get("state"), "cancelled")
        # Invariant: once cancelled returned with 0 executed side_effects, OS actions MUST NOT land afterwards!
        executed_reported = [s for s in cancel_res.get("side_effects", []) if s.get("executed")]
        if len(executed_reported) == 0:
            self.assertEqual(len(backend.executed_os_actions), 0)
            self.assertIsNone(obs.get_snapshot().state["selected"])
        else:
            # Or if cancel waited for in-flight action, executed count must match what cancel reported (never silently 0 -> 1!)
            self.assertEqual(len(backend.executed_os_actions), 0, "Action paused before commit must abort on cancel")

    # 5. P0-2b: Duplicate call_id must NOT be dispatched twice
    def test_05_p0_2b_duplicate_call_id_rejected(self) -> None:
        host, backend, obs, tid = self._setup_host()
        r1 = backend.inject_action(tid, 1, "same_call", "click", {}, **_std_action_kwargs(obs))
        r2 = backend.inject_action(tid, 1, "same_call", "click", {}, **_std_action_kwargs(obs))
        self.assertTrue(r1["allow"])
        self.assertFalse(r2["allow"])
        self.assertEqual(len(backend.executed_os_actions), 1)
        host.desktop_cancel(tid)

    # 6. P0-3a & P0-3b: Done with hung Stop() keeps desktop locked; local_reset_fault rejected when active
    def test_06_p0_3_done_with_stop_hang_locks_desktop_and_reset_fault_guarded(self) -> None:
        # Running normally -> local_reset_fault MUST fail and MUST NOT allow second task!
        host, backend, obs, tid = self._setup_host()
        bad_reset = host.local_reset_fault()
        self.assertFalse(bad_reset.get("ok", True))
        second = host.desktop_start_task("other", "other", ["PilotTest.exe"], source="client_b")
        self.assertEqual(second["state"], "busy")
        self.assertEqual(host.desktop_get_status(tid)["state"], "running")

        # Now backend hangs on Stop(), task finishes via done -> shutdown NOT confirmed, desktop stays locked!
        backend.inject_action(
            tid, 1, "c_ok", "click", {}, observation_id=obs.get_snapshot().observation_id, ui_effect="select", ui_arg="A"
        )
        backend.hang_on_stop = True
        backend.inject_done(tid, 1)

        res = host.desktop_get_result(tid)
        self.assertFalse(res["backend_shutdown_confirmed"])
        next_attempt = host.desktop_start_task("next", "next", ["PilotTest.exe"], source="client_b")
        self.assertEqual(next_attempt["state"], "busy")

        # Even in fault state, while backend still reports active/unstopped, reset_fault without backend exit is refused
        still_hung_reset = host.local_reset_fault()
        self.assertFalse(still_hung_reset.get("ok", True))

        # Once backend exits, reset_fault succeeds
        backend.hang_on_stop = False
        backend.active_task_id = None
        ok_reset = host.local_reset_fault()
        self.assertTrue(ok_reset["ok"])

    # 7. P0-4: Real sidecar late events from old session/generation must be dropped
    def test_07_p0_4_sidecar_late_events_from_old_session_dropped(self) -> None:
        host, _b, _o, tid = self._setup_host()
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            sidecar = ICodeDiveSidecarBackend(Path(tmp))
            sidecar.ready_event.set()
            sidecar._callbacks = host._callbacks
            sidecar._task_id = tid
            sidecar._revision = 1
            sidecar._session_id = "live_current"
            sidecar._rpc = Mock(return_value={"sessionId": "live_rev2"})
            host.backend = sidecar

            # Update task to rev 2 -> rotates/isolates old session
            host.desktop_update_task(
                tid,
                expected_revision=1,
                goal="choose B",
                goal_spec={"mode": "draft_list", "selected": "B", "preview_open": False},
            )

            # Inject ALL 5 late event types carrying old sessionId 'live_old' or old proc_gen
            for ev in [
                {"type": "tool_call", "name": "done", "sessionId": "live_old", "callId": "old1", "arguments": {}},
                {"type": "closed", "sessionId": "live_old", "reason": "stopped"},
                {"type": "approval_request", "sessionId": "live_old", "requestId": "apr_old", "callId": "c_old", "name": "click"},
                {"type": "tool_result", "sessionId": "live_old", "callId": "c_old", "name": "click", "ok": True},
                {"type": "error", "sessionId": "live_old", "message": "old fatal", "retryable": False},
            ]:
                sidecar._dispatch_live_event(ev)
            # Also inject old proc_gen against current sessionId
            sidecar._proc_generation = 2
            sidecar._dispatch_live_event(
                {"type": "tool_call", "name": "done", "sessionId": "live_rev2", "callId": "old_gen", "arguments": {}},
                proc_gen=1,
            )
            self.assertEqual(host.desktop_get_status(tid)["state"], "running")
            self.assertGreaterEqual(sidecar.dropped_stale_events, 6)

    # 8. Cross-task evidence isolation: prior task's refresh/selection cannot pass Task 2 with 0 actions
    def test_08_cross_task_evidence_pollution_blocked(self) -> None:
        host, backend, obs, tid1 = self._setup_host()
        backend.inject_action(
            tid1, 1, "c1", "click", {}, observation_id=obs.get_snapshot().observation_id, ui_effect="refresh"
        )
        backend.inject_action(
            tid1, 1, "c2", "click", {}, observation_id=obs.get_snapshot().observation_id, ui_effect="select", ui_arg="A"
        )
        backend.inject_done(tid1, 1)
        self.assertEqual(host.desktop_get_result(tid1)["state"], "succeeded")

        # Task 2 requires refresh then select A, but immediately calls done with ZERO actions
        s2 = host.desktop_start_task(
            "two",
            "refresh then select A",
            ["PilotTest.exe"],
            source="client_a",
            goal_spec={"mode": "draft_list", "selected": "A", "preview_open": False, "require_refresh": True},
        )
        tid2 = s2["task_id"]
        backend.inject_done(tid2, 1)
        r2 = host.desktop_get_result(tid2)
        self.assertEqual(r2["state"], "failed")
        self.assertIn("refresh_required_before_select", r2["unfinished"])

        # Task 3 requires select A (already selected on screen from Task 1!), does ZERO actions -> MUST fail
        s3 = host.desktop_start_task(
            "three",
            "choose A again",
            ["PilotTest.exe"],
            source="client_a",
            goal_spec={"mode": "draft_list", "selected": "A", "preview_open": False},
        )
        tid3 = s3["task_id"]
        backend.inject_done(tid3, 1)
        r3 = host.desktop_get_result(tid3)
        self.assertEqual(r3["state"], "failed")

    # 9. Updating goal without new goal_spec invalidates stale spec and reports clear reason
    def test_09_update_goal_without_new_goal_spec_invalidates_old_spec(self) -> None:
        host, backend, obs, tid = self._setup_host()
        host.desktop_update_task(tid, expected_revision=1, goal="choose B")
        backend.inject_action(
            tid, 2, "a1", "click", {}, observation_id=obs.get_snapshot().observation_id, ui_effect="select", ui_arg="B"
        )
        backend.inject_done(tid, 2)
        res = host.desktop_get_result(tid)
        self.assertEqual(res["state"], "failed")
        # Must NOT grade against old target 'A'; must explicitly report missing updated goal_spec
        self.assertFalse(any("expected_selected:A" in u for u in res["unfinished"]))
        self.assertIn("goal_updated_without_new_goal_spec", res["unfinished"])

    # 10. Multi-client request_id scoping, parameter conflict, ownership, and desktop-wide mutex
    def test_10_multi_client_request_scoping_ownership_and_desktop_mutex(self) -> None:
        host, _b, _o, tid = self._setup_host()  # started by source='client_a', request_id='one'

        # Same client_a, same request_id='one', DIFFERENT goal -> conflict error (not silent replay!)
        conflict = host.desktop_start_task("one", "different goal", ["PilotTest.exe"], source="client_a")
        self.assertEqual(conflict.get("error"), "request_id_conflict")

        # Different client_b, same request_id='one' -> gets busy (NOT client_a's task!)
        busy_other = host.desktop_start_task("one", "different goal", ["PilotTest.exe"], source="client_b")
        self.assertEqual(busy_other["state"], "busy")
        self.assertNotIn("idempotent_replay", busy_other)

        # Non-owner client_b cannot update, pause, or cancel client_a's task (also verified over IPC!)
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            desc = Path(tmp) / "host_ipc.json"
            srv = HostIPCServer(host, desc)
            srv.start()
            try:
                ipc_b = HostIPCClient(desc, caller_id="client_b")
                self.assertEqual(
                    ipc_b.call("desktop_update_task", {"task_id": tid, "expected_revision": 1, "goal": "hijack"}).get("error"),
                    "permission_denied_not_task_owner",
                )
                self.assertEqual(
                    ipc_b.call("desktop_cancel", {"task_id": tid}).get("error"),
                    "permission_denied_not_task_owner",
                )
            finally:
                srv.stop()

        # Different profile names on the SAME desktop still block simultaneous desktop control
        g_prof1 = SingleInstanceGuard(profile_name="prof_1")
        g_prof2 = SingleInstanceGuard(profile_name="prof_2")
        g_prof1.acquire()
        try:
            with self.assertRaises(SingleInstanceError):
                g_prof2.acquire()
        finally:
            g_prof1.release()
        host.desktop_cancel(tid)

    # 11. Non-blocking host lock: callback during start_task + emergency_stop while start_task is blocked
    def test_11_nonblocking_host_lock_during_slow_backend_start(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)

        start_entered = threading.Event()
        unblock_start = threading.Event()

        orig_start = backend.start_task

        def _slow_start(*args: object, **kwargs: object) -> None:
            orig_start(*args, **kwargs)  # type: ignore[arg-type]
            start_entered.set()
            unblock_start.wait(timeout=1.5)

        backend.start_task = _slow_start  # type: ignore[method-assign]

        start_res: dict = {}
        t_start = threading.Thread(
            target=lambda: start_res.update(
                host.desktop_start_task("slow1", "slow start", ["PilotTest.exe"], source="client_a")
            )
        )
        t_start.start()
        self.assertTrue(start_entered.wait(timeout=1.0))

        # Emergency stop MUST succeed immediately (< 0.3s) even while start_task is still blocked for 1.5s!
        t0 = time.perf_counter()
        estop = host.local_emergency_stop()
        elapsed = time.perf_counter() - t0
        unblock_start.set()
        t_start.join(timeout=2.0)
        self.assertLess(elapsed, 0.3, f"local_emergency_stop blocked on host._lock for {elapsed:.2f}s!")
        self.assertTrue(estop["ok"])
        # Task must remain paused by emergency_stop (not overwritten back to running!)
        self.assertEqual(host.desktop_get_status(start_res["task_id"])["state"], "paused")
        host.desktop_cancel(start_res["task_id"])

    # 12. True simultaneous multi-threaded start contention + same app different window_id + missing observation_id
    def test_12_simultaneous_multithreaded_contention_and_window_id_check(self) -> None:
        obs = SyntheticWindowObserver(app_name="PilotTest.exe", window_id="hwnd_main")
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)

        barrier = threading.Barrier(6)
        results: list[dict] = []
        res_lock = threading.Lock()

        def _contender(idx: int) -> None:
            barrier.wait(timeout=2.0)
            r = host.desktop_start_task(
                f"req_{idx}", f"goal_{idx}", ["PilotTest.exe"], source=f"caller_{idx}"
            )
            with res_lock:
                results.append(r)

        threads = [threading.Thread(target=_contender, args=(i,)) for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=3.0)

        running = [r for r in results if r.get("state") == "running"]
        busy = [r for r in results if r.get("state") == "busy"]
        self.assertEqual(len(running), 1)
        self.assertEqual(len(busy), 5)

        winner_tid = running[0]["task_id"]
        # Missing observation_id in Level 3 MUST be rejected
        no_obs = backend.inject_action(winner_tid, 1, "c_no_obs", "click", {}, observation_id="")
        self.assertFalse(no_obs["allow"])

        # Same app PilotTest.exe, DIFFERENT window_id hwnd_popup_2 -> MUST block & pause(focus_lost)
        obs.switch_foreground("PilotTest.exe", "hwnd_popup_2", is_foreground=True)
        wrong_win = backend.inject_action(winner_tid, 1, "c_wrong_win", "click", {})
        self.assertFalse(wrong_win["allow"])
        self.assertEqual(host.desktop_get_status(winner_tid)["pause_reason"], "focus_lost")
        host.desktop_cancel(winner_tid)

    # 13. P0-2c: In-flight committed action vs cancel + run_host 0B mock-bridge enforcement
    def test_13_in_flight_committed_action_waited_on_cancel_and_run_host_mock_only(self) -> None:
        host, backend, obs, tid = self._setup_host()
        in_flight_started = threading.Event()
        finish_in_flight = threading.Event()

        def _hook() -> None:
            in_flight_started.set()
            finish_in_flight.wait(timeout=0.15)

        backend.in_flight_hook = _hook
        th = threading.Thread(
            target=lambda: backend.inject_action(tid, 1, "inflight_1", "click", {}, ui_effect="select", ui_arg="A")
        )
        th.start()
        self.assertTrue(in_flight_started.wait(timeout=1.0))

        # Cancel waits for the already-committed in-flight action so side_effects count matches OS reality
        can = host.desktop_cancel(tid, caller_id="client_a")
        th.join(timeout=1.0)
        self.assertEqual(can["state"], "cancelled")
        self.assertEqual(len(can["side_effects"]), 1)
        self.assertEqual(len(backend.executed_os_actions), 1)

        # Verify run_host CLI rejects real windows bridge in Phase 0B
        proc = subprocess.run(
            [sys.executable, "-m", "live_pilot.run_host", "--bridge", "windows"],
            cwd=r"E:\live-pilot",
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(proc.returncode, 0)

    # 14. Callback arriving BEFORE start_task returns + reader-thread terminal teardown (zero deadlock!)
    def test_14_callback_before_rpc_return_and_reader_thread_teardown_no_deadlock(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs, stop_timeout_sec=0.5)

        # Part A: Background thread fires approval_request BEFORE start_task returns
        orig_start = backend.start_task

        def _start_with_early_event(*args: object, **kwargs: object) -> None:
            orig_start(*args, **kwargs)  # type: ignore[arg-type]
            tid_inner = backend.active_task_id or ""
            ev_done = threading.Event()

            def _early_cb() -> None:
                backend.inject_approval_request(
                    tid_inner, 1, "apr_early", "c_early", "click", {"query": "确认"}
                )
                ev_done.set()

            th_cb = threading.Thread(target=_early_cb)
            th_cb.start()
            self.assertTrue(ev_done.wait(timeout=1.0), "Early callback deadlocked on host._lock!")
            th_cb.join(timeout=1.0)

        backend.start_task = _start_with_early_event  # type: ignore[method-assign]
        res = host.desktop_start_task(
            "early_cb_1", "early event", ["PilotTest.exe"], source="client_a",
            goal_spec={"mode": "draft_list", "selected": "A", "preview_open": False},
        )
        tid = res["task_id"]
        self.assertEqual(res["state"], "waiting_approval")
        host.local_resolve_approval("apr_early", allow=True)

        # Part B: Simulate sidecar stdout reader thread calling on_backend_done while stop_task
        # REQUIRES that reader thread to return first before delivering stop RPC ack!
        backend.inject_action(tid, 1, "c_sel_a", "click", {}, ui_effect="select", ui_arg="A")
        reader_exited_callback = threading.Event()
        reader_tid_holder: list[int] = []

        orig_stop = backend.stop_task

        def _stop_requires_reader_free(t_id: str, timeout_sec: float = 3.0) -> bool:
            if not reader_exited_callback.wait(timeout=1.0):
                return False  # Would deadlock if called synchronously on reader thread!
            return orig_stop(t_id, timeout_sec=timeout_sec)

        backend.stop_task = _stop_requires_reader_free  # type: ignore[method-assign]
        backend.is_callback_thread = lambda: threading.get_ident() in reader_tid_holder  # type: ignore[method-assign]

        def _simulated_reader_loop() -> None:
            reader_tid_holder.append(threading.get_ident())
            backend.inject_done(tid, 1, summary="done from reader thread")
            # Reader thread immediately returns to loop and can now deliver stop ack!
            reader_exited_callback.set()

        r_th = threading.Thread(target=_simulated_reader_loop)
        r_th.start()
        r_th.join(timeout=1.5)

        final = host.desktop_get_result(tid)
        self.assertEqual(final["state"], "succeeded")
        self.assertTrue(final["backend_shutdown_confirmed"])

    # 15. Barrier BEFORE pre-check AND hanging in-flight COMMITTED action -> unknown_in_flight + locked desktop
    def test_15_barrier_before_check_and_hanging_in_flight_reports_unknown(self) -> None:
        # Part A: Barrier BEFORE on_action_request check
        host, backend, obs, tid = self._setup_host()
        ready_to_check = threading.Event()
        go_check = threading.Event()

        def _pre_check_worker() -> None:
            ready_to_check.set()
            go_check.wait(timeout=2.0)
            backend.inject_action(tid, 1, "before_check_1", "click", {}, ui_effect="select", ui_arg="A")

        th1 = threading.Thread(target=_pre_check_worker)
        th1.start()
        self.assertTrue(ready_to_check.wait(timeout=1.0))
        can1 = host.desktop_cancel(tid, caller_id="client_a")
        go_check.set()
        th1.join(timeout=1.0)
        self.assertEqual(can1["state"], "cancelled")
        self.assertEqual(len(backend.executed_os_actions), 0)

        # Part B: Already-COMMITTED action hangs longer than in_flight_wait_sec -> unknown_in_flight & desktop locked!
        obs2 = SyntheticWindowObserver()
        backend2 = RaceHarnessBackend(obs2)
        host2 = LivePilotHost(backend2, obs2, stop_timeout_sec=0.2, in_flight_wait_sec=0.1)
        s2 = host2.desktop_start_task("hang_if", "hang", ["PilotTest.exe"], source="client_a")
        tid2 = s2["task_id"]

        entered_if = threading.Event()
        unblock_if = threading.Event()
        backend2.in_flight_hook = lambda: (entered_if.set(), unblock_if.wait(timeout=1.5))

        th2 = threading.Thread(
            target=lambda: backend2.inject_action(tid2, 1, "if_hang_1", "click", {}, ui_effect="select", ui_arg="A")
        )
        th2.start()
        self.assertTrue(entered_if.wait(timeout=1.0))

        can2 = host2.desktop_cancel(tid2, caller_id="client_a")
        try:
            self.assertEqual(can2["state"], "failed")
            self.assertFalse(can2["backend_shutdown_confirmed"])
            self.assertTrue(can2["desktop_locked"])
            res2 = host2.desktop_get_result(tid2)
            self.assertEqual(res2["evidence"]["communication_integrity"], "unknown_in_flight")
            self.assertEqual(res2["side_effects"][0]["stage"], "unknown_in_flight")
            self.assertEqual(
                host2.desktop_start_task("blocked_next", "next", ["PilotTest.exe"], source="client_b")["state"],
                "busy",
            )
        finally:
            unblock_if.set()
            th2.join(timeout=2.0)

    # 16. Cancel occurring while start_task is still in-flight stops the newly started backend cleanly
    def test_16_cancel_during_slow_start_reaps_backend(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs, stop_timeout_sec=0.3)

        in_start = threading.Event()
        release_start = threading.Event()
        orig_start = backend.start_task

        def _slow_start(*args: object, **kwargs: object) -> None:
            in_start.set()
            release_start.wait(timeout=1.5)
            orig_start(*args, **kwargs)  # type: ignore[arg-type]

        backend.start_task = _slow_start  # type: ignore[method-assign]
        start_res: dict = {}
        t_s = threading.Thread(
            target=lambda: start_res.update(
                host.desktop_start_task("slow_c", "slow", ["PilotTest.exe"], source="client_a")
            )
        )
        t_s.start()
        self.assertTrue(in_start.wait(timeout=1.0))
        # Find the created task_id and cancel it while start_task is still blocked
        tid = host._active_task_id
        assert tid is not None
        can = host.desktop_cancel(tid, caller_id="client_a")
        self.assertEqual(can["state"], "cancelled")

        release_start.set()
        t_s.join(timeout=2.0)
        # Newly started backend MUST have been reaped immediately (not left active!)
        self.assertFalse(backend.is_active())

    # 17. Codex 0B.1 Re-review #1a: Emergency stop during update_task MUST prevent old update from starting session/sending text
    def test_17_update_interleaved_with_emergency_stop_emits_no_stale_commands(self) -> None:
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            obs = SyntheticWindowObserver()
            b = ICodeDiveSidecarBackend(Path(tmp))
            b._spawn = lambda policy: 1  # type: ignore[method-assign]
            b.ready_event.set()
            rpc_log: list[tuple[str, dict | None]] = []

            def _fake_rpc(method: str, params: dict | None = None, **_kw: object) -> dict:
                rpc_log.append((method, params))
                if method == "live.start":
                    cnt = sum(1 for m, _ in rpc_log if m == "live.start")
                    return {"sessionId": f"s{cnt}"}
                return {}

            b._rpc = _fake_rpc  # type: ignore[method-assign]
            h = LivePilotHost(b, obs)
            tid = h.desktop_start_task("id_u1", "A", ["PilotTest.exe"], source="client_a")["task_id"]
            rpc_log.clear()

            entered = threading.Event()
            release = threading.Event()
            orig_interrupt = b.interrupt

            def _paused_interrupt(task: str, rev: int, reason: str) -> None:
                if reason == "task_updated":
                    entered.set()
                    release.wait(timeout=2.0)
                orig_interrupt(task, rev, reason)

            b.interrupt = _paused_interrupt  # type: ignore[method-assign]
            th = threading.Thread(
                target=lambda: h.desktop_update_task(tid, 1, "B", source="client_a")
            )
            th.start()
            self.assertTrue(entered.wait(timeout=1.0))

            estop = h.local_emergency_stop()
            self.assertEqual(estop["state"], "paused")
            rpc_log.clear()
            release.set()
            th.join(timeout=2.0)

            self.assertEqual(h.desktop_get_status(tid)["state"], "paused")
            self.assertEqual([m for m, _ in rpc_log], [], f"Stale update leaked RPCs after emergency stop: {rpc_log}")

    # 18. Codex 0B.1 Re-review #1b: Update interleaved with cancel AND two consecutive updates (rev2 must not overwrite rev3)
    def test_18_update_vs_cancel_and_double_update_never_overwrites_newer_revision(self) -> None:
        # Part A: update vs cancel
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            obs = SyntheticWindowObserver()
            b = ICodeDiveSidecarBackend(Path(tmp))
            b._spawn = lambda policy: 1  # type: ignore[method-assign]
            b.ready_event.set()
            rpc_log: list[str] = []
            b._rpc = lambda m, p=None, **kw: (rpc_log.append(m), {"sessionId": f"s{rpc_log.count('live.start')}"})[1]  # type: ignore[method-assign]
            h = LivePilotHost(b, obs)
            tid = h.desktop_start_task("id_uc", "A", ["PilotTest.exe"], source="client_a")["task_id"]
            rpc_log.clear()

            entered = threading.Event()
            release = threading.Event()
            orig_int = b.interrupt

            def _int_hook(task: str, rev: int, reason: str) -> None:
                if reason == "task_updated":
                    entered.set()
                    release.wait(timeout=2.0)
                orig_int(task, rev, reason)

            b.interrupt = _int_hook  # type: ignore[method-assign]
            th = threading.Thread(target=lambda: h.desktop_update_task(tid, 1, "B", source="client_a"))
            th.start()
            self.assertTrue(entered.wait(timeout=1.0))
            h.desktop_cancel(tid, source="client_a")
            rpc_log.clear()
            release.set()
            th.join(timeout=2.0)

            self.assertEqual(h.desktop_get_status(tid)["state"], "cancelled")
            self.assertEqual(rpc_log, [], f"Stale update leaked RPCs after cancel: {rpc_log}")

        # Part B: Two consecutive updates (rev2 stalled in interrupt, rev3 commits -> rev2 must NOT overwrite rev3!)
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            obs2 = SyntheticWindowObserver()
            b2 = ICodeDiveSidecarBackend(Path(tmp))
            b2._spawn = lambda policy: 1  # type: ignore[method-assign]
            b2.ready_event.set()
            texts_sent: list[str] = []
            start_seq = [0]

            def _rpc2(method: str, params: dict | None = None, **_kw: object) -> dict:
                if method == "live.start":
                    start_seq[0] += 1
                    return {"sessionId": f"s{start_seq[0]}"}
                if method == "live.text" and params:
                    texts_sent.append(str(params.get("text", "")))
                return {}

            b2._rpc = _rpc2  # type: ignore[method-assign]
            h2 = LivePilotHost(b2, obs2)
            tid2 = h2.desktop_start_task("id_uu", "A", ["PilotTest.exe"], source="client_a")["task_id"]
            texts_sent.clear()

            rev2_entered = threading.Event()
            rev2_release = threading.Event()
            orig_int2 = b2.interrupt

            def _int2(task: str, rev: int, reason: str) -> None:
                if rev == 2 and reason == "task_updated":
                    rev2_entered.set()
                    rev2_release.wait(timeout=2.0)
                orig_int2(task, rev, reason)

            b2.interrupt = _int2  # type: ignore[method-assign]
            th2 = threading.Thread(target=lambda: h2.desktop_update_task(tid2, 1, "GOAL_REV2", source="client_a"))
            th2.start()
            self.assertTrue(rev2_entered.wait(timeout=1.0))

            # Commit rev3 while rev2 is paused before sending update_task
            r3 = h2.desktop_update_task(tid2, 2, "GOAL_REV3", source="client_a")
            self.assertEqual(r3["revision"], 3)
            rev2_release.set()
            th2.join(timeout=2.0)

            self.assertEqual(h2.desktop_get_status(tid2)["revision"], 3)
            self.assertEqual(texts_sent, ["GOAL_REV3"], f"Stale rev2 overwrote rev3: {texts_sent}")

    # 19. Codex 0B.1 Re-review #2: Pause -> Resume rotates session, rejects late pre-pause done, and sends continuation without repeating finished actions
    def test_19_pause_then_resume_rotates_session_drops_old_done_and_continues_remaining(self) -> None:
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            obs = SyntheticWindowObserver()
            b = ICodeDiveSidecarBackend(Path(tmp))
            b._spawn = lambda policy: 1  # type: ignore[method-assign]
            b.ready_event.set()
            rpc_calls: list[tuple[str, dict | None]] = []
            start_cnt = [0]

            def _rpc(method: str, params: dict | None = None, **_kw: object) -> dict:
                rpc_calls.append((method, params))
                if method == "live.start":
                    start_cnt[0] += 1
                    return {"sessionId": f"s{start_cnt[0]}"}
                return {}

            b._rpc = _rpc  # type: ignore[method-assign]
            h = LivePilotHost(b, obs)
            s = h.desktop_start_task(
                "id_pr",
                "先刷新列表再选草稿 A",
                ["PilotTest.exe"],
                source="client_a",
                goal_spec={"mode": "draft_list", "selected": "草稿 A", "preview_open": False, "require_refresh": True},
            )
            tid = s["task_id"]

            # Simulate step 1 (refresh) already applied before pause
            obs.apply_refresh()
            b._dispatch_live_event(
                {"type": "tool_result", "sessionId": "s1", "callId": "c_ref", "name": "click", "ok": True, "status": "verified", "changed": True}
            )
            rpc_calls.clear()

            # Pause then resume
            p = h.desktop_pause_task(tid, source="client_a")
            self.assertEqual(p["state"], "paused")
            r = h.desktop_resume_task(tid, p["revision"], source="client_a")
            self.assertEqual(r["state"], "running")

            # Must have rotated session (live.stop + live.start) and sent continuation live.text!
            methods = [m for m, _ in rpc_calls]
            self.assertIn("live.stop", methods)
            self.assertIn("live.start", methods)
            self.assertIn("live.text", methods)
            self.assertEqual(methods.count("live.text"), 1)
            # Continuation text must mention current state / not repeating completed actions
            resume_texts = [p.get("text", "") for m, p in rpc_calls if m == "live.text" and p]
            self.assertTrue(any("不要重复" in txt or "继续" in txt for txt in resume_texts))

            # Late 'done' from pre-pause session 's1' MUST be dropped and NOT fail/end the resumed task!
            b._dispatch_live_event({"sessionId": "s1", "type": "tool_call", "name": "done", "arguments": {}})
            self.assertEqual(h.desktop_get_status(tid)["state"], "running")
            self.assertGreaterEqual(b.dropped_stale_events, 1)

            # Completing step 2 on new session 's2' succeeds cleanly without repeating refresh!
            obs.apply_select_draft("草稿 A")
            b._dispatch_live_event({"sessionId": "s2", "type": "tool_call", "name": "done", "arguments": {"summary": "done"}})
            final = h.desktop_get_result(tid)
            self.assertEqual(final["state"], "succeeded")
            self.assertEqual(obs.shuffle_count, 1)  # Refresh was NOT repeated!

    # 20. Pause -> update while paused -> resume sends updated goal ONCE (no double live.text!)
    def test_20_pause_update_then_resume_sends_single_live_text_and_isolates_old_session(self) -> None:
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            obs = SyntheticWindowObserver()
            b = ICodeDiveSidecarBackend(Path(tmp))
            b._spawn = lambda policy: 1  # type: ignore[method-assign]
            b.ready_event.set()
            rpc_calls: list[tuple[str, dict | None]] = []
            start_cnt = [0]

            def _rpc(method: str, params: dict | None = None, **_kw: object) -> dict:
                rpc_calls.append((method, params))
                if method == "live.start":
                    start_cnt[0] += 1
                    return {"sessionId": f"s{start_cnt[0]}"}
                return {}

            b._rpc = _rpc  # type: ignore[method-assign]
            h = LivePilotHost(b, obs)
            tid = h.desktop_start_task("id_pur", "A", ["PilotTest.exe"], source="client_a")["task_id"]
            p = h.desktop_pause_task(tid, source="client_a")
            rpc_calls.clear()

            upd = h.desktop_update_task(
                tid, p["revision"], "NEW_GOAL_B", source="client_a",
                goal_spec={"mode": "draft_list", "selected": "草稿 B", "preview_open": False},
            )
            self.assertEqual(rpc_calls, [])

            res = h.desktop_resume_task(tid, upd["revision"], source="client_a")
            self.assertEqual(res["state"], "running")
            texts = [pr.get("text", "") for m, pr in rpc_calls if m == "live.text" and pr]
            self.assertEqual(len(texts), 1, f"Expected single live.text on resume, got {texts}")
            self.assertIn("NEW_GOAL_B", texts[0])
            # Old session s1 done must be ignored
            b._dispatch_live_event({"sessionId": "s1", "type": "tool_call", "name": "done", "arguments": {}})
            self.assertEqual(h.desktop_get_status(tid)["state"], "running")

    # 21. Atomic final version check + live.text stdin write under _lock, with response wait OUTSIDE _lock
    def test_21_rotate_session_atomic_check_and_write_barrier_and_unlocked_wait(self) -> None:
        import io
        import queue as _q

        # Part A: Barrier right before _rpc_guarded("live.text") (using real _write_rpc_locked path on fake proc stdin)
        class _FakeProc:
            def __init__(self, written: list[dict], backend_ref: ICodeDiveSidecarBackend, hold_reply_ev: threading.Event | None = None) -> None:
                self._written = written
                self._backend = backend_ref
                self._hold_reply_ev = hold_reply_ev
                self._start_seq = 0
                self.stdin = self

            def write(self, data: str) -> int:
                obj = json.loads(data)
                self._written.append(obj)
                method = obj["method"]
                req_id = obj["id"]
                if method == "live.start":
                    self._start_seq += 1
                    res = {"sessionId": f"s{self._start_seq}"}
                else:
                    res = {"ok": True}

                def _deliver() -> None:
                    if method == "live.text" and self._hold_reply_ev is not None:
                        self._hold_reply_ev.wait(timeout=2.0)
                    with self._backend._lock:
                        q_resp = self._backend._pending.pop(req_id, None)
                    if q_resp is not None:
                        q_resp.put({"jsonrpc": "2.0", "id": req_id, "result": res})
                    if method == "live.start":
                        self._backend.ready_event.set()

                threading.Thread(target=_deliver, daemon=True).start()
                return len(data)

            def flush(self) -> None:
                return

            def poll(self) -> None:
                return None

        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            obs = SyntheticWindowObserver()
            b = ICodeDiveSidecarBackend(Path(tmp))
            written: list[dict] = []
            fake_proc = _FakeProc(written, b)
            b._spawn = lambda policy: (setattr(b, "_proc", fake_proc), 1)[1]  # type: ignore[method-assign]
            h = LivePilotHost(b, obs)
            tid = h.desktop_start_task("id_bar21", "A", ["PilotTest.exe"], source="client_a")["task_id"]
            written.clear()

            # Pause right after ready_event.wait() returns, immediately before _rpc_guarded("live.text")
            before_text_write = threading.Event()
            release_text_write = threading.Event()
            orig_guarded = b._rpc_guarded

            def _barrier_before_text(method: str, params: dict | None = None, timeout: float = 10.0, **kw: object) -> dict | None:
                if method == "live.text":
                    before_text_write.set()
                    release_text_write.wait(timeout=2.0)
                return orig_guarded(method, params, timeout=timeout, **kw)  # type: ignore[arg-type]

            b._rpc_guarded = _barrier_before_text  # type: ignore[method-assign]
            th = threading.Thread(target=lambda: h.desktop_update_task(tid, 1, "STALE_TEXT", source="client_a"))
            th.start()
            self.assertTrue(before_text_write.wait(timeout=2.0))

            # Emergency stop fires right before live.text write critical section
            h.local_emergency_stop()
            written.clear()
            release_text_write.set()
            th.join(timeout=2.0)

            self.assertEqual(h.desktop_get_status(tid)["state"], "paused")
            self.assertEqual(
                [w["method"] for w in written if w["method"] == "live.text"],
                [],
                f"live.text leaked to stdin after emergency stop: {written}",
            )

        # Part B: Waiting for live.text RPC reply MUST happen OUTSIDE self._lock (emergency_stop returns immediately!)
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            obs2 = SyntheticWindowObserver()
            b2 = ICodeDiveSidecarBackend(Path(tmp))
            hold_reply = threading.Event()
            written2: list[dict] = []
            fake_proc2 = _FakeProc(written2, b2, hold_reply_ev=hold_reply)
            b2._spawn = lambda policy: (setattr(b2, "_proc", fake_proc2), 1)[1]  # type: ignore[method-assign]
            h2 = LivePilotHost(b2, obs2)

            # Deliver initial start live.text immediately, then hold reply on update live.text
            hold_reply.set()
            tid2 = h2.desktop_start_task("id_wait21", "A", ["PilotTest.exe"], source="client_a")["task_id"]
            hold_reply.clear()

            wrote_text = threading.Event()
            orig_await = b2._await_rpc_response

            def _track_await(method: str, q_obj: _q.Queue, timeout: float) -> dict:
                if method == "live.text":
                    wrote_text.set()
                return orig_await(method, q_obj, timeout)

            b2._await_rpc_response = _track_await  # type: ignore[method-assign]
            th2 = threading.Thread(target=lambda: h2.desktop_update_task(tid2, 1, "WAIT_TEXT", source="client_a"))
            th2.start()
            self.assertTrue(wrote_text.wait(timeout=2.0))

            # While th2 is waiting on q.get() for live.text response, local_emergency_stop MUST NOT block!
            t0 = time.perf_counter()
            estop2 = h2.local_emergency_stop()
            elapsed = time.perf_counter() - t0
            hold_reply.set()
            th2.join(timeout=2.0)

            self.assertTrue(estop2["ok"])
            self.assertLess(elapsed, 0.3, f"Emergency stop blocked while awaiting RPC response: {elapsed:.2f}s")
            self.assertEqual(h2.desktop_get_status(tid2)["state"], "paused")


if __name__ == "__main__":
    unittest.main()
