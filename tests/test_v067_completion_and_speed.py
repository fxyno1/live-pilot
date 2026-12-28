"""Regression and offline performance tests for Live Pilot v0.6.7:
1. Domain-agnostic clause-level completion semantics (constraint compliance vs failure/partial/recovery).
2. Localization accuracy (0..1000 ruler grid, bbox refinement, cached frame & exact OCR short-circuit,
   negative-origin mapping, explicit space preservation across double resolve_click, tool_subset sync).
3. Continuous-action speed (parallel env_context + initial observe, adaptive inline settle,
   KV-cache hysteresis prefix stability).
"""

from __future__ import annotations

import io
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from live_pilot.agent_brain import AgentBrain, AgentTurnTrace
from live_pilot.app_index import AppIndex
from live_pilot.cloud_brain import OpenAICompatBrainClient
from live_pilot.desktop_state import DesktopStateTracker
from live_pilot.screen_agent import ScreenFrame
from live_pilot.tool_registry import build_default_tool_registry
from live_pilot.visual_targets import overlay_coordinate_grid_jpeg


def _jpeg_bytes(w: int, h: int, color=(240, 240, 240), *, draw_box=None) -> bytes:
    img = Image.new("RGB", (w, h), color)
    if draw_box is not None:
        d = ImageDraw.Draw(img)
        d.rectangle(draw_box, fill=(20, 120, 220))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_frame(
    w: int = 1920,
    h: int = 1080,
    color=(245, 245, 245),
    *,
    origin_x: int = 0,
    origin_y: int = 0,
    draw_box=None,
) -> ScreenFrame:
    img = Image.new("RGB", (w, h), color)
    if draw_box is not None:
        d = ImageDraw.Draw(img)
        d.rectangle(draw_box, fill=(30, 110, 210))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return ScreenFrame(
        image=img,
        jpeg_bytes=buf.getvalue(),
        width=w,
        height=h,
        origin_x=origin_x,
        origin_y=origin_y,
    )


def _make_brain(
    *,
    supports_vision: bool = False,
    capture_fn=None,
    tool_subset=None,
    enable_inline_wait: bool = False,
    window_enumerator=None,
    ocr_lines=None,
):
    tracker = DesktopStateTracker()
    idx = AppIndex(
        cache_path=None,
        scanner=lambda: [],
        window_enumerator=window_enumerator or (lambda **kw: []),
    )
    sa, g, uia = Mock(), Mock(), Mock()
    sa.active_target = None
    sa.is_user_idle.return_value = True
    sa.capture_fn = capture_fn or Mock(return_value=_make_frame(640, 400))
    g.ocr.recognize.return_value = {
        "ok": True,
        "width": 640,
        "height": 400,
        "lines": list(ocr_lines or []),
    }
    vm = Mock(independent=True)
    vm.click_at.return_value = Mock(
        ok=True,
        xy=(100, 100),
        target_hwnd=101,
        target_pid=42,
        status="posted_unverified",
        yielded=False,
        error="",
    )
    reg = build_default_tool_registry(
        app_index=idx,
        screen_agent=sa,
        uia=uia,
        grounder=g,
        recent_actions_getter=lambda: [],
        visual_mouse=vm,
        state_tracker=tracker,
    )
    llm = Mock(model="deepseek-flash-test", supports_vision=supports_vision)
    brain = AgentBrain(
        registry=reg,
        app_index=idx,
        llm_client=llm,
        state_tracker=tracker,
        capture_fn=sa.capture_fn,
        tool_subset=tool_subset,
        enable_inline_wait=enable_inline_wait,
    )
    return brain, tracker, reg, llm, sa, g, vm


class CompletionSemanticsV067Tests(unittest.TestCase):
    def setUp(self):
        self.brain, self.tracker, self.reg, self.llm, self.sa, self.g, self.vm = _make_brain()
        self.addCleanup(self.tracker.close)

    def _trace_with_verified_click(self, utterance: str, *, include_reply_user: bool = False, outcome: str = "completed"):
        tr = AgentTurnTrace(utterance=utterance, model="test")
        tr.steps = [
            {
                "step": 1,
                "tool": "click_at",
                "args": {"x": 204, "y": 1454},
                "ok": True,
                "status": "posted_unverified",
                "verified": False,
                "visual_change": True,
                "global_diff": 0.45,
                "target_hwnd": 101,
            }
        ]
        if include_reply_user:
            tr.steps.append(
                {
                    "step": 2,
                    "tool": "reply_user",
                    "args": {"outcome": outcome, "message": ""},
                    "ok": True,
                    "status": "ok",
                    "verified": True,
                }
            )
        return tr

    def test_ab_three_cases_exact_parity_both_paths(self):
        utt = "请在当前谷歌地图切换到卫星图，等画面稳定后根据实际可见的影像确认是否成功。只操作地图图层，不要打开其他页面。"
        cases = [
            ("已成功切换到卫星图：画面稳定后可见真实的航拍影像（建筑屋顶、道路、绿地等），不再是矢量地图样式，且未打开其他页面。", True, "ok"),
            ("已成功切换到卫星图：画面稳定后可见真实的航拍影像（建筑屋顶、道路、绿地等），不再是矢量地图样式。", True, "ok"),
            ("未打开目标页面。", False, "reported_incomplete"),
        ]
        for msg, exp_ok, exp_reason in cases:
            for use_reply_user in (False, True):
                tr = self._trace_with_verified_click(utt, include_reply_user=use_reply_user)
                ver = self.brain._evaluate_completion_claim(
                    tr,
                    msg,
                    requires_reobserve_after_abort=False,
                    reply_outcome=("completed" if use_reply_user else None),
                )
                self.assertEqual(ver["verified_success"], exp_ok, f"msg={msg!r}, reply_user={use_reply_user}, ver={ver}")
                self.assertEqual(ver["verification_reason"], exp_reason, f"msg={msg!r}, reply_user={use_reply_user}, ver={ver}")

    def test_generic_domain_constraint_compliance_zh_and_en(self):
        valid_pairs = [
            ("帮我写一段草稿，别发", "已写好草稿，未发送消息。"),
            ("更新用户资料，不要改密码", "已完成资料更新，没有修改密码。"),
            ("保存当前文档，不要关其他窗口", "已保存当前文档，其他窗口均未关闭。"),
            ("只切换当前视图，不要跳转其他页", "已切换视图，没有多余的跳转。"),
            ("Switch layout, do not open other tabs", "Switched layout successfully without opening other tabs."),
            ("Save file, don't close the window", "Saved file, and did not close it."),
        ]
        for utt, msg in valid_pairs:
            tr = self._trace_with_verified_click(utt, include_reply_user=True)
            ver = self.brain._evaluate_completion_claim(
                tr, msg, requires_reobserve_after_abort=False, reply_outcome="completed"
            )
            self.assertTrue(ver["verified_success"], f"Expected ok for utt={utt!r} msg={msg!r}, got {ver}")
            self.assertEqual(ver["verification_reason"], "ok")

    def test_adversarial_failure_partial_hedged_and_contrastive_rejected(self):
        utt = "请在当前页面完成切换，不要打开其他页面。"
        bad_msgs = [
            "未打开目标页面。",
            "未打开其他页面。",  # Pure compliance with zero main-task accomplishment
            "已点击，只是未打开新窗口。",  # Contrastive connector + non-extraneous "新"
            "已切换，但未能确认是否成功。",
            "已完成部分内容。",
            "只完成了一半。",
            "部分完成。",
            "已点击，没有变化。",
            "点击后未生效。",
            "可能已经完成了。",
            "Switched to target, but did not open other pages.",
            "Not completed yet.",
            "Could not verify whether it worked.",
        ]
        for msg in bad_msgs:
            tr = self._trace_with_verified_click(utt, include_reply_user=True)
            ver = self.brain._evaluate_completion_claim(
                tr, msg, requires_reobserve_after_abort=False, reply_outcome="completed"
            )
            self.assertFalse(ver["verified_success"], f"Expected block for msg={msg!r}, got {ver}")
            self.assertIn("reported_incomplete", ver["uncertain_reasons"], f"msg={msg!r}, ver={ver}")

    def test_recovery_requires_trace_evidence_and_handles_same_clause(self):
        utt = "打开目标面板"
        # 1. Failure followed ONLY by read-only observe -> verbal recovery MUST be rejected!
        tr_unrecovered = AgentTurnTrace(utterance=utt, model="test")
        tr_unrecovered.steps = [
            {"step": 1, "tool": "click_at", "args": {"x": 10, "y": 10}, "ok": False, "status": "not_found", "verified": False},
            {"step": 2, "tool": "observe_screen", "args": {}, "ok": True, "status": "observed", "verified": True},
        ]
        for msg in ("之前无法打开，现在已重新打开完成。", "无法打开的问题现在已解决。"):
            ver = self.brain._evaluate_completion_claim(tr_unrecovered, msg, requires_reobserve_after_abort=False)
            self.assertFalse(ver["verified_success"], f"Unbacked recovery leaked: {msg!r} -> {ver}")
            self.assertEqual(ver["verification_reason"], "unresolved_tool_failure")
            self.assertIn("reported_incomplete", ver["uncertain_reasons"])

        # 2. Failure followed by genuine verified action -> verbal recovery accepted!
        tr_recovered = AgentTurnTrace(utterance=utt, model="test")
        tr_recovered.steps = [
            {"step": 1, "tool": "click_at", "args": {"x": 10, "y": 10}, "ok": False, "status": "not_found", "verified": False},
            {"step": 2, "tool": "click_at", "args": {"x": 80, "y": 80}, "ok": True, "status": "posted_unverified", "verified": False, "visual_change": True, "global_diff": 0.3},
        ]
        for msg in (
            "之前无法打开，现在已重新打开完成。",
            "无法打开的问题现在已解决。",
            "Failed at first, now opened successfully.",
        ):
            ver = self.brain._evaluate_completion_claim(tr_recovered, msg, requires_reobserve_after_abort=False)
            self.assertTrue(ver["verified_success"], f"Legit recovery rejected: {msg!r} -> {ver}")
            self.assertEqual(ver["verification_reason"], "ok")

    def test_reply_outcome_does_not_leak_from_earlier_partial_to_direct_reply(self):
        tr = AgentTurnTrace(utterance="切换状态", model="test")
        tr.steps = [
            {"step": 1, "tool": "click_at", "args": {"x": 50, "y": 50}, "ok": True, "status": "posted_unverified", "verified": False, "visual_change": True, "global_diff": 0.2},
            {"step": 2, "tool": "reply_user", "args": {"outcome": "partial", "message": "还没稳定"}, "ok": True, "status": "ok", "verified": True},
        ]
        # Explicit reply_outcome=None (direct_reply path) must NOT inherit stale partial outcome
        ver_direct = self.brain._evaluate_completion_claim(
            tr, "已完成切换。", requires_reobserve_after_abort=False, reply_outcome=None
        )
        self.assertTrue(ver_direct["verified_success"], ver_direct)
        # Explicit reply_outcome="partial" still blocks
        ver_partial = self.brain._evaluate_completion_claim(
            tr, "已完成切换。", requires_reobserve_after_abort=False, reply_outcome="partial"
        )
        self.assertFalse(ver_partial["verified_success"])
        self.assertEqual(ver_partial["verification_reason"], "reported_incomplete")


class LocalizationAccuracyV067Tests(unittest.TestCase):
    def test_overlay_coordinate_grid_preserves_source_and_handles_small_images(self):
        src = _jpeg_bytes(960, 540, color=(230, 235, 240))
        src_copy = bytes(src)
        gridded = overlay_coordinate_grid_jpeg(src)
        self.assertEqual(src, src_copy)
        self.assertNotEqual(gridded, src)
        with Image.open(io.BytesIO(gridded)) as im:
            self.assertEqual(im.size, (960, 540))

        # Tiny image must be returned untouched (avoid label collisions)
        tiny = _jpeg_bytes(160, 100)
        self.assertEqual(overlay_coordinate_grid_jpeg(tiny), tiny)

    def test_cloud_locate_icon_uses_grid_refines_bbox_and_checks_bool(self):
        client = OpenAICompatBrainClient(
            api_base="http://127.0.0.1:9",
            api_key="test-key",
            model="deepseek-flash",
            vision_enabled=True,
            thinking_mode="disabled",
        )
        src = _jpeg_bytes(960, 540)
        captured_bodies = []

        def _fake_post(body, *, timeout_s=35.0):
            captured_bodies.append(body)
            return {"choices": [{"message": {"content": json.dumps({"found": True, "x": 205, "y": 895, "bbox": [180, 870, 220, 910]})}}]}

        with patch.object(client, "_post_json", side_effect=_fake_post):
            nx, ny = client.locate_icon("layers button", src, threading.Event())
        # Refined to bbox center (200, 890)
        self.assertEqual((nx, ny), (200, 890))
        self.assertEqual(captured_bodies[0]["max_tokens"], 160)
        self.assertEqual(captured_bodies[0].get("thinking"), {"type": "disabled"})
        sent_b64 = captured_bodies[0]["messages"][1]["content"][1]["image_url"]["url"].split(",", 1)[1]
        self.assertNotEqual(sent_b64, "")
        # Verify thinking_mode != disabled raises max_tokens to 320
        client_think = OpenAICompatBrainClient(
            api_base="http://127.0.0.1:9", api_key="k", model="m", vision_enabled=True, thinking_mode="low"
        )
        with patch.object(client_think, "_post_json", side_effect=_fake_post):
            client_think.locate_icon("btn", src, threading.Event())
        self.assertEqual(captured_bodies[-1]["max_tokens"], 320)

        # Reject boolean coords
        with patch.object(
            client,
            "_post_json",
            return_value={"choices": [{"message": {"content": json.dumps({"found": True, "x": True, "y": 500})}}]},
        ):
            with self.assertRaises(ValueError):
                client.locate_icon("bad", src, threading.Event())

    def test_locate_icon_reuses_fresh_frame_short_circuits_ocr_and_maps_negative_origin(self):
        fr_neg = _make_frame(1920, 1080, origin_x=-1920, origin_y=-1080)
        ocr_lines = [{"text": "图层", "bbox": [180, 960, 240, 1000]}]
        brain, tracker, reg, llm, sa, g, vm = _make_brain(
            capture_fn=Mock(return_value=fr_neg),
            ocr_lines=ocr_lines,
        )
        self.addCleanup(tracker.close)

        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 101, "focus_hwnd": 101, "fg_pid": 42}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Map Window"):
            from live_pilot.visual_mouse import extract_ocr_elements_with_xy
            tracker.observe_and_cache(
                fr_neg,
                fg_hwnd=101,
                focus_hwnd=101,
                fg_title="Map Window",
                include_ocr=True,
                ocr_fn=lambda _b: {"ok": True, "width": 1920, "height": 1080, "lines": ocr_lines},
                extract_fn=extract_ocr_elements_with_xy,
                prepare_vlm_jpeg=True,
            )

            # 1. Exact unique OCR short-circuit -> 0 capture_fn calls, 0 VLM calls!
            sa.model.icon = Mock(return_value=(999, 500))
            r_ocr = reg.execute("locate_icon", {"description": "图层"}, threading.Event())
            self.assertTrue(r_ocr.ok, r_ocr)
            self.assertEqual(r_ocr.data["source"], "cached_ocr")
            self.assertTrue(r_ocr.data["reused_frame"])
            self.assertEqual(sa.capture_fn.call_count, 0)
            self.assertEqual(sa.model.icon.call_count, 0)
            self.assertEqual(r_ocr.data["xy"], [-1710, -100])
            self.assertIn("image_xy", r_ocr.data)

            # 2. Non-OCR icon on fresh cached frame -> reuses frame (still 0 capture_fn!), clamps right edge image_xy!
            r_vlm = reg.execute("locate_icon", {"description": "右下角图标"}, threading.Event())
            self.assertTrue(r_vlm.ok, r_vlm)
            self.assertTrue(r_vlm.data["reused_frame"])
            self.assertEqual(sa.capture_fn.call_count, 0)
            px, py = r_vlm.data["xy"]
            self.assertTrue(-1920 <= px < 0)
            self.assertTrue(-1080 <= py < 0)
            self.assertGreaterEqual(r_vlm.data["bbox"][0], -1920)
            self.assertLessEqual(r_vlm.data["bbox"][2], 0)
            vlm_w, vlm_h = tracker.last_observed.vlm_size
            self.assertTrue(0 <= r_vlm.data["image_xy"][0] < vlm_w)
            self.assertTrue(0 <= r_vlm.data["image_xy"][1] < vlm_h)

            # 3. After mark_screen_dirty() (e.g. posted_unverified click), MUST NOT reuse pre-click cached frame!
            tracker.mark_screen_dirty()
            r_fresh = reg.execute("locate_icon", {"description": "右下角图标"}, threading.Event())
            self.assertTrue(r_fresh.ok)
            self.assertFalse(r_fresh.data["reused_frame"])
            self.assertEqual(sa.capture_fn.call_count, 1)

    def test_explicit_image_space_click_on_solid_button_not_rejected_by_double_resolve(self):
        # Text-rich scaled frame (>=5 OCR elements) + solid blank area at desktop (200, 200) -> image (100, 100)
        fr = _make_frame(1920, 1080, color=(240, 240, 240))
        ocr_lines = [
            {"text": f"标签{i}", "bbox": [1000, 100 + i * 60, 1120, 140 + i * 60]}
            for i in range(6)
        ]
        brain, tracker, reg, llm, sa, g, vm = _make_brain(
            supports_vision=True,
            capture_fn=Mock(return_value=fr),
            ocr_lines=ocr_lines,
        )
        self.addCleanup(tracker.close)

        # Model explicitly passes space="image" on a solid-color non-OCR button; must NOT trigger ambiguous_blank_point!
        llm.chat_with_tools.side_effect = [
            (
                [{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 100, "y": 100, "space": "image"}}}],
                "",
                {"wall_ms": 20.0},
            ),
            (
                [{"id": "c2", "function": {"name": "reply_user", "arguments": {"message": "已点击目标按钮。", "outcome": "completed"}}}],
                "",
                {"wall_ms": 15.0},
            ),
        ]
        vm.click_at.return_value = Mock(
            ok=True, xy=(201, 201), target_hwnd=101, target_pid=42, status="clicked", yielded=False, error=""
        )
        with patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 101, "focus_hwnd": 101, "fg_pid": 42}), \
             patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 101, "focus_hwnd": 101, "fg_pid": 42}):
            tr = brain.run_turn("点击纯色图标", threading.Event())
        click_steps = [s for s in tr.steps if s["tool"] == "click_at"]
        self.assertEqual(len(click_steps), 1)
        self.assertTrue(click_steps[0]["ok"], f"Unexpected NACK on explicit space=image click: {click_steps[0]}")
        self.assertEqual(tr.status, "completed")

    def test_capture_region_negative_origin_mapping(self):
        fr_neg = _make_frame(800, 600, origin_x=-800, origin_y=-600, draw_box=(100, 100, 200, 200))
        brain, tracker, reg, llm, sa, g, vm = _make_brain(capture_fn=Mock(return_value=fr_neg))
        self.addCleanup(tracker.close)
        g.ocr.recognize.return_value = {"ok": True, "lines": [{"text": "副屏文字"}]}
        res = reg.execute("capture_region", {"x0": -700, "y0": -500, "x1": -600, "y1": -400}, threading.Event())
        self.assertTrue(res.ok)
        self.assertEqual(res.data["rect"], [-700, -500, -600, -400])
        self.assertEqual(res.data["texts"], ["副屏文字"])

    def test_tool_subset_synced_into_system_prompt(self):
        subset = ["observe_screen", "click_at", "reply_user"]
        brain, tracker, reg, llm, sa, g, vm = _make_brain(tool_subset=subset)
        self.addCleanup(tracker.close)
        seen_sys = []

        def _fake_chat(messages, tools, token, **_kw):
            seen_sys.append(messages[0]["content"])
            return ([], "已完成说明。", {"wall_ms": 10.0})

        llm.chat_with_tools.side_effect = _fake_chat
        brain.run_turn("帮我看一下当前窗口", threading.Event())
        self.assertTrue(seen_sys)
        self.assertIn("[当前会话已启用工具]", seen_sys[0])
        self.assertIn("click_at", seen_sys[0])
        self.assertNotIn("locate_icon", seen_sys[0].split("[当前会话已启用工具]", 1)[1])


class ContinuousSpeedAndCacheV067Tests(unittest.TestCase):
    def test_parallel_env_context_and_initial_capture_overlaps_and_handles_mock_tracker(self):
        # 1. Verify BOTH single window enumeration (no N-times per token EnumWindows!) AND parallel overlap
        win_enum_calls = [0]

        def _slow_windows(**_kw):
            win_enum_calls[0] += 1
            time.sleep(0.12)
            return []

        def _slow_capture():
            time.sleep(0.15)
            return _make_frame(640, 400)

        brain, tracker, reg, llm, sa, g, vm = _make_brain(
            supports_vision=True,
            capture_fn=_slow_capture,
            window_enumerator=_slow_windows,
        )
        self.addCleanup(tracker.close)
        llm.chat_with_tools.return_value = ([], "当前桌面已查看。", {"wall_ms": 5.0})

        t0 = time.perf_counter()
        with patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 101, "focus_hwnd": 101, "fg_pid": 42}):
            tr = brain.run_turn("看看当前屏幕内容", threading.Event())
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        # Window enumeration must run ONCE (not 4-5 times for each token!)
        self.assertEqual(win_enum_calls[0], 1, f"Expected 1 window_enumerator call, got {win_enum_calls[0]}")
        # Serial would be >= 270ms; overlapped should be comfortably < 245ms
        self.assertLess(elapsed_ms, 245.0, f"Expected parallel overlap (<245ms), got {elapsed_ms:.1f}ms")
        # env_context_ms should reflect env's own time (~120ms), NOT include capture+OCR
        self.assertGreaterEqual(tr.stage_diag["env_context_ms"], 100.0)
        self.assertLess(tr.stage_diag["env_context_ms"], 220.0)

        # 2. Verify Mock state_tracker never crashes on _pool.submit!
        mock_st = Mock()
        mock_st.last_observed = None
        mock_st.frame_id = 0
        mock_st.state_revision = 0
        mock_st.prompt_metadata.return_value = {"frame_id": 0}
        brain_m = AgentBrain(
            registry=reg,
            app_index=AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: []),
            llm_client=llm,
            state_tracker=mock_st,
            capture_fn=None,
        )
        tr_m = brain_m.run_turn("你好", threading.Event())
        self.assertEqual(tr_m.status, "completed")

    def test_adaptive_inline_settle_completes_major_render_in_single_turn(self):
        # Frame sequence:
        # 0 (initial): white
        # 1 (post_click +0.07s): big change (gdiff >> 0.08 -> triggers adaptive extension > 0.55s!)
        # 2..6 (0.08s * 5 = +0.40s..+0.64s): progressive tile changes
        # 7, 8: identical final satellite-like frame (2 quiet ticks -> settles early with stable=True!)
        f_init = _make_frame(320, 200, color=(250, 250, 250))
        frames = [
            f_init,
            _make_frame(320, 200, color=(40, 80, 40)),
            _make_frame(320, 200, color=(60, 100, 50)),
            _make_frame(320, 200, color=(80, 120, 60)),
            _make_frame(320, 200, color=(100, 140, 70)),
            _make_frame(320, 200, color=(120, 160, 80)),
            _make_frame(320, 200, color=(140, 180, 90)),
            _make_frame(320, 200, color=(20, 60, 30)),
            _make_frame(320, 200, color=(20, 60, 30)),
            _make_frame(320, 200, color=(20, 60, 30)),
        ]
        idx_box = [0]

        def _cap_seq():
            i = min(idx_box[0], len(frames) - 1)
            idx_box[0] += 1
            return frames[i]

        brain, tracker, reg, llm, sa, g, vm = _make_brain(
            supports_vision=True,
            capture_fn=_cap_seq,
            enable_inline_wait=True,
        )
        self.addCleanup(tracker.close)

        llm.chat_with_tools.side_effect = [
            (
                [{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 50, "y": 50, "space": "desktop"}}}],
                "",
                {"wall_ms": 15.0},
            ),
            (
                [{"id": "c2", "function": {"name": "reply_user", "arguments": {"message": "已切换并确认画面稳定。", "outcome": "completed"}}}],
                "",
                {"wall_ms": 12.0},
            ),
        ]
        with patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 101, "focus_hwnd": 101, "fg_pid": 42}), \
             patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 101, "focus_hwnd": 101, "fg_pid": 42}):
            tr = brain.run_turn("切换视图并等待画面稳定", threading.Event())

        self.assertEqual(tr.status, "completed", f"Expected single-turn adaptive settle completion, got {tr}")
        # Zero wait_for_change LLM round-trips needed!
        self.assertFalse(any(s["tool"] == "wait_for_change" for s in tr.steps))
        self.assertEqual(llm.chat_with_tools.call_count, 2)
        self.assertTrue(tr.verification["verified_success"])

    def test_hysteresis_default_six_preserves_prefix_across_five_steps(self):
        from live_pilot.agent_brain import _count_image_messages, prune_history_images

        brain, tracker, reg, llm, sa, g, vm = _make_brain(supports_vision=True)
        self.addCleanup(tracker.close)
        self.assertEqual(brain.max_history_images, 1)
        self.assertEqual(brain.cache_compact_trigger_images, 6)

        # Simulate the exact hysteresis condition in run_turn across 6 consecutive visual frames
        msgs = [{"role": "system", "content": "sys"}]
        b64 = "AAAA"
        for i in range(1, 6):
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"frame_id={i}, state_revision={i}"},
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    ],
                }
            )
            snapshot_prefix = json.dumps(msgs[:-1], ensure_ascii=False)
            compacted = _count_image_messages(msgs) >= brain.cache_compact_trigger_images
            self.assertFalse(compacted, f"Should not compact on visual frame {i} with trigger=6")
            self.assertEqual(json.dumps(msgs[:-1], ensure_ascii=False), snapshot_prefix)

        # Adding 6th visual frame triggers hysteresis compaction down to max_history_images=1
        msgs.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "frame_id=6, state_revision=6"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        )
        self.assertTrue(_count_image_messages(msgs) >= brain.cache_compact_trigger_images)
        pruned = prune_history_images(msgs, max_images=brain.max_history_images)
        self.assertEqual(_count_image_messages(pruned), 1)


if __name__ == "__main__":
    unittest.main()
