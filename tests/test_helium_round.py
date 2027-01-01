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

from live_pilot.paths import ROOT as REPO_ROOT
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
        sys.path.insert(0, str(REPO_ROOT / "tools"))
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
        src = (REPO_ROOT / "live_pilot/skydive_overlay_app.py").read_text("utf-8")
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


class TestMiniSkydiveUpgradesV064(unittest.TestCase):
    def test_annotate_click_crosshair_negative_origin_and_immutability(self):
        import io
        from live_pilot.desktop_state import CachedFrameRecord
        from live_pilot.visual_targets import annotate_click_crosshair_jpeg, encode_jpeg_resized

        src_img = Image.new("RGB", (960, 540), (20, 35, 70))
        orig_jpg = encode_jpeg_resized(src_img, max_edge=960, quality=90)
        rec = CachedFrameRecord(
            frame_id=1,
            state_revision=1,
            captured_monotonic_ms=10.0,
            fg_hwnd=100,
            focus_hwnd=100,
            fg_title="LeftMonitor",
            width=1920,
            height=1080,
            origin_x=-1920,
            origin_y=0,
            vlm_size=(960, 540),
            vlm_jpeg_bytes=orig_jpg,
        )
        # Center of left negative-origin monitor (-960, 540) maps to thumbnail (480, 270)
        marked_jpg, marker_xy = annotate_click_crosshair_jpeg(rec.vlm_jpeg_bytes, rec, (-960, 540))
        self.assertEqual(marker_xy, (480, 270))
        self.assertNotEqual(marked_jpg, orig_jpg)
        # Original record bytes must remain 100% untouched
        self.assertEqual(rec.vlm_jpeg_bytes, orig_jpg)

        with Image.open(io.BytesIO(marked_jpg)) as im:
            # Center pixel stays unobstructed (dark blue, NOT solid red)
            cr, cg, cb = im.getpixel((480, 270))
            self.assertLess(cr, 90)
            self.assertGreater(cb, cr)
            # Crosshair arm & ring pixels are vividly red
            ar, ag, ab = im.getpixel((480 + 12, 270))
            self.assertGreater(ar, 160)
            self.assertGreater(ar - ab, 60)

        # Out-of-bounds desktop coordinate skips cleanly
        oob_jpg, oob_xy = annotate_click_crosshair_jpeg(orig_jpg, rec, (500, 500))
        self.assertIsNone(oob_xy)
        self.assertEqual(oob_jpg, orig_jpg)

    def test_auto_observe_attaches_crosshair_without_mutating_cached_frame(self):
        import base64
        from live_pilot.visual_targets import encode_jpeg_resized

        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa, vm = Mock(), Mock(independent=True)
        sa.active_target = None
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(960, 540), target_hwnd=100, yielded=False, partial=False, error="", extra={})
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(),
            recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker,
        )
        img_a = Image.new("RGB", (1920, 1080), (18, 28, 52))
        img_b = Image.new("RGB", (1920, 1080), (24, 40, 80))
        fr_a = ScreenFrame(image=img_a, jpeg_bytes=encode_jpeg_resized(img_a, max_edge=960, quality=80))
        fr_b = ScreenFrame(image=img_b, jpeg_bytes=encode_jpeg_resized(img_b, max_edge=960, quality=80))
        frames = iter([fr_a, fr_b, fr_b, fr_b])
        last_fr = [fr_a]

        def _cap():
            try:
                last_fr[0] = next(frames)
            except StopIteration:
                pass
            return last_fr[0]

        seen_msgs = []
        step = [0]

        def _chat(msgs, tools, tok, **kw):
            seen_msgs.append(list(msgs))
            step[0] += 1
            if step[0] == 1:
                return ([{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 960, "y": 540, "space": "desktop"}}}], "", {"wall_ms": 1.0})
            return ([], "已完成点击。", {"wall_ms": 1.0})

        llm = Mock(model="mock-vlm", supports_vision=True)
        llm.chat_with_tools.side_effect = _chat
        brain = AgentBrain(
            registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker,
            capture_fn=_cap, auto_observe_after_action=True, attach_initial_frame=True, enable_inline_wait=False,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="App"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="App"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr = brain.run_turn("点击中间图标", threading.Event())

        self.assertEqual(tr.status, "completed")
        self.assertEqual(len(seen_msgs), 2)
        post_msg = seen_msgs[1][-1]
        parts = post_msg["content"]
        txt = parts[0]["text"]
        self.assertIn("红十字", txt)
        self.assertIn("desktop=(960, 540)", txt)
        self.assertIn("image=(480, 270)", txt)
        sent_url = parts[-1]["image_url"]["url"]
        sent_bytes = base64.b64decode(sent_url.split(",", 1)[1])
        # Cached record bytes must stay clean (unmarked)
        self.assertNotEqual(sent_bytes, tracker.last_observed.vlm_jpeg_bytes)

    def test_hysteresis_compaction_prefix_stability_and_cached_tokens(self):
        from live_pilot.cloud_brain import OpenAICompatBrainClient
        from live_pilot.visual_targets import encode_jpeg_resized
        from tools.analyze_logs import summarize_events

        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa, vm = Mock(), Mock(independent=True)
        sa.active_target = None
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(300, 300), target_hwnd=100, yielded=False, partial=False, error="", extra={})
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(),
            recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker,
        )
        colors = [(20, 20, 20), (80, 20, 20), (20, 110, 20), (20, 20, 150), (160, 160, 20), (200, 50, 180)]
        fr_list = [
            ScreenFrame(
                image=Image.new("RGB", (640, 400), c),
                jpeg_bytes=encode_jpeg_resized(Image.new("RGB", (640, 400), c), max_edge=640, quality=70),
            )
            for c in colors
        ]
        f_idx = [0]

        def _cap():
            fr = fr_list[min(f_idx[0], len(fr_list) - 1)]
            f_idx[0] += 1
            return fr

        req_snapshots = []
        events_logged = []

        class _MemLogger:
            def log(self, ev, data=None, turn_id=None):
                events_logged.append({"event": ev, "data": data or {}, "turn_id": turn_id})

        step = [0]

        def _chat(msgs, tools, tok, **kw):
            req_snapshots.append(list(msgs))
            step[0] += 1
            if step[0] <= 4:
                x = 120 + step[0] * 70
                return (
                    [{"id": f"c{step[0]}", "function": {"name": "click_at", "arguments": {"x": x, "y": 200, "space": "desktop"}}}],
                    "",
                    {"wall_ms": 10.0, "prompt_tokens": 1000, "cached_tokens": 800 if step[0] in (2, 3, 5) else 0},
                )
            return ([], "全部完成。", {"wall_ms": 10.0, "prompt_tokens": 1000, "cached_tokens": 800})

        llm = Mock(model="deepseek-flash", supports_vision=True)
        llm.chat_with_tools.side_effect = _chat
        brain = AgentBrain(
            registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker,
            capture_fn=_cap, auto_observe_after_action=True, attach_initial_frame=True,
            enable_inline_wait=False, max_history_images=1, cache_compact_trigger_images=4,
            event_logger=_MemLogger(),
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="App"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="App"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr = brain.run_turn("连续点击四次测试缓存前缀", threading.Event())

        self.assertEqual(tr.status, "completed")
        self.assertEqual(len(req_snapshots), 5)

        def _img_count(ms):
            return sum(
                1 for m in ms
                if m.get("role") == "user" and isinstance(m.get("content"), list)
                and any(isinstance(p, dict) and p.get("type") == "image_url" for p in m["content"])
            )

        # Hysteresis sequence: 1 -> 2 (exact prefix) -> 3 (exact prefix) -> compact to 1 -> 2 (exact prefix!)
        self.assertEqual([_img_count(s) for s in req_snapshots], [1, 2, 3, 1, 2])
        self.assertEqual(req_snapshots[1][:len(req_snapshots[0])], req_snapshots[0])
        self.assertEqual(req_snapshots[2][:len(req_snapshots[1])], req_snapshots[1])
        self.assertEqual(req_snapshots[4][:len(req_snapshots[3])], req_snapshots[3])

        mc_events = [e for e in events_logged if e["event"] == "model_call"]
        self.assertEqual([e["data"]["history_compacted"] for e in mc_events], [False, False, False, True, False])
        self.assertEqual(mc_events[1]["data"]["cached_tokens"], 800)

        # OpenAICompatBrainClient parses both DeepSeek `prompt_cache_hit_tokens` and OpenAI `prompt_tokens_details.cached_tokens`
        client = OpenAICompatBrainClient(
            api_base="https://api.deepseek.com/v1",
            api_key="sk-test",
            model="deepseek-flash",
            vision_enabled=True,
            thinking_mode="disabled",
        )
        self.addCleanup(client.close)
        with patch.object(client, "_post_json", return_value={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1200, "prompt_cache_hit_tokens": 960, "completion_tokens": 20},
        }):
            _, _, meta_ds = client.chat_with_tools([{"role": "user", "content": "hi"}], [], threading.Event())
        self.assertEqual(meta_ds["cached_tokens"], 960)
        with patch.object(client, "_post_json", return_value={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "prompt_tokens_details": {"cached_tokens": 750}, "completion_tokens": 15},
        }):
            _, _, meta_oa = client.chat_with_tools([{"role": "user", "content": "hi"}], [], threading.Event())
        self.assertEqual(meta_oa["cached_tokens"], 750)

        # analyze_logs aggregates cached_tokens and prompt_cache_hit_pct
        summary = summarize_events([
            {"ts": "2026-12-28T00:00:01", "session_id": "s1", "turn_id": "t1", "event": "model_call",
             "data": {"request_id": "r1", "step": 1, "llm_ms": 200, "prompt_tokens": 1000, "cached_tokens": 0}},
            {"ts": "2026-12-28T00:00:02", "session_id": "s1", "turn_id": "t1", "event": "model_call",
             "data": {"request_id": "r2", "step": 2, "llm_ms": 150, "prompt_tokens": 1000, "cached_tokens": 800}},
            {"ts": "2026-12-28T00:00:03", "session_id": "s1", "turn_id": "t1", "event": "turn_end",
             "data": {"status": "completed", "elapsed_ms": 500, "steps_count": 2}},
        ])
        self.assertEqual(summary["total_cached_tokens"], 800)
        self.assertEqual(summary["prompt_cache_hit_pct"], 40.0)
        self.assertEqual(summary["per_turn"]["t1"]["cached_tokens"], 800)

    def test_auto_observe_transition_sends_mid_640p_and_final_960p_and_static_sends_one(self):
        import base64
        import io
        from live_pilot.visual_targets import encode_jpeg_resized

        def _run_case(frame_seq):
            tracker = DesktopStateTracker()
            self.addCleanup(tracker.close)
            idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
            sa, vm = Mock(), Mock(independent=True)
            sa.active_target = None
            vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(400, 300), target_hwnd=100, yielded=False, partial=False, error="", extra={})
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

            seen_msgs = []
            step = [0]

            def _chat(msgs, tools, tok, **kw):
                seen_msgs.append(list(msgs))
                step[0] += 1
                if step[0] == 1:
                    return ([{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 400, "y": 300, "space": "desktop"}}}], "", {"wall_ms": 1.0})
                return ([], "完成。", {"wall_ms": 1.0})

            llm = Mock(model="mock-vlm", supports_vision=True)
            llm.chat_with_tools.side_effect = _chat
            brain = AgentBrain(
                registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker,
                capture_fn=_cap, auto_observe_after_action=True, attach_initial_frame=True, enable_inline_wait=True,
            )
            with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
                 patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
                 patch("live_pilot.desktop_state.get_window_title_fast", return_value="App"), \
                 patch("live_pilot.agent_brain.get_window_title_fast", return_value="App"), \
                 patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
                brain.run_turn("点开菜单", threading.Event())
            return seen_msgs[1][-1]["content"]

        def _mk(rgb):
            im = Image.new("RGB", (1280, 720), rgb)
            return ScreenFrame(image=im, jpeg_bytes=encode_jpeg_resized(im, max_edge=960, quality=75))

        fr_a, fr_mid, fr_final = _mk((10, 10, 10)), _mk((20, 180, 40)), _mk((240, 240, 240))
        # Animated transition: initial A -> mid B -> final C (settled)
        parts_anim = _run_case([fr_a, fr_mid, fr_final, fr_final, fr_final])
        imgs_anim = [p for p in parts_anim if isinstance(p, dict) and p.get("type") == "image_url"]
        self.assertEqual(len(imgs_anim), 2)
        self.assertIn("第 1 张为过渡中 640p 关键帧", parts_anim[0]["text"])
        self.assertIn("仅对应最后一张最新帧", parts_anim[0]["text"])
        mid_raw = base64.b64decode(imgs_anim[0]["image_url"]["url"].split(",", 1)[1])
        with Image.open(io.BytesIO(mid_raw)) as mid_im:
            self.assertLessEqual(max(mid_im.size), 640)

        # Static/instant change: initial A -> final C -> C -> C (no mid-frame difference)
        parts_static = _run_case([fr_a, fr_final, fr_final, fr_final, fr_final])
        imgs_static = [p for p in parts_static if isinstance(p, dict) and p.get("type") == "image_url"]
        self.assertEqual(len(imgs_static), 1)

    def test_uipi_elevated_blocked_admin_restart_flow(self):
        from live_pilot.agent_brain import AgentTurnTrace
        from live_pilot.skydive_overlay_app import (
            _trace_has_elevated_blocked,
            build_elevated_restart_command,
            launch_elevated_restart,
        )

        tr_blocked = AgentTurnTrace(
            utterance="关掉任务管理器",
            model="deepseek-flash",
            steps=[{"tool": "click_at", "status": "elevated_blocked", "ok": False}],
        )
        tr_ok = AgentTurnTrace(
            utterance="打开记事本",
            model="deepseek-flash",
            steps=[{"tool": "launch_application", "status": "launched", "ok": True}],
        )
        self.assertTrue(_trace_has_elevated_blocked(tr_blocked))
        self.assertFalse(_trace_has_elevated_blocked(tr_ok))

        exe, params, cwd = build_elevated_restart_command(argv=[])
        self.assertIn("LivePilot.pyw", params)
        self.assertIn("--wait-mutex", params)
        self.assertTrue(bool(exe) and bool(cwd))

        # ShellExecuteW > 32 succeeds, <= 32 (e.g. UAC cancel / access denied) returns False
        self.assertTrue(launch_elevated_restart(shell_execute_fn=lambda *a: 42))
        self.assertFalse(launch_elevated_restart(shell_execute_fn=lambda *a: 5))

        # _restart_as_admin MUST NOT shut down when UAC is cancelled, and MUST shut down when accepted
        app = object.__new__(SkydiveOverlayApp)
        app.shutdown = Mock()
        app._show_caption = Mock()
        app.session_logger = Mock()
        with patch("live_pilot.skydive_overlay_app.is_process_elevated", return_value=False), \
             patch("live_pilot.skydive_overlay_app.launch_elevated_restart", return_value=False):
            self.assertFalse(app._restart_as_admin())
            app.shutdown.assert_not_called()
            app._show_caption.assert_called()

        with patch("live_pilot.skydive_overlay_app.is_process_elevated", return_value=False), \
             patch("live_pilot.skydive_overlay_app.launch_elevated_restart", return_value=True):
            self.assertTrue(app._restart_as_admin())
            app.shutdown.assert_called_once()

        # Already elevated -> never shows admin button and never restarts
        app2 = object.__new__(SkydiveOverlayApp)
        app2.admin_btn = Mock()
        app2.admin_btn.winfo_ismapped.return_value = False
        app2.shutdown = Mock()
        with patch("live_pilot.skydive_overlay_app.is_process_elevated", return_value=True):
            app2._show_admin_restart_button()
            app2.admin_btn.pack.assert_not_called()
            self.assertFalse(app2._restart_as_admin())
            app2.shutdown.assert_not_called()


class TestVisualLoopGuardV065(unittest.TestCase):
    def _mk_frame(self, rgb, size=(640, 400)):
        from live_pilot.visual_targets import encode_jpeg_resized
        im = Image.new("RGB", size, rgb)
        return ScreenFrame(image=im, jpeg_bytes=encode_jpeg_resized(im, max_edge=640, quality=70))

    def _run_brain_with_frames(self, utterance, frame_seq, llm_steps, *, supports_vision=True):
        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa, vm = Mock(), Mock(independent=True)
        sa.active_target = None
        vm.click_at.side_effect = lambda x, y, *a, **kw: Mock(
            ok=True, status="posted_unverified", xy=(x, y), target_hwnd=100,
            yielded=False, partial=False, error="", extra={},
        )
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

        seen_msgs = []
        step_iter = iter(llm_steps)

        def _chat(msgs, tools, tok, **kw):
            seen_msgs.append(list(msgs))
            return next(step_iter)

        llm = Mock(model="mock-vlm", supports_vision=supports_vision)
        llm.chat_with_tools.side_effect = _chat
        brain = AgentBrain(
            registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker,
            capture_fn=_cap, auto_observe_after_action=True, attach_initial_frame=True,
            enable_inline_wait=False, strict_guards=False,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Google Maps"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Google Maps"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr = brain.run_turn(utterance, threading.Event())
        return tr, vm, seen_msgs

    def test_pointer_first_skips_tab_batch_and_replans_click(self):
        before = self._mk_frame((235, 240, 230))
        after = self._mk_frame((35, 40, 30))
        tr, vm, seen = self._run_brain_with_frames(
            "打开更新信息", [before, before, after],
            [
                ([{"id": "t", "function": {"name": "press_key", "arguments": {"key": "tab"}}},
                  {"id": "e", "function": {"name": "press_key", "arguments": {"key": "enter"}}}], "", {}),
                ([{"id": "c", "function": {"name": "click_at", "arguments": {"x": 215, "y": 150, "space": "desktop"}}}], "", {}),
                ([{"id": "r", "function": {"name": "reply_user", "arguments": {"message": "已打开"}}}], "", {}),
            ])
        self.assertEqual(tr.steps[0]["status"], "input_nack")
        self.assertIn("pointer_first", str(seen[1]))
        self.assertIn("skipped", str(seen[1]))
        vm.click_at.assert_called_once()

    def test_state_flip_ab_cycle_with_huge_visual_diff_intercepts_and_recovers_or_stops(self):
        # Exact reproduction of real Google Maps failure:
        # S0 (map) -> click right-bottom (2398,1431) -> S1 (street view, 100% pixel diff!)
        # -> click close (2508,236) -> back to S0 (map) -> model tries (2401,1441) again!
        fr_map = self._mk_frame((235, 240, 230), size=(2560, 1528))
        fr_wrong = self._mk_frame((18, 22, 32), size=(2560, 1528))
        fr_sat = self._mk_frame((30, 95, 45), size=(2560, 1528))

        # Case 1A: First loop attempt is intercepted BEFORE click fires; model pivots to bottom-left and succeeds!
        tr_ok, vm_ok, seen_ok = self._run_brain_with_frames(
            "换卫星图",
            [fr_map, fr_wrong, fr_map, fr_sat],
            [
                ([{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 2398, "y": 1431, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
                ([{"id": "c2", "function": {"name": "click_at", "arguments": {"x": 2508, "y": 236, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
                # Attempt to re-click right-bottom (10px jitter -> same 40px cluster!) -> MUST be intercepted before clicking!
                ([{"id": "c3", "function": {"name": "click_at", "arguments": {"x": 2401, "y": 1441, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
                # Model pivots to bottom-left Layers icon -> allowed and completes!
                ([{"id": "c4", "function": {"name": "click_at", "arguments": {"x": 90, "y": 1430, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
                ([], "已切换到卫星图。", {"wall_ms": 1.0}),
            ],
        )
        self.assertEqual(tr_ok.status, "completed")
        self.assertEqual(tr_ok.steps[2]["status"], "loop_prevented")
        # Physical/virtual click was called only 3 times (c1, c2, c4), NEVER for intercepted c3!
        self.assertEqual(vm_ok.click_at.call_count, 3)
        # Model received clear pivot instruction in tool result
        self.assertTrue(any("loop_prevented" in str(m.get("content", "")) for m in seen_ok[3]))

        # Case 1B: Stubborn model repeats the forbidden zone a 2nd time -> hard stop `visual_state_cycle`!
        tr_stop, vm_stop, _ = self._run_brain_with_frames(
            "换卫星图",
            [fr_map, fr_wrong, fr_map, fr_wrong],
            [
                ([{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 2398, "y": 1431, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
                ([{"id": "c2", "function": {"name": "click_at", "arguments": {"x": 2508, "y": 236, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
                ([{"id": "c3", "function": {"name": "click_at", "arguments": {"x": 2401, "y": 1441, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
                ([{"id": "c4", "function": {"name": "click_at", "arguments": {"x": 2405, "y": 1435, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
            ],
        )
        self.assertEqual(tr_stop.status, "stopped")
        self.assertEqual(tr_stop.termination_reason, "visual_state_cycle")
        self.assertEqual(vm_stop.click_at.call_count, 2)

    def test_unit_loop_guard_handles_1step_toggle_3step_cycle_hotkey_dynamic_video_and_no_false_positives(self):
        from live_pilot.desktop_state import CachedFrameRecord, _image_to_grid_gray
        from live_pilot.loop_guard import VisualLoopGuard, has_explicit_repeat_intent

        def _rec(fid, rgb, hwnd=100, title="App"):
            im = Image.new("RGB", (320, 200), rgb)
            return CachedFrameRecord(
                frame_id=fid, state_revision=fid, captured_monotonic_ms=float(fid),
                fg_hwnd=hwnd, focus_hwnd=hwnd, fg_title=title, width=320, height=200,
                grid_gray=_image_to_grid_gray(im),
            )

        # 1. 1-step toggle cycle: S0 -> click A -> S1 -> click A -> S0 -> click A (intercepted!)
        g1 = VisualLoopGuard()
        s0, _ = g1.register_observation(_rec(1, (240, 240, 240)))
        d1 = g1.check_before_action(s0, "click_at", {"x": 500, "y": 500})
        self.assertEqual(d1.decision, "allow")
        s1, _ = g1.register_observation(_rec(2, (20, 20, 20)))
        g1.record_transition(step=1, from_state_id=s0, action_key=d1.action_key, desc=d1.desc, to_state_id=s1, had_visual_change=True)
        d2 = g1.check_before_action(s1, "click_at", {"x": 504, "y": 498})
        self.assertEqual(d2.decision, "allow")
        s_back, rev = g1.register_observation(_rec(3, (240, 240, 240)))
        self.assertEqual(s_back, s0)
        self.assertTrue(rev)
        g1.record_transition(step=2, from_state_id=s1, action_key=d2.action_key, desc=d2.desc, to_state_id=s_back, had_visual_change=True)
        d3 = g1.check_before_action(s_back, "click_at", {"x": 502, "y": 501})
        self.assertEqual(d3.decision, "intercept")
        self.assertEqual(d3.reason, "visual_state_cycle")

        # 2. 3-step cycle: S0 -A-> S1 -B-> S2 -C-> S0 -> A (intercepted!)
        g3 = VisualLoopGuard()
        st0, _ = g3.register_observation(_rec(1, (10, 10, 10)))
        for idx, (xy, col) in enumerate([((100, 100), (200, 10, 10)), ((200, 200), (10, 200, 10)), ((300, 300), (10, 10, 10))], 1):
            cur = g3.current_state_id
            dec = g3.check_before_action(cur, "click_at", {"x": xy[0], "y": xy[1]})
            self.assertEqual(dec.decision, "allow")
            nxt, _ = g3.register_observation(_rec(idx + 1, col))
            g3.record_transition(step=idx, from_state_id=cur, action_key=dec.action_key, desc=dec.desc, to_state_id=nxt, had_visual_change=True)
        self.assertEqual(g3.current_state_id, st0)
        dec_loop3 = g3.check_before_action(st0, "click_at", {"x": 105, "y": 98})
        self.assertEqual(dec_loop3.decision, "intercept")

        # 3. Hotkey cycle (ctrl+tab toggling S0 <-> S1)
        gh = VisualLoopGuard()
        h0, _ = gh.register_observation(_rec(1, (30, 30, 200)))
        dh1 = gh.check_before_action(h0, "hotkey", {"combo": "ctrl+tab"})
        h1, _ = gh.register_observation(_rec(2, (200, 30, 30)))
        gh.record_transition(step=1, from_state_id=h0, action_key=dh1.action_key, desc=dh1.desc, to_state_id=h1, had_visual_change=True)
        dh2 = gh.check_before_action(h1, "hotkey", {"combo": "ctrl+tab"})
        h_back, _ = gh.register_observation(_rec(3, (30, 30, 200)))
        gh.record_transition(step=2, from_state_id=h1, action_key=dh2.action_key, desc=dh2.desc, to_state_id=h_back, had_visual_change=True)
        self.assertEqual(gh.check_before_action(h_back, "hotkey", {"combo": "ctrl+tab"}).decision, "intercept")

        # 4. Dynamic video background (every frame distinct, never revisits same visual state):
        # Periodic fallback catches A -> B -> A -> B -> [A] on clean re-entry, then stops on repeat!
        gd = VisualLoopGuard()
        colors = [(i * 35 % 250, i * 60 % 250, i * 85 % 250) for i in range(1, 10)]
        gd.register_observation(_rec(1, colors[0]))
        for step_idx, xy in enumerate([(100, 100), (500, 500), (104, 98), (505, 497)], 1):
            cur = gd.current_state_id
            d = gd.check_before_action(cur, "click_at", {"x": xy[0], "y": xy[1]})
            self.assertEqual(d.decision, "allow")
            nxt, _ = gd.register_observation(_rec(step_idx + 1, colors[step_idx]))
            gd.record_transition(step=step_idx, from_state_id=cur, action_key=d.action_key, desc=d.desc, to_state_id=nxt, had_visual_change=True)
        d_p1 = gd.check_before_action(gd.current_state_id, "click_at", {"x": 102, "y": 101})
        self.assertEqual(d_p1.decision, "intercept")
        self.assertEqual(d_p1.reason, "action_period_cycle")
        d_p2 = gd.check_before_action(gd.current_state_id, "click_at", {"x": 102, "y": 101})
        self.assertEqual(d_p2.decision, "stop")
        self.assertEqual(d_p2.reason, "action_period_cycle")

        # 5A. Unspecified repeat intent: repeated zoom-in clicks (+) across distinct states MUST stop runaway streak
        # (allow 4, intercept 5th to verify direction/target, hard-stop if repeated without pivot)
        gz = VisualLoopGuard(utterance="放大地图")
        gz.register_observation(_rec(1, (10, 10, 10)))
        for k in range(1, 5):
            cur = gz.current_state_id
            dz = gz.check_before_action(cur, "click_at", {"x": 900, "y": 700, "label": "放大 +"})
            self.assertEqual(dz.decision, "allow")
            nxt, _ = gz.register_observation(_rec(k + 1, (k * 38, k * 38, k * 38)))
            gz.record_transition(step=k, from_state_id=cur, action_key=dz.action_key, target_key=dz.target_key, desc=dz.desc, to_state_id=nxt, had_visual_change=True)
        d5 = gz.check_before_action(gz.current_state_id, "click_at", {"x": 900, "y": 700, "label": "放大 +"})
        self.assertEqual(d5.decision, "intercept")
        self.assertEqual(d5.reason, "repeated_action_streak")

        # 5B. Explicit exact count ("连续放大6次"): allows EXACTLY 6 clicks, blocks 7th!
        gz6 = VisualLoopGuard(utterance="连续放大6次")
        gz6.register_observation(_rec(1, (10, 10, 10)))
        for k in range(1, 7):
            cur = gz6.current_state_id
            dz6 = gz6.check_before_action(cur, "click_at", {"x": 900, "y": 700, "label": "放大 +"})
            self.assertEqual(dz6.decision, "allow")
            nxt, _ = gz6.register_observation(_rec(k + 1, (k * 35, k * 35, k * 35)))
            gz6.record_transition(
                step=k, from_state_id=cur, action_key=dz6.action_key, target_key=dz6.target_key,
                desc=dz6.desc, to_state_id=nxt, had_visual_change=True, exact_scope_matched=dz6.exact_scope_matched,
            )
        d7 = gz6.check_before_action(gz6.current_state_id, "click_at", {"x": 900, "y": 700, "label": "放大 +"})
        self.assertEqual(d7.decision, "stop")
        self.assertEqual(d7.reason, "exact_count_reached")

        # 6. ZERO false positives: revisiting S0 and taking a DIFFERENT action is allowed
        d_new = g1.check_before_action(s0, "click_at", {"x": 80, "y": 180})
        self.assertEqual(d_new.decision, "allow")

        # 7. Explicit repeat intent ("来回切换2次") relaxes threshold
        self.assertTrue(has_explicit_repeat_intent("帮我来回切换2次看看效果"))
        self.assertFalse(has_explicit_repeat_intent("换卫星图"))
        gr = VisualLoopGuard(explicit_repeat_intent=True)
        rs0, _ = gr.register_observation(_rec(1, (240, 240, 240)))
        for k in range(1, 4):
            d_a = gr.check_before_action(rs0, "click_at", {"x": 500, "y": 500})
            self.assertEqual(d_a.decision, "allow")
            rs1, _ = gr.register_observation(_rec(k * 2, (20, 20, 20)))
            gr.record_transition(step=k * 2 - 1, from_state_id=rs0, action_key=d_a.action_key, desc=d_a.desc, to_state_id=rs1, had_visual_change=True)
            d_b = gr.check_before_action(rs1, "click_at", {"x": 200, "y": 200})
            self.assertEqual(d_b.decision, "allow")
            rs_back, _ = gr.register_observation(_rec(k * 2 + 1, (240, 240, 240)))
            gr.record_transition(step=k * 2, from_state_id=rs1, action_key=d_b.action_key, desc=d_b.desc, to_state_id=rs_back, had_visual_change=True)


if __name__ == "__main__":
    unittest.main()
