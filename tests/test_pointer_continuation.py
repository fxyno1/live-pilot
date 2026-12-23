"""No real desktop input. Check both paths that can follow an unverified pointer action."""
import threading
import unittest
from unittest.mock import MagicMock
from live_pilot.assistant_app import App
from live_pilot.task_controller import UnifiedTaskController
from live_pilot.assistant_local import Action
from live_pilot.assistant_windows import ControlActionError


class IndependentPointerContinuationTests(unittest.TestCase):
    def test_no_followup_after_unverified_delivery(self):
        for picked in (False, True):
            for status in ("posted_unverified", "scrolled_posted_unverified"):
                with self.subTest(picked=picked, status=status):
                    app = MagicMock()
                    app.pending_choices = None
                    app.controller.metrics = {}
                    target = MagicMock(hwnd=100)
                    token = threading.Event()
                    plan = [Action("click", "刷新"), Action("type", "不能继续")]
                    app.model.plan.return_value = plan
                    app.controller.execute_step.return_value = (target, {"status": status, "posted": True, "verified": False})
                    if picked:
                        App._run_picked_item(app, token, target, MagicMock(), "open_document", "", plan)
                    else:
                        App.process(app, token, target, "点击刷新")
                    self.assertEqual(app.controller.execute_step.call_count, 1)
                    self.assertEqual(app.controller.execute_step.call_args.args[1], plan[0])

    def test_ambiguous_or_unknown_uia_outcome_does_not_trigger_second_click(self):
        for code in ("uia_control_ambiguous", "uia_unknown", "uia_worker_timeout"):
            with self.subTest(code=code):
                ctrl = MagicMock()
                actor = MagicMock()
                actor.perform.side_effect = ControlActionError(
                    f"后台独立模式不支持点击「uia_control_not_found」：{code}（未动你的鼠标）",
                    {"error": code},
                )
                ctrl._locate_visual_target.side_effect = AssertionError("Tried second path")
                with self.assertRaises(RuntimeError):
                    UnifiedTaskController.execute_step(ctrl, actor, Action("click", "刷新"), threading.Event())
                ctrl._locate_visual_target.assert_not_called()

    def test_uncertain_scroll_is_not_repeated(self):
        ctrl = MagicMock()
        actor = MagicMock()
        actor.perform.side_effect = ControlActionError("不支持滚动", {"error": "uia_worker_timeout"})
        with self.assertRaises(ControlActionError):
            UnifiedTaskController.execute_step(ctrl, actor, Action("scroll", "下"), threading.Event())
        ctrl.capture_observed_frame.assert_not_called()

