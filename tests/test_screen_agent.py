"""Unit and regression tests for the Skydive-style ScreenAgent and SkydiveOverlayApp engine."""

from __future__ import annotations

import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from live_pilot.app_handoff import WindowInfo
from live_pilot.assistant_local import Cancelled, Gate, LocalModel
from live_pilot.independent_input import DeliveryReceipt, ResolvedChildTarget
from live_pilot.input_monitor import PhysicalInputMonitor, PointerStateTracker
from live_pilot.screen_agent import (
    ScreenAgent,
    ScreenCommand,
    ScreenExecutor,
    ScreenFrame,
    WindowTargetSnapshot,
    compute_screen_diff,
    extract_text_matches,
    find_text_on_screen,
    is_sensitive_action,
    parse_screen_command,
)
from live_pilot.task_controller import UnifiedInputSubmitter


def _make_frame(color=(20, 24, 32), size=(800, 600), mark=None) -> ScreenFrame:
    im = Image.new("RGB", size, color)
    if mark is not None:
        ImageDraw.Draw(im).rectangle(mark, fill=(240, 240, 250))
    return ScreenFrame(image=im, jpeg_bytes=b"jpg", vlm_jpeg_bytes=b"vlm", width=size[0], height=size[1])


def _make_snapshot(hwnd=500, pid=999, title="Demo Target", cls="TestCls", rect=(100, 100, 700, 500)) -> WindowTargetSnapshot:
    return WindowTargetSnapshot(
        hwnd=hwnd,
        pid=pid,
        title=title,
        cls=cls,
        exe_name="demo.exe",
        app_category="other",
        display_app_name=title,
        client_rect_screen=rect,
        window_rect=rect,
        dpi=96,
        focus_hwnd=0,
    )


class ScreenAgentParsingAndOcrTests(unittest.TestCase):
    def test_extract_text_matches_spaced_cjk_ambiguity_and_exclude_rect(self):
        lines = [
            {"words": [
                {"text": "O", "x": 25, "y": 193, "w": 22, "h": 22},
                {"text": "阿", "x": 61, "y": 195, "w": 20, "h": 19},
                {"text": "梓", "x": 81, "y": 194, "w": 21, "h": 20},
                {"text": "喵", "x": 103, "y": 194, "w": 20, "h": 20},
            ]},
            {"words": [
                {"text": "阿梓喵", "x": 400, "y": 550, "w": 60, "h": 20},
            ]},
        ]
        hits = extract_text_matches("阿梓喵", lines, exclude_rects=[(380, 530, 500, 590)])
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].center_xy, (92, 204))

        # Without exclusion returns both matches sorted top-to-bottom
        both = extract_text_matches("阿梓喵", lines)
        self.assertEqual(len(both), 2)
        self.assertEqual(both[0].center_xy, (92, 204))
        self.assertEqual(both[1].center_xy, (430, 560))

        # 1-char WinRT OCR confusion fallback (when exact match misses)
        typo_lines = [
            {"words": [{"text": "无", "x": 10, "y": 10, "w": 20, "h": 20}, {"text": "应", "x": 32, "y": 10, "w": 20, "h": 20}, {"text": "区", "x": 54, "y": 10, "w": 20, "h": 20}]},
            {"words": [{"text": "网", "x": 10, "y": 50, "w": 20, "h": 20}, {"text": "页", "x": 32, "y": 50, "w": 20, "h": 20}, {"text": "右", "x": 54, "y": 50, "w": 20, "h": 20}, {"text": "腱", "x": 76, "y": 50, "w": 20, "h": 20}]},
        ]
        h_noop = extract_text_matches("无响应区", typo_lines)
        self.assertEqual(len(h_noop), 1)
        self.assertEqual(h_noop[0].source, "ocr_fuzzy")
        h_right = extract_text_matches("网页右键", typo_lines)
        self.assertEqual(len(h_right), 1)
        self.assertEqual(h_right[0].source, "ocr_fuzzy")

    def test_bw_fallback_finds_dark_mode_text(self):
        ocr = Mock()
        ocr.recognize.side_effect = [
            {"ok": True, "lines": []},
            {"ok": True, "lines": [{"words": [{"text": "提交", "x": 100, "y": 200, "w": 40, "h": 20}]}]},
        ]
        hits = find_text_on_screen("提交", ocr, _make_frame())
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].source, "ocr_bw")
        self.assertEqual(ocr.recognize.call_count, 2)

    def test_parse_screen_commands_deterministic_cross_app_and_relay(self):
        self.assertEqual(parse_screen_command("阿梓喵在哪").kind, "locate")
        self.assertEqual(parse_screen_command("阿梓喵在哪").target, "阿梓喵")
        self.assertEqual(parse_screen_command("帮我指一下设置").kind, "locate")
        self.assertEqual(parse_screen_command("点击阿梓喵").kind, "click")
        self.assertEqual(parse_screen_command("点一下阿梓喵").target, "阿梓喵")
        self.assertEqual(parse_screen_command("双击项目说明").kind, "double_click")
        self.assertEqual(parse_screen_command("右键回收站").kind, "right_click")
        self.assertEqual(parse_screen_command("向上滚").direction, "up")
        self.assertEqual(parse_screen_command("往下滑").direction, "down")
        self.assertEqual(parse_screen_command("向上滚动两下").notches, 2)
        self.assertEqual(parse_screen_command("输入：你好世界").kind, "type")
        self.assertEqual(parse_screen_command("输入：你好世界").text, "你好世界")
        self.assertEqual(parse_screen_command("按 Ctrl+F").kind, "hotkey")
        self.assertEqual(parse_screen_command("按 Ctrl+F").text, "ctrl+f")
        self.assertEqual(parse_screen_command("选2").kind, "choice")
        self.assertEqual(parse_screen_command("选2").choice_idx, 2)

        # Deterministic multi-step fast path (zero VLM needed!)
        seq = parse_screen_command("点击阿梓喵，然后向下滚动")
        self.assertEqual(seq.kind, "sequence")
        self.assertEqual([(s.kind, s.target or s.direction) for s in seq.steps], [("click", "阿梓喵"), ("scroll", "down")])

        # Cross-app switch + find_text + switch + literal type
        cross = parse_screen_command("切到记事本，找到预算，然后切到 ChatGPT，输入：预算已确认")
        self.assertEqual(cross.kind, "sequence")
        self.assertEqual(
            [(s.kind, s.target or s.text) for s in cross.steps],
            [("switch_window", "记事本"), ("find_text", "预算"), ("switch_window", "ChatGPT"), ("type", "预算已确认")],
        )

        # Chat relay on current window & named app relay
        relay = parse_screen_command("让他帮我上传一下github。")
        self.assertEqual(relay.kind, "draft_message")
        self.assertIn("GitHub", relay.text)
        self.assertIn("确认", relay.text)

        named_relay = parse_screen_command("让 ChatGPT 帮我上传一下github")
        self.assertEqual(named_relay.kind, "sequence")
        self.assertEqual(named_relay.steps[0].kind, "switch_window")
        self.assertEqual(named_relay.steps[0].target.lower(), "chatgpt")
        self.assertEqual(named_relay.steps[1].kind, "draft_message")

        # Open-ended / visual spatial targets still route to bounded VLM agent
        self.assertEqual(parse_screen_command("点开左上角图标").kind, "agent")
        self.assertEqual(parse_screen_command("帮我把界面里异常的红色提示关掉并检查状态").kind, "agent")

    def test_screen_diff_and_sensitive_guard(self):
        f0 = _make_frame()
        f1 = _make_frame()
        f2 = _make_frame(mark=(60, 180, 140, 230))
        self.assertFalse(compute_screen_diff(f0.image, f1.image, focus_xy=(92, 204)).responded)
        self.assertTrue(compute_screen_diff(f0.image, f2.image, focus_xy=(92, 204)).responded)
        # Changes OUTSIDE scope_rect must NOT produce false verification!
        f_outside = _make_frame(mark=(600, 450, 780, 580))
        scoped = compute_screen_diff(f0.image, f_outside.image, focus_xy=(92, 204), scope_rect=(50, 150, 300, 300))
        self.assertTrue(scoped.scoped)
        self.assertFalse(scoped.responded)
        # Subtle 10x10 counter-digit update on noise-free isolated PrintWindow is detected; static frame stays False
        f_digit = _make_frame(mark=(400, 30, 412, 46))
        d_iso_ok = compute_screen_diff(f0.image, f_digit.image, focus_xy=(92, 204), window_isolated=True)
        d_iso_static = compute_screen_diff(f0.image, f1.image, focus_xy=(92, 204), window_isolated=True)
        self.assertTrue(d_iso_ok.responded)
        self.assertGreaterEqual(d_iso_ok.changed_pixels, 100)
        self.assertFalse(d_iso_static.responded)
        self.assertEqual(d_iso_static.changed_pixels, 0)
        self.assertTrue(is_sensitive_action("click", "发送"))
        self.assertTrue(is_sensitive_action("hotkey", "alt+f4"))
        self.assertFalse(is_sensitive_action("click", "阿梓喵"))


class ScreenAgentExecutionTests(unittest.TestCase):
    def _make_agent(self, *, frames, ocr_lines, vlm_replies=None, idle=True, confirm=None, executor=None, uia=None, windows=None):
        idx = [0]
        def _cap():
            f = frames[min(idx[0], len(frames) - 1)]
            idx[0] += 1
            return f
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "lines": ocr_lines}
        model = Mock()
        if vlm_replies is not None:
            model.ask.side_effect = vlm_replies
        executor = executor if executor is not None else Mock()
        points, boxes, captions = [], [], []
        agent = ScreenAgent(
            grounder=grounder,
            model=model,
            executor=executor,
            uia=uia,
            capture_fn=_cap,
            window_capture_fn=None,
            window_enumerator=(lambda: list(windows)) if windows is not None else None,
            on_point=lambda *a, **kw: points.append(a),
            on_boxes=lambda hits, num: boxes.append((hits, num)),
            on_caption=lambda msg, st: captions.append((msg, st)),
            confirm_fn=confirm,
            is_user_idle=lambda: idle,
            post_click_wait_s=0.01,
            pre_click_wait_s=0.0,
        )
        return agent, executor, model, points, boxes, captions

    def test_locate_never_clicks_and_disabled_control_blocks_click(self):
        line = [{"words": [{"text": "阿梓喵", "x": 62, "y": 194, "w": 60, "h": 20}]}]
        agent, executor, _, points, _, _ = self._make_agent(frames=[_make_frame()], ocr_lines=line)
        out_loc = agent.run_command(ScreenCommand("locate", target="阿梓喵"), threading.Event(), allow_control=True)
        self.assertEqual(out_loc.status, "located")
        executor.click.assert_not_called()
        self.assertTrue(points)

        out_blk = agent.run_command(ScreenCommand("click", target="阿梓喵"), threading.Event(), allow_control=False)
        self.assertEqual(out_blk.status, "blocked")
        executor.click.assert_not_called()

    def test_click_verifies_real_diff_and_reports_unverified_when_static(self):
        line = [{"words": [{"text": "阿梓喵", "x": 62, "y": 194, "w": 60, "h": 20}]}]
        agent_ok, exec_ok, *_ = self._make_agent(
            frames=[_make_frame(), _make_frame(mark=(60, 180, 260, 380))],
            ocr_lines=line,
        )
        res_ok = agent_ok.run_command(ScreenCommand("click", target="阿梓喵"), threading.Event(), allow_control=True)
        self.assertEqual(res_ok.status, "clicked")
        self.assertTrue(res_ok.verified)
        self.assertFalse(res_ok.system_mouse_injected)
        exec_ok.click.assert_called_once_with(92, 204, button="left", clicks=1)

        agent_same, exec_same, *_ = self._make_agent(
            frames=[_make_frame(), _make_frame(), _make_frame()],
            ocr_lines=line,
        )
        res_same = agent_same.run_command(ScreenCommand("click", target="阿梓喵"), threading.Event(), allow_control=True)
        self.assertEqual(res_same.status, "unverified")
        self.assertFalse(res_same.verified)
        exec_same.click.assert_called_once()

    def test_ambiguity_parallel_user_mouse_and_cancel(self):
        dup = [
            {"words": [{"text": "打开", "x": 10, "y": 10, "w": 40, "h": 20}]},
            {"words": [{"text": "打开", "x": 200, "y": 300, "w": 40, "h": 20}]},
        ]
        agent, executor, _, _, boxes, _ = self._make_agent(frames=[_make_frame()], ocr_lines=dup)
        res = agent.run_command(ScreenCommand("click", target="打开"), threading.Event(), allow_control=True)
        self.assertEqual(res.status, "ambiguous")
        self.assertTrue(boxes[-1][1])
        executor.click.assert_not_called()

        # Parallel physical mouse movement (is_user_idle=False) MUST NOT block independent click!
        single = [{"words": [{"text": "打开", "x": 10, "y": 10, "w": 40, "h": 20}]}]
        agent_par, exec_par, *_ = self._make_agent(
            frames=[_make_frame(), _make_frame(mark=(5, 5, 80, 60))],
            ocr_lines=single,
            idle=False,
        )
        res_par = agent_par.run_command(ScreenCommand("click", target="打开"), threading.Event(), allow_control=True)
        self.assertEqual(res_par.status, "clicked")
        exec_par.click.assert_called_once()

        # Cancelled token ALWAYS blocks immediately with zero clicks
        tok = threading.Event()
        tok.set()
        exec_par.click.reset_mock()
        with self.assertRaises(Cancelled):
            agent_par.run_command(ScreenCommand("click", target="打开"), tok, allow_control=True)
        exec_par.click.assert_not_called()

    def test_vlm_multi_step_loop_completes_cleanly_with_fast_budget(self):
        replies = [
            {"op": "click", "x": 100, "y": 200, "text": "图标", "dir": ""},
            {"op": "done", "x": 0, "y": 0, "text": "已打开", "dir": ""},
        ]
        frames = [
            _make_frame(),
            _make_frame(mark=(60, 100, 200, 200)),
            _make_frame(mark=(60, 100, 200, 200)),
        ]
        agent, executor, model, *_ = self._make_agent(frames=frames, ocr_lines=[], vlm_replies=replies)
        out = agent.run_command(ScreenCommand("agent", target="点开左上角图标"), threading.Event(), allow_control=True)
        self.assertEqual(out.status, "done")
        self.assertEqual(model.ask.call_count, 2)
        # Verify fast VLM call uses think=False and bounded max_tokens/timeout
        first_kw = model.ask.call_args_list[0].kwargs
        self.assertFalse(first_kw.get("think", True))
        self.assertLessEqual(first_kw.get("max_tokens", 999), 200)
        self.assertLessEqual(first_kw.get("timeout_s", 999), 18.0)
        executor.click.assert_called_once()

    def test_vlm_loop_stops_on_repeat_unverified_duplicate_type_cycle_and_timeout(self):
        # 1. Repeat click on unchanged / unverified target stops cleanly
        replies_rep = [
            {"op": "click", "x": 200, "y": 200, "text": "A", "dir": ""},
            {"op": "click", "x": 202, "y": 199, "text": "A", "dir": ""},
            {"op": "click", "x": 201, "y": 200, "text": "A", "dir": ""},
        ]
        agent, executor, _, *_ = self._make_agent(frames=[_make_frame()], ocr_lines=[], vlm_replies=replies_rep)
        out = agent.run_command(ScreenCommand("agent", target="点按钮"), threading.Event(), allow_control=True)
        self.assertEqual(out.status, "stopped_loop")
        self.assertIn(out.termination_reason, ("repeat_unverified", "same_frame_repeat"))
        self.assertEqual(executor.click.call_count, 1)

        # 2. Consecutive unverified clicks on different spots stop at streak=2
        replies_noop = [
            {"op": "click", "x": 100, "y": 100, "text": "A", "dir": ""},
            {"op": "click", "x": 500, "y": 500, "text": "B", "dir": ""},
            {"op": "click", "x": 700, "y": 500, "text": "C", "dir": ""},
        ]
        agent2, exec2, _, *_ = self._make_agent(frames=[_make_frame()], ocr_lines=[], vlm_replies=replies_noop)
        out2 = agent2.run_command(ScreenCommand("agent", target="试试"), threading.Event(), allow_control=True)
        self.assertEqual(out2.status, "stopped_loop")
        self.assertEqual(out2.termination_reason, "no_effective_change")
        self.assertEqual(exec2.click.call_count, 2)

        # 3. Duplicate typing stops cleanly after first type
        replies_dup_type = [
            {"op": "type", "x": 0, "y": 0, "text": "hello", "dir": ""},
            {"op": "type", "x": 0, "y": 0, "text": "hello", "dir": ""},
        ]
        agent3, exec3, _, *_ = self._make_agent(frames=[_make_frame()], ocr_lines=[], vlm_replies=replies_dup_type)
        exec3.type_text.return_value = 5
        out3 = agent3.run_command(ScreenCommand("agent", target="输入hello"), threading.Event(), allow_control=True)
        self.assertEqual(out3.status, "stopped_loop")
        self.assertEqual(out3.termination_reason, "duplicate_type")
        self.assertEqual(exec3.type_text.call_count, 1)

        # 4. A -> B -> A -> B oscillation stops before executing 4th step
        frames_change = [
            _make_frame(mark=(10, 10, 60, 60)),
            _make_frame(mark=(100, 100, 160, 160)),
            _make_frame(mark=(200, 200, 260, 260)),
            _make_frame(mark=(300, 300, 360, 360)),
            _make_frame(mark=(400, 400, 460, 460)),
            _make_frame(mark=(500, 500, 560, 560)),
            _make_frame(mark=(600, 600, 660, 660)),
        ]
        replies_cycle = [
            {"op": "click", "x": 100, "y": 100, "text": "A", "dir": ""},
            {"op": "click", "x": 600, "y": 400, "text": "B", "dir": ""},
            {"op": "click", "x": 100, "y": 100, "text": "A", "dir": ""},
            {"op": "click", "x": 600, "y": 400, "text": "B", "dir": ""},
        ]
        agent4, exec4, _, *_ = self._make_agent(frames=frames_change, ocr_lines=[], vlm_replies=replies_cycle)
        out4 = agent4.run_command(ScreenCommand("agent", target="切来切去"), threading.Event(), allow_control=True)
        self.assertEqual(out4.status, "stopped_loop")
        self.assertEqual(out4.termination_reason, "action_cycle")
        self.assertEqual(exec4.click.call_count, 3)

        # 5. Model timeout terminates cleanly without executing actions
        agent5, exec5, _, *_ = self._make_agent(frames=[_make_frame()], ocr_lines=[], vlm_replies=[TimeoutError("slow")])
        out5 = agent5.run_command(ScreenCommand("agent", target="复杂目标"), threading.Event(), allow_control=True)
        self.assertEqual(out5.status, "timeout")
        self.assertEqual(out5.termination_reason, "model_timeout")
        exec5.click.assert_not_called()

    def test_delayed_vlm_return_after_cancel_executes_zero_actions(self):
        tok = threading.Event()
        def _slow_ask(*_a, **_kw):
            tok.set()  # Cancelled mid-inference (e.g. voice改口 / double-Esc / stop button)
            return {"op": "click", "x": 200, "y": 200, "text": "旧目标", "dir": ""}

        agent, executor, model, *_ = self._make_agent(frames=[_make_frame()], ocr_lines=[])
        model.ask.side_effect = _slow_ask
        with self.assertRaises(Cancelled):
            agent.run_command(ScreenCommand("agent", target="旧任务"), tok, allow_control=True)
        executor.click.assert_not_called()

    def test_local_model_image_budget_is_not_capped_at_72(self):
        m = LocalModel()
        captured = {}
        with patch.object(m, "start"), patch("live_pilot.assistant_local.ModelSocket"), patch("http.client.HTTPConnection") as conn_cls:
            conn = conn_cls.return_value
            conn.request.side_effect = lambda _meth, _path, body, _hdr: captured.setdefault("payload", json.loads(body))
            conn.getresponse.return_value = [json.dumps({"message": {"content": '{"op":"done","x":0,"y":0,"text":"ok","dir":""}'}, "done": True})]
            res = m.ask("sys", "user", {"type": "object"}, threading.Event(), image=b"fakejpg")
            self.assertEqual(res["op"], "done")
            self.assertGreaterEqual(captured["payload"]["options"]["num_predict"], 256)

    def test_light_thinking_omits_empty_prefill_and_allows_thinking_budget(self):
        m = LocalModel()
        captured = {}
        with patch.object(m, "start"), patch("live_pilot.assistant_local.ModelSocket"), patch("http.client.HTTPConnection") as conn_cls:
            conn = conn_cls.return_value
            conn.request.side_effect = lambda _meth, _path, body, _hdr: captured.setdefault("payload", json.loads(body))
            conn.getresponse.return_value = [
                json.dumps({"message": {"thinking": "想一下位置"}}),
                json.dumps({"message": {"content": '{"op":"done","x":0,"y":0,"text":"ok","dir":""}'}, "done": True}),
            ]
            res = m.ask(
                "sys", "user", {"type": "object"}, threading.Event(),
                image=b"fakejpg", think="low", max_tokens=768, timeout_s=45.0, thinking_budget=1600,
            )
            self.assertEqual(res["op"], "done")
            self.assertEqual(captured["payload"]["think"], "low")
            self.assertEqual(captured["payload"]["options"]["num_predict"], 768)
            self.assertTrue(all(msg["role"] != "assistant" for msg in captured["payload"]["messages"]))


class ScreenExecutorIndependentAndCrossAppTests(unittest.TestCase):
    def test_executor_rejects_bad_pid_position_change_occlusion_and_partial_freezes(self):
        gate = Gate()
        direct = Mock()
        snap = _make_snapshot(hwnd=500, pid=999, rect=(100, 100, 700, 500))
        ex = ScreenExecutor(gate=gate, direct_driver=direct)

        # 1. PID changed -> rejected, zero post
        with patch.object(ex, "verify_target_snapshot", return_value=(False, "not_sent:pid_changed")):
            r = ex.click(200, 200, target_snapshot=snap, token=gate.change())
            self.assertFalse(r.ok)
            self.assertEqual(r.reason, "not_sent:pid_changed")
            self.assertFalse(r.system_mouse_injected)
            direct.post_click_sequence.assert_not_called()

        # 2. Position changed -> rejected, zero post
        with patch.object(ex, "verify_target_snapshot", return_value=(False, "not_sent:position_changed")):
            r2 = ex.click(200, 200, target_snapshot=snap, token=gate.change())
            self.assertFalse(r2.ok)
            self.assertEqual(r2.reason, "not_sent:position_changed")
            direct.post_click_sequence.assert_not_called()

        # 3. Single / double / right click & wheel route via DirectWindowMessageDriver
        resolved = ResolvedChildTarget(True, 500, 501, 999, "Button", (100, 100), (200, 200), "")
        direct.resolve_child_target.return_value = resolved
        direct.post_click_sequence.return_value = DeliveryReceipt(
            "post_message", True, True, False, False, 500, 501, "Button", (100, 100), 0, "posted_unverified:post_message",
        )
        direct.post_wheel.return_value = DeliveryReceipt(
            "post_message", True, True, False, False, 500, 501, "Edit", (100, 100), 0, "posted_unverified:post_message",
        )
        with patch.object(ex, "verify_target_snapshot", return_value=(True, "")):
            r_dbl = ex.click(200, 200, button="left", clicks=2, target_snapshot=snap, token=gate.change())
            self.assertTrue(r_dbl.ok)
            self.assertEqual(r_dbl.delivery, "post_message")
            self.assertFalse(r_dbl.system_mouse_injected)
            self.assertEqual(direct.post_click_sequence.call_args.kwargs["clicks"], 2)

            r_right = ex.click(200, 200, button="right", clicks=1, target_snapshot=snap, token=gate.change())
            self.assertTrue(r_right.ok)
            self.assertEqual(direct.post_click_sequence.call_args.kwargs["button"], "right")

            r_whl = ex.scroll(200, 200, direction="down", notches=4, target_snapshot=snap, token=gate.change())
            self.assertTrue(r_whl.ok)
            self.assertEqual(direct.post_wheel.call_args.args[1], -480)

        # 4. Partial right-click freezes gate & releases held button with zero retry
        direct.post_click_sequence.return_value = DeliveryReceipt(
            "post_message", False, True, True, False, 500, 501, "Button", (100, 100), 5, "partial_post_message:wm_rbuttonup",
        )
        with patch.object(ex, "verify_target_snapshot", return_value=(True, "")):
            r_part = ex.click(200, 200, button="right", clicks=1, target_snapshot=snap, token=gate.change())
            self.assertFalse(r_part.ok)
            self.assertTrue(r_part.partial)
            self.assertTrue(gate.frozen)
            direct.release_held_mouse.assert_called_once_with(501, (100, 100), button="right")

    def test_keyboard_strict_foreground_and_independent_auth_and_no_background_send(self):
        gate = Gate()
        tracker = PointerStateTracker()
        mon = PhysicalInputMonitor(pointer_tracker=tracker, idle_threshold_ms=600.0, install_hooks=False)
        mon.start()
        fake_drv = Mock()
        fake_drv.send_inputs.side_effect = lambda evs: (len(evs), len(evs))
        fake_drv.is_window.return_value = True
        fake_drv.is_window_visible.return_value = True
        fake_drv.is_iconic.return_value = False
        fake_drv.get_window_pid.return_value = 999
        fake_drv.get_foreground_hwnd.return_value = 500
        fake_drv.get_window_focus_hwnd.return_value = 501
        sub = UnifiedInputSubmitter(gate=gate, input_monitor=mon, pointer_tracker=tracker, driver=fake_drv)
        snap = _make_snapshot(hwnd=500, pid=999)
        ex = ScreenExecutor(gate=gate, submitter=sub, uia=None)
        try:
            # Background window -> refused, zero SendInput!
            with patch.object(ex, "_verify_foreground_keyboard_target", return_value=(False, "not_sent:background_keyboard_forbidden")):
                res_bg = ex.type_text("hello", target_snapshot=snap, token=gate.change(), authorize_keyboard=lambda *_: True)
                self.assertFalse(res_bg.ok)
                self.assertEqual(res_bg.reason, "not_sent:background_keyboard_forbidden")
                self.assertEqual(fake_drv.send_inputs.call_count, 0)

            # Foreground but keyboard authorization denied -> refused, zero SendInput!
            with patch.object(ex, "_verify_foreground_keyboard_target", return_value=(True, "")):
                res_deny = ex.hotkey("ctrl+f", target_snapshot=snap, token=gate.change(), authorize_keyboard=lambda *_: False)
                self.assertFalse(res_deny.ok)
                self.assertEqual(res_deny.reason, "not_sent:keyboard_unauthorized")
                self.assertEqual(fake_drv.send_inputs.call_count, 0)

                # Foreground + explicit keyboard authorization -> succeeds via UnifiedInputSubmitter keyboard-only driver
                res_ok = ex.hotkey("ctrl+f", target_snapshot=snap, token=gate.change(), authorize_keyboard=lambda *_: True)
                self.assertTrue(res_ok.ok)
                self.assertEqual(res_ok.delivery, "keyboard_sendinput")
                self.assertGreater(fake_drv.send_inputs.call_count, 0)
        finally:
            mon.stop()

    def test_cross_app_sequence_and_chat_relay_work_from_screen_agent(self):
        notepad = WindowInfo(301, 77, "预算.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        chatgpt = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        uia = Mock()
        uia.find_text.return_value = {"ok": True, "bbox_screen": [120, 140, 320, 170], "snippet": "预算已确认"}
        uia.inspect_window.return_value = {
            "ok": True, "has_value_pattern": True, "input_candidates_count": 1,
            "unique_writable_input_name": "消息输入框", "unique_writable_input_empty": True,
        }
        uia.set_value.return_value = {"ok": True, "verified": True, "element_name": "消息输入框"}

        gate = Gate()
        ex = ScreenExecutor(gate=gate, uia=uia)
        confirm_prompts = []
        agent = ScreenAgent(
            grounder=Mock(ocr=Mock()),
            model=Mock(side_effect=AssertionError("VLM must not run for deterministic cross-app/relay")),
            executor=ex,
            uia=uia,
            gate=gate,
            capture_fn=lambda: _make_frame(),
            window_capture_fn=None,
            window_enumerator=lambda: [notepad, chatgpt],
            confirm_fn=lambda _tok, desc: (confirm_prompts.append(desc), True)[1],
            post_click_wait_s=0.01,
            pre_click_wait_s=0.0,
        )

        # 1. Cross-app single sentence: switch Notepad -> find_text -> switch ChatGPT -> safe UIA fill (0 SendInput!)
        cmd = parse_screen_command("切到记事本，找到预算，然后切到 ChatGPT，输入：预算已确认")
        out = agent.run_command(cmd, gate.change(), allow_control=True)
        self.assertEqual(out.status, "typed")
        self.assertEqual(out.delivery, "uia_set_value")
        self.assertEqual(out.target_hwnd, 200)
        uia.find_text.assert_called_once()
        uia.set_value.assert_called_once()
        self.assertEqual(uia.set_value.call_args.args[2], "预算已确认")

        # 2. Named chat relay: "让 ChatGPT 帮我上传一下github" -> safe draft filled unsent
        uia.set_value.reset_mock()
        cmd_relay = parse_screen_command("让 ChatGPT 帮我上传一下github")
        out_relay = agent.run_command(cmd_relay, gate.change(), allow_control=True)
        self.assertEqual(out_relay.status, "draft_filled")
        self.assertIn("GitHub", out_relay.draft_text)
        self.assertIn("不会自动发送", confirm_prompts[-1])

        # 3. Chat relay when input box is non-empty -> retained honestly, ZERO set_value, ZERO SendInput!
        uia.set_value.reset_mock()
        uia.inspect_window.return_value = {
            "ok": True, "has_value_pattern": True, "input_candidates_count": 1,
            "unique_writable_input_name": "消息输入框", "unique_writable_input_empty": False,
        }
        out_ret = agent.run_command(parse_screen_command("让他帮我上传一下github"), gate.change(), allow_control=True)
        self.assertEqual(out_ret.status, "draft_retained")
        uia.set_value.assert_not_called()

        # 4. Duplicate windows -> ambiguous with preserved remaining_steps!
        np2 = WindowInfo(302, 78, "周报.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        agent.window_enumerator = lambda: [notepad, np2, chatgpt]
        out_amb = agent.run_command(parse_screen_command("切到记事本，找到预算"), gate.change(), allow_control=True)
        self.assertEqual(out_amb.status, "ambiguous")
        self.assertEqual(len(out_amb.window_choices), 2)
        self.assertEqual(len(out_amb.remaining_steps), 1)
        self.assertEqual(out_amb.remaining_steps[0].kind, "find_text")


class SkydiveOverlayAppLifecycleTests(unittest.TestCase):
    def test_overlay_parallel_mouse_does_not_freeze_and_stale_ui_events_dropped_on_cancel(self):
        import tkinter as tk
        from live_pilot.skydive_overlay_app import SkydiveOverlayApp

        root = tk.Tk()
        root.withdraw()
        try:
            app = SkydiveOverlayApp(
                root,
                warmup=False,
                install_hooks=False,
                start_esc_listener=False,
                model=Mock(),
                grounder=Mock(ocr=Mock()),
                uia=Mock(),
            )
            try:
                # 1. Physical mouse activity callback does NOT freeze or cancel gate!
                tok = app.gate.change()
                app._active_token = tok
                app._set_working(True, "thinking")
                app._on_user_activity("move")
                self.assertFalse(app.gate.frozen)
                self.assertFalse(tok.is_set())
                self.assertTrue(app.working)

                # 2. Stale UI events from cancelled old token are discarded without overwriting newer task
                new_tok = app.gate.change()
                app._active_token = new_tok
                app._set_working(True, "thinking")
                app.ui_q.put(("caption", tok, ("旧任务延迟回复", "failed")))
                app.ui_q.put(("done", tok, None))
                app._ui_tick()
                self.assertTrue(app.working)  # Must still be working for new_tok!

                # 3. Double-Esc immediately freezes gate and cancels active token
                app.listener.record_escape_press(1000.0)
                self.assertFalse(app.gate.frozen)
                app.listener.record_escape_press(1120.0)
                self.assertTrue(app.gate.frozen)
                self.assertTrue(new_tok.is_set())

                # 4. Resume clears frozen state
                app.resume()
                self.assertFalse(app.gate.frozen)
            finally:
                app.shutdown()
        except tk.TclError:
            pass


if __name__ == "__main__":
    unittest.main()
