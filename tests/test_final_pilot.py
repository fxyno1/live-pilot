"""Offline regressions for the default full-screen Pilot path."""
import queue
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from live_pilot.agent_brain import AgentBrain, AgentTurnTrace
from live_pilot.app_index import AppIndex
from live_pilot.desktop_state import DesktopStateTracker
from live_pilot.input_monitor import PhysicalInputMonitor, PointerStateTracker
from live_pilot.screen_agent import ScreenFrame
from live_pilot.skydive_overlay_app import SkydiveOverlayApp
from live_pilot.tool_registry import build_default_tool_registry
from live_pilot.visual_mouse import IndependentVisualMouseDriver


class IndependentPointerTests(unittest.TestCase):
    def test_single_point_reaches_target_without_tk_ids(self):
        app = object.__new__(SkydiveOverlayApp)
        app.root = Mock()
        app.canvas = Mock()
        app.ui_q = queue.Queue()
        app.closing = False
        app._cursor_pos = (20., 20.)
        app._cursor_angle = 0.
        app._aa_cursor_win = Mock()
        app._aa_cursor_win.update_bgra.return_value = True
        app._aa_cursor_ok = True
        app.dpi_scale = 1.
        app._cursor_ids, app.cursor_trail, app._box_items = [], [], []
        app._annotations, app._caption_ids = [], []
        app.ui_q.put(("point", None, (470, 310, "click", "", None)))
        with patch("live_pilot.skydive_overlay_app.time.monotonic") as clock:
            for i in range(25):
                clock.return_value = 30 + i / 60
                app._ui_tick()
            self.assertEqual(app._cursor_pos, (470., 310.))
            self.assertFalse(app._cursor_animating())
            self.assertTrue(app._aa_cursor_ok)
            self.assertGreater(app._aa_cursor_win.update_bgra.call_count, 5)
            self.assertEqual(app._cursor_ids, [])
            clock.return_value = 35
            app._ui_tick()
            app._aa_cursor_win.hide.assert_called_once()

    def test_motion_allowed_but_physical_click_takes_priority(self):
        mon = PhysicalInputMonitor(pointer_tracker=PointerStateTracker(), install_hooks=False)
        vm = IndependentVisualMouseDriver(gate=None, input_monitor=mon)
        token = threading.Event()
        base = vm._physical_count()
        mon._classify_and_record(kind="mouse", category="move", injected=False,
                                 extra_info=0, pt_xy=(42, 28))
        self.assertIsNone(vm._check_yield(token, base))
        mon._classify_and_record(kind="mouse", category="button_left", injected=False,
                                 extra_info=0, is_down=True)
        self.assertTrue(vm._check_yield(token, base))

    @patch("live_pilot.visual_mouse.is_window_elevated", return_value=False)
    @patch("live_pilot.visual_mouse._target_root_at", return_value=(13, 42))
    def test_post_no_injection_and_no_retry_on_window_change(self, root, _elev):
        direct = Mock()
        receipt = Mock(ok=True, reason="posted", partial=False)
        direct.post_click_sequence.return_value = direct.post_wheel.return_value = receipt
        vm = IndependentVisualMouseDriver(gate=None, input_monitor=None, direct_driver=direct)
        vm._animate_overlay_to = Mock(return_value=(True, ""))
        token = threading.Event()
        with patch.object(vm, "_send", side_effect=AssertionError("physical mouse")) as send:
            self.assertTrue(vm.click_at(50, 80, token=token).ok)
            self.assertTrue(vm.scroll_at(50, 80, token=token).ok)
            root.side_effect = [(13, 42), (11, 22)]
            self.assertFalse(vm.click_at(50, 80, token=token).ok)
            direct.post_click_sequence.assert_called_once()
            send.assert_not_called()

    @patch("live_pilot.visual_mouse.is_window_elevated", return_value=False)
    @patch("live_pilot.visual_mouse._target_root_at", return_value=(13, 42))
    @patch("live_pilot.independent_input._post_message", return_value=(True, 0))
    def test_drag_releases_held_button_on_cancel(self, post, *_):
        direct = Mock()
        direct.resolve_child_target.return_value.local_xy = (1, 2)
        vm = IndependentVisualMouseDriver(gate=None, input_monitor=None, direct_driver=direct)
        vm._animate_overlay_to = Mock(return_value=(True, ""))
        token = threading.Event()
        def cancel(*args):
            token.set()
            return True, 0
        post.side_effect = cancel
        from live_pilot.assistant_local import Cancelled
        with self.assertRaises(Cancelled):
            vm.drag(0, 1, 10, 10, token=token)
        direct.release_held_mouse.assert_called_once()


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.tracker = DesktopStateTracker()
        self.addCleanup(self.tracker.close)
        self.idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        self.sa, self.g, self.uia = Mock(), Mock(), Mock()
        self.sa.active_target = None
        self.sa.is_user_idle.return_value = True
        self.vm = Mock(independent=True)
        self.sa.capture_fn.return_value = self.frame("white")
        self.g.ocr.recognize.return_value = {"ok": True, "width": 320, "height": 200, "lines": []}
        self.reg = build_default_tool_registry(app_index=self.idx, screen_agent=self.sa,
            uia=self.uia, grounder=self.g, recent_actions_getter=lambda: [],
            visual_mouse=self.vm, state_tracker=self.tracker)
        self.llm = Mock(model="test", supports_vision=False)
        self.brain = AgentBrain(registry=self.reg, app_index=self.idx, llm_client=self.llm,
                                state_tracker=self.tracker, capture_fn=self.sa.capture_fn)
        fg = patch("live_pilot.tool_registry.get_foreground_focus_info",
                   return_value={"fg_hwnd": 13, "focus_hwnd": 13, "fg_pid": 42})
        fg.start()
        self.addCleanup(fg.stop)

    def frame(self, color):
        return ScreenFrame(image=Image.new("RGB", (320, 200), color), jpeg_bytes=b"j")

    def observe(self):
        return self.tracker.observe_and_cache(self.frame("black"), fg_hwnd=13, focus_hwnd=13,
            fg_title="", include_ocr=True, ocr_fn=self.g.ocr.recognize,
            extract_fn=lambda *_a, **_k: [], prepare_vlm_jpeg=False)[0]

    def test_change_during_thinking_uses_model_frame(self):
        self.observe()
        r = self.reg.execute("wait_for_change", {"timeout_ms": 100}, threading.Event())
        self.assertEqual(r.status, "changed")
        self.assertTrue(r.data["compared_model_frame"])
        self.assertEqual(self.sa.capture_fn.call_count, 1)

    def test_revision_change_discards_old_frame(self):
        self.observe()
        self.tracker.bump_state_revision("switch")
        r = self.reg.execute("wait_for_change", {"timeout_ms": 100}, threading.Event())
        self.assertFalse(r.data["compared_model_frame"])
        self.assertEqual(r.status, "no_change")

    def test_text_already_present_reuses_same_frame_ocr(self):
        self.g.ocr.recognize.return_value["lines"] = [{"text": "已 到 达", "bbox": [12, 5, 80, 25]}]
        r = self.reg.execute("wait_for_change", {"expected_text": "已到达"}, threading.Event())
        self.assertEqual(r.status, "text_appeared")
        self.g.ocr.recognize.assert_called_once()

    def test_draft_unverified_never_selects_all(self):
        for info in ({"ok": False}, {"ok": True, "identity": ""}, {"ok": True, "identity": "pw", "is_password": True}):
            self.uia.focused_element_info.return_value = info
            r = self.reg.execute("type_and_enter", {"text": "test", "as_draft": True,
                "clear_first": True, "submit": True}, threading.Event())
            self.assertEqual(r.status, "recipient_unverifiable")
            self.assertFalse(r.side_effect)

    def test_ignored_click_does_not_write_to_previous_edit(self):
        self.vm.click_at.return_value = Mock(ok=True, xy=(100, 100), target_hwnd=13, status="posted_unverified")
        self.uia.focused_element_info.return_value = {"ok": True, "identity": "old",
            "bounds": [200, 150, 300, 180], "editable": True}
        r = self.reg.execute("click_and_type", {"x": 100, "y": 100, "text": "test",
            "submit": True}, threading.Event())
        self.assertEqual(r.status, "recipient_unverifiable")
        self.uia.set_focused_value.assert_not_called()

    def test_flat_wait_loop_stops_without_using_full_budget(self):
        self.llm.chat_with_tools.return_value = ([{"function": {"name": "wait_for_change",
            "arguments": {"timeout_ms": 100}}}], "", {})
        trace = self.brain.run_turn("等待当前画面变化", threading.Event())
        self.assertEqual(trace.termination_reason, "observation_loop")
        self.assertEqual(len(trace.steps), 3)

    def test_recheck_failure_and_loading_never_verify(self):
        obs = self.observe()
        obs.ocr_elements = [{"text": "item"}] * 16
        tr = AgentTurnTrace(utterance="query", model="test")
        tr.steps = [{"tool": "type_and_enter", "args": {"submit": True}, "ok": True},
                    {"tool": "wait_for_change", "ok": True, "status": "no_change"}]
        tr.stage_diag = {"post_submit_auto_changed": True}
        self.sa.capture_fn.side_effect = RuntimeError("capture unavailable")
        def verify():
            return self.brain._evaluate_completion_claim(tr, "定位到了", requires_reobserve_after_abort=False)
        self.assertIn("recheck_unavailable", verify()["uncertain_reasons"])
        obs.ocr_elements.append({"text": "加 载 中"})
        self.assertIn("screen_still_loading", verify()["uncertain_reasons"])
        tr.steps[0]["before_frame_id"] = obs.frame_id
        self.assertIn("no_post_submit_observation", verify()["uncertain_reasons"])
