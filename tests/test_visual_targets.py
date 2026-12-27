import threading
import unittest
from unittest.mock import Mock

from PIL import Image

from live_pilot.agent_brain import AgentBrain, AgentTurnTrace
from live_pilot.app_index import AppIndex
from live_pilot.desktop_state import DesktopStateTracker
from live_pilot.screen_agent import ScreenFrame
from live_pilot.tool_registry import build_default_tool_registry
from live_pilot.visual_targets import resolve_click, target_list


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.tracker = DesktopStateTracker()
        self.addCleanup(self.tracker.close)
        frame = ScreenFrame(image=Image.new("RGB", (1920, 1080), "white"), jpeg_bytes=b"full")
        self.rec, _ = self.tracker.observe_and_cache(frame, fg_hwnd=1, focus_hwnd=1,
            fg_title="Results", include_ocr=False, ocr_fn=Mock(), extract_fn=Mock())
        self.rec.ocr_elements = [
            {"text": "Example", "xy": [500, 400+i*80], "bbox": [450, 385+i*80, 550, 415+i*80]}
            for i in range(6)]

    def test_ids_distinguish_duplicates_and_expire(self):
        second = target_list(self.rec)[1]["ref"]
        resolved = resolve_click(self.rec, {"target_ref": second, "x": 150, "y": 130})
        self.assertEqual((resolved["x"], resolved["y"]), (500, 480))
        self.rec.frame_id += 1
        with self.assertRaisesRegex(ValueError, "stale"):
            resolve_click(self.rec, {"target_ref": second})

    def test_image_conversion_includes_origin_and_rejects_outside(self):
        self.rec.origin_x = -1920
        point = resolve_click(self.rec, {"x": 220, "y": 110, "space": "image"})
        self.assertEqual((point["x"], point["y"]), (-1479, 221))
        with self.assertRaises(ValueError):
            resolve_click(self.rec, {"x": 960, "y": 110, "space": "image"})

    def test_legacy_blank_point_asks_for_evidence_without_guessing(self):
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            resolve_click(self.rec, {"x": 210, "y": 170})
        self.assertEqual(resolve_click(self.rec, {"x": 210, "y": 170, "space": "desktop"})["x"], 210)
        self.assertEqual(resolve_click(self.rec, {"x": 500, "y": 400})["x"], 500)

    def test_model_admits_incomplete_after_partial_progress(self):
        brain = AgentBrain(registry=Mock(), app_index=Mock(), llm_client=Mock(), state_tracker=self.tracker)
        trace = AgentTurnTrace(utterance="test", model="test")
        trace.steps = [{"tool": "click_at", "ok": True, "verified": True}]
        result = brain._evaluate_completion_claim(trace, "已搜索，但没能在指定应用里搜索。",
                                                   requires_reobserve_after_abort=False)
        self.assertFalse(result["verified_success"])
        self.assertFalse(result["claims_done"])

    def test_partial_reply_keeps_message_and_never_reports_done(self):
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        registry = build_default_tool_registry(app_index=idx, screen_agent=Mock(), uia=Mock(),
            grounder=Mock(), recent_actions_getter=lambda: [], state_tracker=self.tracker)
        llm = Mock(model="mock", supports_vision=False)
        llm.chat_with_tools.return_value = ([{"function": {"name": "reply_user", "arguments":
            {"outcome": "partial", "message": "只完成了第一步。"}}}], "", {})
        brain = AgentBrain(registry=registry, app_index=idx, llm_client=llm, state_tracker=self.tracker)
        result = brain.run_turn("完成两步操作", threading.Event())
        self.assertEqual(result.status, "unverified")
        self.assertFalse(result.verification["verified_success"])
        self.assertEqual(result.final_message, "只完成了第一步。")
