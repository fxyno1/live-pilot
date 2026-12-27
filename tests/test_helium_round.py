"""Comprehensive offline regressions for the 2026-12-28 Helium hardening round."""

from __future__ import annotations

import json
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from live_pilot.agent_brain import AgentBrain, AgentTurnTrace, prune_history_images
from live_pilot.app_index import AppIndex, InstalledAppEntry
from live_pilot.asr_engine import LocalASREngine
from live_pilot.assistant_local import MicVad
from live_pilot.cloud_brain import BrainSettings, OpenAICompatBrainClient
from live_pilot.desktop_state import DesktopStateTracker
from live_pilot.screen_agent import ScreenFrame
from live_pilot.skydive_overlay_app import SkydiveOverlayApp
from live_pilot.tool_registry import ToolResult, build_default_tool_registry
from live_pilot.visual_mouse import IndependentVisualMouseDriver
from live_pilot.visual_targets import frame_hint, resolve_click, target_list


class HeliumTargetAndFreshnessTests(unittest.TestCase):
    def setUp(self):
        self.tracker = DesktopStateTracker()
        self.addCleanup(self.tracker.close)
        frame = ScreenFrame(image=Image.new("RGB", (1920, 1080), "white"), jpeg_bytes=b"full")
        self.rec, _ = self.tracker.observe_and_cache(
            frame, fg_hwnd=10, focus_hwnd=10, fg_title="Search Results",
            include_ocr=False, ocr_fn=Mock(), extract_fn=Mock(), prepare_vlm_jpeg=False,
        )
        self.rec.vlm_size = (960, 540)
        self.rec.ocr_elements = [
            {"text": "Open", "xy": [200, 100 + i * 20], "bbox": [180, 90 + i * 20, 220, 110 + i * 20]}
            for i in range(4)
        ] + [
            {"text": f"Row{i}", "xy": [360, 100 + (i - 4) * 20], "bbox": [330, 90 + (i - 4) * 20, 390, 110 + (i - 4) * 20]}
            for i in range(4, 42)
        ]

    def test_duplicate_context_and_items_beyond_32(self):
        items = target_list(self.rec)
        self.assertEqual(len(items), 42)
        self.assertEqual(items[41]["ref"], f"{self.rec.frame_id}.42")
        self.assertIn("reg", items[0])
        self.assertIn("ctx", items[0])
        self.assertIn("bbox", items[0])
        # Unique items stay compact (no extra disambiguation bloat)
        self.assertNotIn("reg", items[10])
        # Hint reflects reg/ctx/bbox guidance
        self.assertIn("reg/ctx/bbox", frame_hint(self.rec))

    def test_rejects_bool_float_and_negative_origin_unmarked_thumbnail(self):
        for bad in ({"x": True, "y": 100}, {"x": 100.5, "y": 100}, {"x": "100.0", "y": 100}):
            with self.assertRaisesRegex(ValueError, "missing_or_invalid_point"):
                resolve_click(self.rec, bad)
        self.rec.origin_x = -1920
        self.rec.origin_y = 0
        # Unmarked thumbnail coord (220, 110) falls outside [-1920, 0) but inside [0, 960)
        with self.assertRaisesRegex(ValueError, "ambiguous_coordinate_space"):
            resolve_click(self.rec, {"x": 220, "y": 110})
        with self.assertRaisesRegex(ValueError, "ambiguous_coordinate_space"):
            resolve_click(self.rec, {"x": 220, "y": 110}, typing=True)
        # Explicit desktop coord inside [-1920, 0) passes
        pt = resolve_click(self.rec, {"x": -1000, "y": 200})
        self.assertEqual((pt["x"], pt["y"]), (-1000, 200))

    def test_window_move_dpi_and_revision_zero_staleness(self):
        self.rec.fg_rect = (100, 100, 1100, 900)
        self.rec.fg_dpi = 96
        self.tracker.bump_state_revision("action")
        nack_rev0 = self.tracker.check_coordinate_freshness(
            current_fg_hwnd=10, current_fg_title="Search Results",
            current_fg_rect=(100, 100, 1100, 900), current_fg_dpi=96,
            target_x=500, target_y=500, expected_state_revision=0,
        )
        self.assertIsNotNone(nack_rev0)
        self.assertEqual(nack_rev0["reason"], "stale_state_revision")

        nack_rect = self.tracker.check_coordinate_freshness(
            current_fg_hwnd=10, current_fg_title="Search Results",
            current_fg_rect=(200, 100, 1200, 900), current_fg_dpi=96,
            target_x=500, target_y=500,
        )
        self.assertEqual(nack_rect["reason"], "window_rect_changed")

        nack_dpi = self.tracker.check_coordinate_freshness(
            current_fg_hwnd=10, current_fg_title="Search Results",
            current_fg_rect=(100, 100, 1100, 900), current_fg_dpi=144,
            target_x=500, target_y=500,
        )
        self.assertEqual(nack_dpi["reason"], "window_dpi_changed")

    def test_registry_direct_blank_click_and_scroll_origin_zero(self):
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa, vm = Mock(), Mock(independent=True)
        vm.scroll_at.return_value = Mock(ok=True, status="posted_unverified", xy=(0, 0), target_hwnd=10, yielded=False, partial=False, error="", extra={})
        sa.active_target = None
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(),
            recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=self.tracker,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 10, "focus_hwnd": 10}):
            with patch("live_pilot.desktop_state.get_window_title_fast", return_value="Search Results"):
                with patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
                    r_blank = reg.execute("click_at", {"x": 210, "y": 300}, threading.Event())
                    self.assertFalse(r_blank.ok)
                    self.assertEqual(r_blank.status, "input_nack")
                    self.assertEqual(r_blank.data["reason"], "ambiguous_blank_point")

                    # scroll_at(0, 0) preserves 0 and does not call capture_fn
                    sa.capture_fn.reset_mock()
                    r_scr = reg.execute("scroll_at", {"x": 0, "y": 0, "direction": "down"}, threading.Event())
                    self.assertTrue(r_scr.ok)
                    sa.capture_fn.assert_not_called()
                    self.assertEqual(vm.scroll_at.call_args.args[:2], (0, 0))


class HeliumCompletionAndLoopTests(unittest.TestCase):
    def setUp(self):
        self.tracker = DesktopStateTracker()
        self.addCleanup(self.tracker.close)
        frame = ScreenFrame(image=Image.new("RGB", (640, 480), "white"), jpeg_bytes=b"j")
        self.obs, _ = self.tracker.observe_and_cache(
            frame, fg_hwnd=1, focus_hwnd=1, fg_title="Target App",
            include_ocr=False, ocr_fn=Mock(), extract_fn=Mock(), prepare_vlm_jpeg=False,
        )
        self.obs.ocr_elements = [{"text": "Loaded Card"}]
        self.brain = AgentBrain(
            registry=Mock(), app_index=Mock(), llm_client=Mock(model="mock", supports_vision=False),
            state_tracker=self.tracker, capture_fn=lambda: frame,
        )

    def test_base_none_post_action_is_not_major_change(self):
        t2 = DesktopStateTracker()
        self.addCleanup(t2.close)
        fr = ScreenFrame(image=Image.new("RGB", (320, 200), "white"), jpeg_bytes=b"j")
        _rec, info = t2.record_post_action_frame(fr, fg_hwnd=1, focus_hwnd=1, fg_title="T", prev_record=None, ocr_on_major_change=False, prepare_vlm_jpeg=False)
        self.assertFalse(info["major_change"])

    def test_posted_unverified_not_cleared_by_readonly_or_key(self):
        tr = AgentTurnTrace(utterance="点击按钮", model="mock")
        tr.steps = [
            {"tool": "click_at", "ok": True, "status": "posted_unverified", "verified": False, "visual_change": False},
            {"tool": "list_windows", "ok": True, "status": "ok", "verified": True},
            {"tool": "press_key", "ok": True, "status": "hotkey", "verified": True},
        ]
        ver = self.brain._evaluate_completion_claim(tr, "已点击完成", requires_reobserve_after_abort=False)
        self.assertFalse(ver["verified_success"])
        self.assertIn("posted_without_visible_change", ver["uncertain_reasons"])

        # First unverified step followed by verified second step still leaves first checked if unverified:
        tr.steps = [
            {"tool": "click_at", "ok": True, "status": "posted_unverified", "verified": False, "visual_change": False},
            {"tool": "observe_screen", "ok": True, "status": "observed", "verified": True},
            {"tool": "click_at", "ok": True, "status": "posted_unverified", "verified": False, "visual_change": True},
        ]
        ver2 = self.brain._evaluate_completion_claim(tr, "已点击完成", requires_reobserve_after_abort=False)
        self.assertIn("posted_without_visible_change", ver2["uncertain_reasons"])

    def test_search_page_refused_for_in_app_task_and_sparse_settled_passes(self):
        self.obs.fg_title = "Example - Google 検索 - Google Chrome"
        tr = AgentTurnTrace(utterance="在指定应用里面搜索某个词", model="mock")
        tr.steps = [{"tool": "type_and_enter", "args": {"submit": True}, "ok": True, "verified": True}]
        tr.stage_diag = {"post_submit_auto_changed": True}
        ver = self.brain._evaluate_completion_claim(tr, "已在目标应用里搜索完成。", requires_reobserve_after_abort=False)
        self.assertFalse(ver["verified_success"])
        self.assertIn("target_app_not_reached", ver["uncertain_reasons"])

        # Sparse valid target page (<12 OCR lines) with trailing no_change still passes bounded recheck
        self.obs.fg_title = "Map Viewer"
        self.obs.ocr_elements = [{"text": "Address 123"}]
        tr2 = AgentTurnTrace(utterance="搜索地址", model="mock")
        tr2.steps = [
            {"tool": "type_and_enter", "args": {"submit": True}, "ok": True, "verified": True},
            {"tool": "wait_for_change", "ok": True, "status": "no_change"},
        ]
        tr2.stage_diag = {"post_submit_auto_changed": True}
        ver2 = self.brain._evaluate_completion_claim(tr2, "已定位到目标。", requires_reobserve_after_abort=False)
        self.assertTrue(ver2["verified_success"], ver2)
        self.assertEqual(ver2["verification_reason"], "settled_after_post_submit_change")

    def test_readonly_does_not_wash_failure_and_recovery_clause_works(self):
        tr = AgentTurnTrace(utterance="操作", model="mock")
        tr.steps = [
            {"tool": "click_at", "ok": False, "status": "not_found", "verified": False},
            {"tool": "observe_screen", "ok": True, "status": "observed", "verified": True},
        ]
        ver = self.brain._evaluate_completion_claim(tr, "已完成", requires_reobserve_after_abort=False)
        self.assertIn("unresolved_tool_failure", ver["uncertain_reasons"])

        # Negation in earlier clause recovered in final clause -> NOT reported_incomplete
        tr_ok = AgentTurnTrace(utterance="打开", model="mock")
        tr_ok.steps = [{"tool": "click_at", "ok": True, "status": "posted_unverified", "visual_change": True}]
        ver_ok = self.brain._evaluate_completion_claim(tr_ok, "之前无法打开，现在已重新打开完成。", requires_reobserve_after_abort=False)
        self.assertTrue(ver_ok["verified_success"], ver_ok)

        # Staying on search results page -> reported_incomplete
        ver_stay = self.brain._evaluate_completion_claim(tr_ok, "目前仍停留在搜索结果页，点不开。", requires_reobserve_after_abort=False)
        self.assertIn("reported_incomplete", ver_stay["uncertain_reasons"])

        # Body prose containing word "loading" must not block completion
        self.obs.ocr_elements = [{"text": "This technical article explains lazy loading patterns in web apps."}]
        ver_prose = self.brain._evaluate_completion_claim(tr_ok, "已打开文章", requires_reobserve_after_abort=False)
        self.assertTrue(ver_prose["verified_success"], ver_prose)

    def test_default_mode_stops_jittered_ab_cycle_and_summarizes_progress(self):
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa, vm = Mock(), Mock(independent=True)
        sa.active_target = None
        vm.click_at.return_value = Mock(ok=True, status="posted_unverified", xy=(100, 100), target_hwnd=1, yielded=False, partial=False, error="", extra={})
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(),
            recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=self.tracker,
        )
        seq = [
            [{"function": {"name": "click_at", "arguments": {"x": 100, "y": 100, "space": "desktop"}}}],
            [{"function": {"name": "click_at", "arguments": {"x": 400, "y": 300, "space": "desktop"}}}],
            [{"function": {"name": "click_at", "arguments": {"x": 105, "y": 103, "space": "desktop"}}}],
            [{"function": {"name": "click_at", "arguments": {"x": 404, "y": 298, "space": "desktop"}}}],
        ]
        llm = Mock(model="mock", supports_vision=False)
        llm.chat_with_tools.side_effect = [(tcs, "", {"wall_ms": 1.0}) for tcs in seq]
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, state_tracker=self.tracker, strict_guards=False, auto_observe_after_action=False)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1, "focus_hwnd": 1}):
            with patch("live_pilot.desktop_state.get_window_title_fast", return_value="Target App"):
                with patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
                    tr = brain.run_turn("点击目标", threading.Event())
        self.assertEqual(tr.termination_reason, "action_cycle")
        self.assertIn("已完成步骤：", tr.final_message)

    def test_prune_history_strips_new_frame_hint_format_and_default_one(self):
        msgs = [
            {"role": "user", "content": [
                {"type": "text", "text": "任务\n桌面原点(0,0)，原图1920×1080。文字目标[{\"ref\":\"1.1\"}]"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}},
            ]},
            {"role": "user", "content": [
                {"type": "text", "text": "新帧"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBB"}},
            ]},
        ]
        pruned = prune_history_images(msgs, max_images=1)
        self.assertIsInstance(pruned[0]["content"], str)
        self.assertNotIn("桌面原点", pruned[0]["content"])
        self.assertNotIn("1.1", pruned[0]["content"])
        self.assertEqual(self.brain.max_history_images, 1)


class HeliumVoiceCloudAndTelemetryTests(unittest.TestCase):
    def test_qwen3_hotwords_passed_and_typeerror_fallback(self):
        eng = object.__new__(LocalASREngine)
        eng.backend = "qwen3-asr"
        eng._lock = threading.Lock()
        eng.hotwords_provider = lambda: ["AlphaApp", "BetaTool"]
        stream = Mock()
        stream.result = Mock(text="打开 AlphaApp", lang="zh")
        rec = Mock()
        rec.create_stream.return_value = stream
        eng._recognizer = rec
        eng._ensure_loaded_locked = lambda: None
        res = eng.decode_detailed(b"\x00\x00" * 160)
        self.assertEqual(res.text, "打开 AlphaApp")
        rec.create_stream.assert_called_once_with(hotwords="AlphaApp, BetaTool")

        rec.create_stream.reset_mock()
        rec.create_stream.side_effect = [TypeError("no hotwords"), stream]
        res2 = eng.decode_detailed(b"\x00\x00" * 160)
        self.assertEqual(res2.text, "打开 AlphaApp")
        self.assertEqual(rec.create_stream.call_count, 2)

    def test_micvad_very_quiet_floor_and_dictation_guard(self):
        seen = {}
        for mode in ("标准", "轻声", "很轻"):
            vad = MicVad()
            vad.mode = mode
            vad.engine.cfg = Mock(speech_dbfs=-35.0)
            vad.feed(b"\x00\x00" * 512)
            seen[mode] = vad.effective_speech_dbfs
        self.assertLess(seen["很轻"], seen["轻声"])
        self.assertLess(seen["轻声"], seen["标准"])

        fake_apps = [
            InstalledAppEntry(name="Erlang Documentation", app_id="erlang", source="start_apps", exe_name="", exe_path="", launch_target="erlang_doc"),
            InstalledAppEntry(name="Google Chrome", app_id="chrome.exe", source="registry", exe_name="chrome.exe", exe_path="C:\\chrome.exe", launch_target="chrome.exe"),
        ]
        idx = AppIndex(cache_path=None, scanner=lambda: fake_apps, window_enumerator=lambda **kw: [])
        self.assertEqual(idx.phonetic_candidates_for_utterance("听写：chrome"), [])
        self.assertEqual(idx.phonetic_candidates_for_utterance("切到记事本，键入：chrome"), [])
        cands_ed = idx.phonetic_candidates_for_utterance("不是ed改成chrome")
        self.assertFalse(any("Erlang" in c.name for c in cands_ed))

    def test_cloud_brain_repr_sanitize_and_thinking_disabled(self):
        secret = "sk-SUPERSECRETKEY1234567890"
        s = BrainSettings(provider="cloud", api_key=secret, cloud_model="deepseek-flash", thinking_mode="disabled")
        self.assertNotIn(secret, repr(s))
        c = OpenAICompatBrainClient(api_base="https://api.deepseek.com", api_key=secret, model="deepseek-flash", thinking_mode="disabled")
        seen_bodies = []
        def _fake_post(body, *, timeout_s):
            seen_bodies.append(body)
            return {"choices": [{"message": {"content": '{"found":true,"x":500,"y":400}'}}]}
        c._post_json = _fake_post
        ok, _ms, _msg = c.test_connection()
        self.assertTrue(ok)
        self.assertEqual(seen_bodies[0].get("thinking"), {"type": "disabled"})
        c.locate_icon("btn", b"jpg", threading.Event())
        self.assertEqual(seen_bodies[1].get("thinking"), {"type": "disabled"})
        # Key spanning 160-char slice boundary stays redacted
        raw = ("x" * 150) + secret + "tail"
        self.assertNotIn("SUPERSECRET", c._sanitize_error(raw)[:160])

    def test_analyze_logs_dedup_tool_and_turn_end(self):
        sys.path.insert(0, r"E:\live-pilot\tools")
        import analyze_logs
        events = [
            {"ts": "2026-12-28T00:00:00.000", "session_id": "s1", "turn_id": "t1", "event": "user_input", "data": {"utterance": "u"}},
            {"ts": "2026-12-28T00:00:00.500", "session_id": "s1", "turn_id": "t1", "event": "model_call", "data": {"request_id": "r1", "step": 1, "llm_ms": 500.0}},
            {"ts": "2026-12-28T00:00:00.500", "session_id": "s1", "turn_id": "t1", "event": "model_call", "data": {"request_id": "r1", "step": 1, "llm_ms": 500.0}},
            {"ts": "2026-12-28T00:00:00.600", "session_id": "s1", "turn_id": "t1", "event": "tool_call", "data": {"command_id": "cmd_1", "tool": "click_at", "step": 1, "ok": True, "exec_ms": 40.0, "atomic_actions_count": 1}},
            {"ts": "2026-12-28T00:00:00.600", "session_id": "s1", "turn_id": "t1", "event": "tool_call", "data": {"command_id": "cmd_1", "tool": "click_at", "step": 1, "ok": True, "exec_ms": 40.0, "atomic_actions_count": 1}},
            {"ts": "2026-12-28T00:00:01.000", "session_id": "s1", "turn_id": "t1", "event": "turn_end", "data": {"status": "completed", "elapsed_ms": 1000.0, "steps_count": 1}},
            {"ts": "2026-12-28T00:00:01.000", "session_id": "s1", "turn_id": "t1", "event": "turn_end", "data": {"status": "completed", "elapsed_ms": 1000.0, "steps_count": 1}},
        ]
        s = analyze_logs.summarize_events(events)
        self.assertEqual(s["total_model_calls"], 1)
        self.assertEqual(s["total_tool_calls"], 1)
        self.assertEqual(s["total_atomic_actions"], 1)
        self.assertEqual(s["status_cnt"]["completed"], 1)


class HeliumMouseSafetyAndOverlayTests(unittest.TestCase):
    @patch("live_pilot.visual_mouse.is_window_elevated", return_value=True)
    @patch("live_pilot.visual_mouse._target_root_at", return_value=(99, 88))
    def test_elevated_window_reports_elevated_blocked(self, *_):
        vm = IndependentVisualMouseDriver(gate=None, input_monitor=None, direct_driver=Mock())
        res = vm.click_at(100, 100, token=threading.Event())
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "elevated_blocked")

    @patch("live_pilot.visual_mouse.is_window_elevated", return_value=False)
    @patch("live_pilot.visual_mouse._target_root_at", return_value=(13, 42))
    @patch("live_pilot.independent_input._post_message", return_value=(True, 0))
    @patch("live_pilot.independent_input._screen_to_client", return_value=(10, 10))
    def test_drag_yield_sets_partial_yielded_and_updates_last_xy(self, *_):
        direct = Mock()
        direct.resolve_child_target.return_value = Mock(ok=True, child_hwnd=77, child_class="C", local_xy=(1, 2))
        direct.release_held_mouse.return_value = True
        vm = IndependentVisualMouseDriver(gate=None, input_monitor=None, direct_driver=direct)
        vm._animate_overlay_to = Mock(return_value=(True, ""))
        with patch.object(vm, "_check_yield", side_effect=[None, "user_active"]):
            res = vm.drag(10, 10, 100, 100, token=threading.Event(), steps=4)
        self.assertFalse(res.ok)
        self.assertTrue(res.yielded)
        self.assertTrue(res.partial)
        direct.release_held_mouse.assert_called_once()
        self.assertEqual(vm._last_overlay_xy, None)  # yielded before step 1 move

    def test_overlay_coalescing_dedup_trail_and_perf_stats(self):
        app = object.__new__(SkydiveOverlayApp)
        app.root = Mock()
        app.canvas = Mock()
        app.ui_q = queue.Queue()
        app.closing = False
        app._cursor_pos = (0.0, 0.0)
        app._cursor_angle = 0.0
        app._aa_cursor_win = Mock()
        app._aa_cursor_win.update_bgra.return_value = True
        app._aa_cursor_ok = True
        app.dpi_scale = 1.0
        app._cursor_ids, app.cursor_trail, app._box_items = [], [], []
        app._annotations, app._caption_ids = [], []
        app.session_logger = Mock()
        app.ui_q.put(("point", None, (100, 100, "click", "", None)))
        app.ui_q.put(("point", None, (300, 200, "hover", "", None)))
        with patch("live_pilot.skydive_overlay_app.time.monotonic") as clock:
            for i in range(40):
                clock.return_value = 10.0 + i / 60.0
                app._ui_tick()
        self.assertEqual(app._cursor_pos, (300.0, 200.0))
        self.assertGreaterEqual(len(app.cursor_perf_segments), 1)
        seg = app.cursor_perf_segments[-1]
        self.assertEqual(seg["landing_error_px"], 0.0)
        trail_len = len(app.cursor_trail)
        app._draw_cursor_step(20.0)
        # Dedup-skipped frame must NOT append duplicate trail point
        self.assertEqual(len(app.cursor_trail), trail_len)

    def test_switch_window_side_effect_and_no_azusa_hardcode(self):
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=Mock(), uia=Mock(), grounder=Mock(),
            recent_actions_getter=lambda: [],
        )
        self.assertTrue(reg.get("switch_window").side_effect)
        src = Path(r"E:\live-pilot\live_pilot\skydive_overlay_app.py").read_text("utf-8")
        self.assertNotIn("阿梓喵", src)

    def test_submit_preserves_mid_sentence_correction_and_stops_pure_stop(self):
        app = object.__new__(SkydiveOverlayApp)
        app.gate = Mock(frozen=False)
        app.gate.change.return_value = threading.Event()
        app.entry = Mock()
        app.brain = Mock()
        app.ui_q = queue.Queue()
        app._task_done_events = {}
        app._show_caption = Mock()
        app._set_working = Mock()
        captured = []
        app._run_worker = lambda tok, req, meta=None: captured.append((req, meta))
        with patch("live_pilot.skydive_overlay_app.threading.Thread") as th_cls:
            th_cls.side_effect = lambda target, args, daemon: Mock(start=lambda: target(*args))
            ev = app.submit("等一下，不是 Edge，改成 Chrome", asr_meta={"backend": "sensevoice"})
            self.assertIsNotNone(ev)
            self.assertEqual(captured[0][0], "等一下，不是 Edge，改成 Chrome")
            self.assertEqual(captured[0][1]["raw_transcript"], "等一下，不是 Edge，改成 Chrome")
            # Pure stop word cancels cleanly without invoking brain worker
            ev2 = app.submit("算了")
            self.assertIsNone(ev2)
            self.assertEqual(len(captured), 1)

    def test_default_mode_stops_repeated_hard_blocker_early(self):
        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=Mock(), uia=Mock(), grounder=Mock(),
            recent_actions_getter=lambda: [], state_tracker=tracker,
        )
        reg.execute = lambda *_a, **_k: ToolResult(False, "foreground_blocked", error="lost focus")
        llm = Mock(model="mock", supports_vision=False)
        llm.chat_with_tools.return_value = ([{"function": {"name": "hotkey", "arguments": {"combo": "ctrl+l"}}}], "", {"wall_ms": 1.0})
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker, strict_guards=False, auto_observe_after_action=False)
        tr = brain.run_turn("测试阻塞", threading.Event())
        self.assertEqual(tr.status, "stopped")
        self.assertEqual(tr.termination_reason, "repeated_blocker:foreground_blocked")
        self.assertEqual(len(tr.steps), 5)
        self.assertIn("已完成步骤：", tr.final_message)


class HeliumScrollAndMemoryOptimizationTests(unittest.TestCase):
    def test_prune_history_preserves_coordinate_free_text_digest_and_compacts_old_tools(self):
        ocr_json = json.dumps([
            {"ref": "12.1", "t": "伏见稻荷大社", "xy": [500, 100], "bbox": [400, 80, 600, 120]},
            {"ref": "12.2", "t": "创建于和铜四年", "xy": [500, 200]},
            {"ref": "12.3", "t": "伏见稻荷大社", "xy": [500, 300]},  # duplicate skipped
        ], ensure_ascii=False)
        msgs = [
            {"role": "user", "content": [
                {"type": "text", "text": f"[动作后自动回传新画面] frame_id=12\n桌面原点(0,0)，原图2560×1528。文字目标优先用 target_ref 传对应 ref，xy 已是桌面坐标。{ocr_json}"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}},
            ]},
            {"role": "tool", "tool_call_id": "t1", "content": json.dumps({
                "ok": True, "status": "observed", "command_id": "cmd_1",
                "data": {"elements": [{"text": "X" * 600}]},
            })},
        ]
        # Pad 10 newer messages so tool message falls outside recent 10-message window
        for i in range(10):
            msgs.append({"role": "user", "content": f"step {i}"})
        msgs.append({"role": "user", "content": [
            {"type": "text", "text": "最新帧"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBB"}},
        ]})

        pruned = prune_history_images(msgs, max_images=1, max_digests=6)
        first_txt = pruned[0]["content"]
        self.assertIsInstance(first_txt, str)
        self.assertIn("伏见稻荷大社 | 创建于和铜四年", first_txt)
        self.assertNotIn("12.1", first_txt)
        self.assertNotIn("桌面原点", first_txt)
        self.assertNotIn("bbox", first_txt)
        # Ancient bulky tool receipt was compacted cleanly
        tool_obj = json.loads(pruned[1]["content"])
        self.assertEqual(tool_obj["status"], "observed")
        self.assertNotIn("data", tool_obj)

    def test_post_action_inherits_unchanged_ocr_and_triggers_on_localized_popup(self):
        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        base_img = Image.new("RGB", (640, 400), "white")
        base_fr = ScreenFrame(image=base_img, jpeg_bytes=b"base")
        ocr_mock = Mock(return_value={"ok": True, "width": 640, "height": 400, "lines": [{"text": "按钮A", "bbox": [10, 10, 80, 30]}]})
        extract_mock = Mock(return_value=[{"text": "按钮A", "xy": [45, 20], "bbox": [10, 10, 80, 30]}])
        rec0, _ = tracker.observe_and_cache(
            base_fr, fg_hwnd=100, focus_hwnd=100, fg_title="Chrome",
            include_ocr=True, ocr_fn=ocr_mock, extract_fn=extract_mock, prepare_vlm_jpeg=False,
        )
        self.assertEqual(ocr_mock.call_count, 1)

        # Identical post-action frame inherits OCR refs at 0ms without re-running OCR
        rec1, info1 = tracker.record_post_action_frame(
            base_fr, fg_hwnd=100, focus_hwnd=100, fg_title="Chrome",
            prev_record=rec0, ocr_fn=ocr_mock, extract_fn=extract_mock,
            ocr_on_major_change=True, prepare_vlm_jpeg=False,
        )
        self.assertFalse(info1["ran_ocr"])
        self.assertTrue(info1["ocr_inherited"])
        self.assertEqual(ocr_mock.call_count, 1)
        self.assertEqual(len(rec1.ocr_elements or []), 1)
        self.assertEqual(target_list(rec1)[0]["ref"], f"{rec1.frame_id}.1")

        # Localized popup (~6% area, >=4 tiles, high contrast) triggers fresh OCR despite global_diff < 0.08!
        popup_img = base_img.copy()
        for x in range(160, 340):
            for y in range(100, 190):
                popup_img.putpixel((x, y), (10, 10, 10))
        popup_fr = ScreenFrame(image=popup_img, jpeg_bytes=b"popup")
        _rec2, info2 = tracker.record_post_action_frame(
            popup_fr, fg_hwnd=100, focus_hwnd=100, fg_title="Chrome",
            prev_record=rec1, ocr_fn=ocr_mock, extract_fn=extract_mock,
            ocr_on_major_change=True, prepare_vlm_jpeg=False,
        )
        self.assertTrue(info2["ran_ocr"], info2)
        self.assertEqual(ocr_mock.call_count, 2)

    def test_scroll_boundary_and_oscillation_guards_and_explicit_multi_scroll(self):
        def _make_brain(frame_seq):
            tracker = DesktopStateTracker()
            self.addCleanup(tracker.close)
            idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
            sa, vm = Mock(), Mock(independent=True)
            sa.active_target = None
            vm.scroll_at.return_value = Mock(ok=True, status="posted_unverified", xy=(500, 400), target_hwnd=100, yielded=False, partial=False, error="", extra={})
            reg = build_default_tool_registry(
                app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(),
                recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker,
            )
            it = iter(frame_seq)
            last = [frame_seq[0]]
            def _cap():
                try:
                    last[0] = next(it)
                except StopIteration:
                    pass
                return last[0]
            return tracker, idx, reg, _cap

        # 1. Top/bottom boundary: 3 identical-screen up scrolls -> stops with scroll_boundary_no_progress
        static_fr = ScreenFrame(image=Image.new("RGB", (640, 400), "white"), jpeg_bytes=b"s")
        tracker1, idx1, reg1, cap1 = _make_brain([static_fr] * 10)
        tracker1.observe_and_cache(static_fr, fg_hwnd=100, focus_hwnd=100, fg_title="Article", include_ocr=False, ocr_fn=Mock(), extract_fn=Mock(), prepare_vlm_jpeg=False)
        llm1 = Mock(model="mock", supports_vision=False)
        llm1.chat_with_tools.return_value = ([{"function": {"name": "scroll_at", "arguments": {"x": 320, "y": 200, "direction": "up", "notches": 12}}}], "", {"wall_ms": 1.0})
        b1 = AgentBrain(registry=reg1, app_index=idx1, llm_client=llm1, state_tracker=tracker1, capture_fn=cap1, strict_guards=False, auto_observe_after_action=True)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Article"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Article"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr1 = b1.run_turn("查看页面内容", threading.Event())
        self.assertEqual(tr1.termination_reason, "scroll_boundary_no_progress")
        self.assertEqual(len(tr1.steps), 2)

        # 2. Ping-pong oscillation down(6) -> up(12) -> down(8) -> up(10) even with real visual movement
        moving_frames = [
            ScreenFrame(image=Image.new("RGB", (640, 400), ((i * 50) % 255, (i * 80) % 255, 120)), jpeg_bytes=b"m")
            for i in range(15)
        ]
        tracker2, idx2, reg2, cap2 = _make_brain(moving_frames)
        osc_calls = [
            ([{"function": {"name": "scroll_at", "arguments": {"x": 320, "y": 200, "direction": "down", "notches": 6}}}], "", {"wall_ms": 1.0}),
            ([{"function": {"name": "scroll_at", "arguments": {"x": 320, "y": 200, "direction": "up", "notches": 12}}}], "", {"wall_ms": 1.0}),
            ([{"function": {"name": "scroll_at", "arguments": {"x": 320, "y": 200, "direction": "down", "notches": 8}}}], "", {"wall_ms": 1.0}),
            ([{"function": {"name": "scroll_at", "arguments": {"x": 320, "y": 200, "direction": "up", "notches": 10}}}], "", {"wall_ms": 1.0}),
        ]
        llm2 = Mock(model="mock", supports_vision=False)
        llm2.chat_with_tools.side_effect = osc_calls
        b2 = AgentBrain(registry=reg2, app_index=idx2, llm_client=llm2, state_tracker=tracker2, capture_fn=cap2, strict_guards=False, auto_observe_after_action=True)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Article"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Article"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr2 = b2.run_turn("你帮我查下", threading.Event())
        self.assertEqual(tr2.termination_reason, "scroll_oscillation_loop")
        self.assertEqual(len(tr2.steps), 3)

        # 3. Explicit multi-scroll request ("连续翻10页") is NOT prematurely blocked at 8 scrolls
        tracker3, idx3, reg3, cap3 = _make_brain(moving_frames[1:])
        tracker3.observe_and_cache(moving_frames[0], fg_hwnd=100, focus_hwnd=100, fg_title="Article", include_ocr=False, ocr_fn=Mock(), extract_fn=Mock(), prepare_vlm_jpeg=False)
        explicit_calls = [
            ([{"function": {"name": "scroll_at", "arguments": {"x": 320, "y": 200, "direction": "down", "notches": 6}}}], "", {"wall_ms": 1.0})
            for _ in range(9)
        ] + [([], "已连续翻完页面。", {"wall_ms": 1.0})]
        llm3 = Mock(model="mock", supports_vision=False)
        llm3.chat_with_tools.side_effect = explicit_calls
        b3 = AgentBrain(registry=reg3, app_index=idx3, llm_client=llm3, state_tracker=tracker3, capture_fn=cap3, strict_guards=False, auto_observe_after_action=True)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Article"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Article"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr3 = b3.run_turn("帮我连续翻10页", threading.Event())
        self.assertEqual(tr3.status, "completed")
        self.assertEqual(len(tr3.steps), 9)

    def test_activate_window_no_fuzzy_launch_for_running_browser_and_excluded_fg_safe(self):
        # Running Chrome matched weakly by "Google 地球" must NOT recommend launch_application("Google Chrome")
        fake_apps = [
            InstalledAppEntry(name="Google Chrome", app_id="chrome", source="start_apps", exe_name="chrome.exe", exe_path="", launch_target="shell:AppsFolder\\Chrome"),
        ]
        running_win = Mock(hwnd=1509812, pid=999, exe_name="chrome.exe", title="历史|伏见稻荷大社 - Google Chrome", display_app_name="Google Chrome", is_minimized=False)
        idx = AppIndex(cache_path=None, scanner=lambda: fake_apps, window_enumerator=lambda **kw: [running_win])
        reg = build_default_tool_registry(app_index=idx, screen_agent=Mock(), uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        res = reg.execute("activate_window", {"query": "Google 地球"}, threading.Event())
        self.assertFalse(res.ok)
        self.assertNotIn("launch_application", res.error)

        # Excluded Live Pilot foreground hwnd must NOT falsely trigger title_changed against real target window
        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        fr = ScreenFrame(image=Image.new("RGB", (640, 400), "white"), jpeg_bytes=b"x")
        tracker.observe_and_cache(fr, fg_hwnd=1509812, focus_hwnd=1509812, fg_title="Chrome", include_ocr=False, ocr_fn=Mock(), extract_fn=Mock(), prepare_vlm_jpeg=False)
        nack = tracker.check_coordinate_freshness(
            current_fg_hwnd=3802882, current_fg_title="Live Pilot", exclude_hwnds=(3802882,), target_x=100, target_y=100,
        )
        self.assertIsNone(nack)

    def test_high_res_timer_toggles_cleanly(self):
        app = object.__new__(SkydiveOverlayApp)
        app._hi_res_timer_on = False
        fake_winmm = Mock()
        fake_winmm.timeBeginPeriod.return_value = 0
        fake_winmm.timeEndPeriod.return_value = 0
        with patch("live_pilot.skydive_overlay_app.sys.platform", "win32"), \
             patch("live_pilot.skydive_overlay_app.ctypes.windll", create=True) as windll:
            windll.winmm = fake_winmm
            app._set_high_res_timer(True)
            app._set_high_res_timer(True)  # idempotent
            self.assertTrue(app._hi_res_timer_on)
            fake_winmm.timeBeginPeriod.assert_called_once_with(1)
            app._set_high_res_timer(False)
            app._set_high_res_timer(False)  # idempotent
            self.assertFalse(app._hi_res_timer_on)
            fake_winmm.timeEndPeriod.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
