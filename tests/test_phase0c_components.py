"""Unit & offline integration tests for Phase 0C components (Win32PilotWindowObserver, DoubleEscEmergencyListener, MinimalApprovalWindow)."""

from __future__ import annotations

import unittest

from live_pilot.backend import WindowSnapshot
from live_pilot.backends.race_harness import RaceHarnessBackend, SyntheticWindowObserver
from live_pilot.host import LivePilotHost
from live_pilot.observers.win32_pilot_observer import Win32PilotWindowObserver, get_foreground_window_info
from live_pilot.safety import DoubleEscEmergencyListener
from live_pilot.ui.approval_window import MinimalApprovalWindow


class TestPhase0CComponents(unittest.TestCase):
    def test_win32_foreground_probe_returns_structured_dict(self) -> None:
        info = get_foreground_window_info()
        self.assertIn("window_id", info)
        self.assertIn("app_name", info)
        self.assertIn("title", info)
        self.assertIn("is_foreground", info)

    def test_win32_pilot_observer_enforces_event_watermark_and_order(self) -> None:
        obs = Win32PilotWindowObserver(pilot_base_url="http://127.0.0.1:1")
        snap = WindowSnapshot(
            window_id="hwnd_1",
            app_name="python.exe",
            title="PilotTest",
            observation_id="win_obs_1",
            is_foreground=True,
            latest_event_seq=3,
            state={"selected": "草稿 C", "preview_open": False, "shuffle_count": 1},
            events=[
                {"seq": 1, "kind": "list_refreshed", "data": {}},
                {"seq": 2, "kind": "draft_selected", "data": {"name": "草稿 C"}},
            ],
        )
        # Watermark 0 -> both refresh and select fall inside current task -> achieved!
        ok1, unf1, sem1, _ = obs.evaluate_goal(
            {"mode": "draft_list", "selected": "草稿 C", "preview_open": False, "require_refresh": True},
            snap,
            since_event_seq=0,
        )
        self.assertTrue(ok1)
        self.assertEqual(unf1, [])
        self.assertEqual(sem1, 0)

        # Watermark 2 (events belonged to a previous task!) -> MUST fail!
        ok2, unf2, _, _ = obs.evaluate_goal(
            {"mode": "draft_list", "selected": "草稿 C", "preview_open": False, "require_refresh": True},
            snap,
            since_event_seq=2,
        )
        self.assertFalse(ok2)
        self.assertIn("refresh_required_before_select", unf2)

    def test_double_esc_listener_triggers_only_within_window_and_locks_host(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)
        tid = host.desktop_start_task("esc1", "test", ["PilotTest.exe"], source="dsh")["task_id"]

        listener = DoubleEscEmergencyListener(
            on_emergency_stop=lambda reason: host.local_emergency_stop(reason),
            window_ms=450.0,
        )
        # Single press -> no trigger
        self.assertFalse(listener.record_escape_press(1000.0))
        self.assertEqual(host.desktop_get_status(tid)["state"], "running")

        # Second press too late (600ms > 450ms) -> no trigger
        self.assertFalse(listener.record_escape_press(1600.0))
        self.assertEqual(host.desktop_get_status(tid)["state"], "running")

        # Third press within 200ms of second press -> triggers emergency stop!
        self.assertTrue(listener.record_escape_press(1800.0))
        st = host.desktop_get_status(tid)
        self.assertEqual(st["state"], "paused")
        self.assertEqual(st["pause_reason"], "emergency_stop")
        self.assertTrue(st["local_resume_required"])
        host.desktop_cancel(tid, source="dsh")

    def test_minimal_approval_window_displays_and_resolves_approval_locally(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)
        tid = host.desktop_start_task("ui1", "点击预览", ["PilotTest.exe"], policy="review", source="dsh")["task_id"]
        backend.inject_approval_request(tid, 1, "apr_ui_1", "c_ui_1", "click", {"query": "打开预览"})

        win = MinimalApprovalWindow(host=host, poll_ms=5000)
        try:
            win._poll_host()
            self.assertEqual(win._current_request_id, "apr_ui_1")
            self.assertEqual(str(win.btn_allow["state"]), "normal")
            detail_text = win.detail_box.get("1.0", "end")
            self.assertIn("dsh", detail_text)
            self.assertIn("打开预览", detail_text)

            # Local user clicks Allow
            win._on_allow()
            self.assertEqual(host.desktop_get_status(tid)["state"], "running")
            self.assertIn(("apr_ui_1", True), backend.approval_resolutions)

            # Local user clicks Emergency Stop then Local Resume
            win._on_estop()
            self.assertEqual(host.desktop_get_status(tid)["pause_reason"], "emergency_stop")
            win._poll_host()
            self.assertEqual(str(win.btn_local_resume["state"]), "normal")
            win._on_local_resume()
            self.assertEqual(host.desktop_get_status(tid)["state"], "running")

            # Local user clicks Cancel
            win._on_cancel_task()
            self.assertEqual(host.desktop_get_status(tid)["state"], "cancelled")
        finally:
            win.root.destroy()

    def test_approval_request_blocked_on_focus_loss_and_local_resume_restores_focus(self) -> None:
        obs = SyntheticWindowObserver()
        focus_calls: list[str] = []

        def _fake_focus(wid: str) -> bool:
            focus_calls.append(wid)
            obs.switch_foreground(app_name="PilotTest.exe", window_id=wid)
            obs.title = "PilotTest"
            return True

        obs.focus_window = _fake_focus  # type: ignore[attr-defined]
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)
        tid = host.desktop_start_task("foc1", "测试失焦", ["PilotTest.exe"], policy="review", source="dsh")["task_id"]

        # Switch foreground away to unauthorized app BEFORE approval_request arrives
        obs.switch_foreground(app_name="notepad.exe", window_id="win_notepad")
        obs.title = "无标题 - 记事本"
        backend.inject_approval_request(tid, 1, "apr_lost", "c_lost", "click", {"query": "刷新列表"})

        st = host.desktop_get_status(tid)
        self.assertEqual(st["state"], "paused")
        self.assertEqual(st["pause_reason"], "focus_lost")
        self.assertEqual(host.desktop_get_result(tid)["focus_blocks"], 1)
        self.assertEqual(st["pending_approvals"], [])
        self.assertIn(("apr_lost", False), backend.approval_resolutions)

        # Simulate user clicking "本地确认恢复" from our Live Pilot approval window
        obs.switch_foreground(app_name="python.exe", window_id="win_ui")
        obs.title = "Live Pilot · 本地审批与急停控制"
        res = host.local_resume_task(tid)
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "running")
        self.assertEqual(focus_calls, ["hwnd_pilot_1"])
        self.assertEqual(obs.get_snapshot().window_id, "hwnd_pilot_1")
        host.desktop_cancel(tid, source="dsh")

    def test_cross_task_reused_approval_request_id_does_not_shadow_active_task(self) -> None:
        """Real sidecar processes restart approval IDs at apr_1; Task 1's resolved apr_1 must NEVER shadow Task 2's apr_1."""
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)

        t1 = host.desktop_start_task("t1_apr", "task1", ["PilotTest.exe"], policy="review", source="dsh")["task_id"]
        backend.inject_approval_request(t1, 1, "apr_1", "c1", "click", {"query": "刷新列表"})
        r1 = host.local_resolve_approval("apr_1", allow=True)
        self.assertTrue(r1.get("ok"))
        host.desktop_cancel(t1, source="dsh")

        # Task 2 starts a fresh sidecar process whose first approval request is ALSO "apr_1"
        t2 = host.desktop_start_task("t2_apr", "task2", ["PilotTest.exe"], policy="review", source="dsh")["task_id"]
        backend.inject_approval_request(t2, 1, "apr_1", "c2", "click", {"query": "刷新列表"})
        self.assertEqual(host.desktop_get_status(t2)["state"], "waiting_approval")

        r2 = host.local_resolve_approval("apr_1", allow=True)
        self.assertTrue(r2.get("ok"), f"Task 1's old apr_1 shadowed Task 2's apr_1: {r2}")
        self.assertEqual(host.desktop_get_status(t2)["state"], "running")
        host.desktop_cancel(t2, source="dsh")


if __name__ == "__main__":
    unittest.main()
