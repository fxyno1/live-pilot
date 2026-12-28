"""Comprehensive regression & integration tests for Live Pilot v0.6.6 (P0-A through P1-E)."""
from __future__ import annotations

import json
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from live_pilot.agent_brain import AgentBrain, AgentTurnTrace, prune_history_images
from live_pilot.app_index import AppIndex
from live_pilot.desktop_state import CachedFrameRecord, DesktopStateTracker, _image_to_grid_gray
from live_pilot.independent_input import DeliveryReceipt, ResolvedChildTarget
from live_pilot.loop_guard import (
    RepeatPolicy,
    VisualLoopGuard,
    has_explicit_repeat_intent,
    parse_repeat_policy,
)
from live_pilot.screen_agent import ScreenFrame
from live_pilot.skydive_overlay_app import SkydiveOverlayApp
from live_pilot.tool_registry import ToolResult, ToolSpec, build_default_tool_registry
from live_pilot.visual_mouse import IndependentVisualMouseDriver, _resolve_target_root_at
from live_pilot.visual_targets import encode_jpeg_resized


def _mk_frame(rgb, size=(1280, 720)):
    im = Image.new("RGB", size, rgb)
    return ScreenFrame(image=im, jpeg_bytes=encode_jpeg_resized(im, max_edge=640, quality=70))


def _mk_rec(fid, rgb, hwnd=100, pid=200, title="Browser", size=(320, 200)):
    im = Image.new("RGB", size, rgb)
    return CachedFrameRecord(
        frame_id=fid,
        state_revision=fid,
        captured_monotonic_ms=float(fid),
        fg_hwnd=hwnd,
        fg_pid=pid,
        focus_hwnd=hwnd,
        fg_title=title,
        width=size[0],
        height=size[1],
        grid_gray=_image_to_grid_gray(im),
    )


class TestP0ARepeatPolicy(unittest.TestCase):
    def test_parse_repeat_policy_negation_correction_cn_numerals_and_scope(self):
        cases = [
            ("连续放大6次", "exact", 6, "zoom_in", False, True),
            ("点击6次", "exact", 6, "click", False, True),
            ("放大六次", "exact", 6, "zoom_in", False, True),
            ("连点8次", "exact", 8, "click", False, True),
            ("按3次", "exact", 3, "key", False, True),
            ("缩小十二次", "exact", 12, "zoom_out", False, True),
            ("不要连点", "forbid", 1, "click", False, False),
            ("不要点", "forbid", 0, "click", True, False),
            ("点三次，不对，改成一次", "exact", 1, "click", False, False),
            ("放大五次，算了不要连点", "forbid", 1, "click", False, False),
            ("帮我反复切换几次", "fuzzy", None, "switch", False, True),
            ("查看下一页", "unspecified", None, "page", False, False),
            ("不对啊，底图和他的标识不一样，他这个图上是金沙天街吧？", "unspecified", None, "any", False, False),
        ]
        for text, exp_mode, exp_cnt, exp_scope, exp_forbid_click, exp_legacy in cases:
            pol = parse_repeat_policy(text)
            self.assertEqual(pol.mode, exp_mode, text)
            self.assertEqual(pol.count, exp_cnt, text)
            self.assertEqual(pol.action_scope, exp_scope, text)
            self.assertEqual(pol.forbid_click, exp_forbid_click, text)
            self.assertEqual(has_explicit_repeat_intent(text), exp_legacy, text)

        qa_pol = parse_repeat_policy("不对啊，底图和他的标识不一样，他这个图上是金沙天街吧？")
        self.assertTrue(qa_pol.is_visual_qa)

    def test_forbid_click_zero_dispatch_and_correction_exact_one(self):
        # "不要点" -> ZERO dispatches
        g_no = VisualLoopGuard(utterance="不要点，帮我看看就行")
        s0, _ = g_no.register_observation(_mk_rec(1, (200, 200, 200)))
        d = g_no.check_before_action(s0, "click_at", {"x": 500, "y": 500})
        self.assertEqual(d.decision, "stop")
        self.assertEqual(d.reason, "forbidden_by_user_intent")

        # "不要连点" -> allows 1, intercepts 2nd
        g_nr = VisualLoopGuard(utterance="点一下，不要连点")
        s0, _ = g_nr.register_observation(_mk_rec(1, (20, 20, 20)))
        d1 = g_nr.check_before_action(s0, "click_at", {"x": 500, "y": 500})
        self.assertEqual(d1.decision, "allow")
        s1, _ = g_nr.register_observation(_mk_rec(2, (80, 80, 80)))
        g_nr.record_outcome(step=1, from_state_id=s0, action_key=d1.action_key, target_key=d1.target_key, desc=d1.desc, to_state_id=s1, outcome="confirmed_effect", had_visual_change=True)
        d2 = g_nr.check_before_action(s1, "click_at", {"x": 502, "y": 499})
        self.assertEqual(d2.decision, "intercept")

        # "点三次，不对，改成一次" -> allows 1, stops 2nd
        g_fix = VisualLoopGuard(utterance="点三次，不对，改成一次")
        s0, _ = g_fix.register_observation(_mk_rec(1, (20, 20, 20)))
        d1 = g_fix.check_before_action(s0, "click_at", {"x": 300, "y": 300})
        self.assertEqual(d1.decision, "allow")
        s1, _ = g_fix.register_observation(_mk_rec(2, (90, 90, 90)))
        g_fix.record_outcome(step=1, from_state_id=s0, action_key=d1.action_key, target_key=d1.target_key, desc=d1.desc, to_state_id=s1, outcome="confirmed_effect", had_visual_change=True, exact_scope_matched=d1.exact_scope_matched)
        d2 = g_fix.check_before_action(s1, "click_at", {"x": 300, "y": 300})
        self.assertEqual(d2.decision, "stop")
        self.assertEqual(d2.reason, "exact_count_reached")

    def test_exact_count_scope_binding_blocks_opposite_direction_and_submit_and_7th_click(self):
        # "放大六次" does NOT authorize zooming out or repeated submit, and caps zoom-in at exactly 6
        g = VisualLoopGuard(utterance="放大六次")
        g.register_observation(_mk_rec(1, (10, 10, 10)))
        # Opposite direction ("缩小 -") rejected immediately!
        d_wrong = g.check_before_action(g.current_state_id, "click_at", {"x": 900, "y": 750, "label": "缩小 -"})
        self.assertEqual(d_wrong.decision, "intercept")
        self.assertEqual(d_wrong.cycle_kind, "direction_mismatch_zoom_out")

        # Exact 6 clicks on "+" allowed, 7th stopped
        for k in range(1, 7):
            cur = g.current_state_id
            dk = g.check_before_action(cur, "click_at", {"x": 900, "y": 700, "label": "放大 +"})
            self.assertEqual(dk.decision, "allow", f"click {k}")
            nxt, _ = g.register_observation(_mk_rec(k + 1, (k * 35, k * 35, k * 35)))
            g.record_outcome(
                step=k, from_state_id=cur, action_key=dk.action_key, target_key=dk.target_key,
                desc=dk.desc, to_state_id=nxt, outcome="confirmed_effect", had_visual_change=True,
                exact_scope_matched=dk.exact_scope_matched,
            )
        d7 = g.check_before_action(g.current_state_id, "click_at", {"x": 900, "y": 700, "label": "放大 +"})
        self.assertEqual(d7.decision, "stop")
        self.assertEqual(d7.reason, "exact_count_reached")

        # Outcome unknown (e.g. send/delete/pay) NEVER gets repeat allowance
        g_unk = VisualLoopGuard(utterance="连续点击6次")
        s0, _ = g_unk.register_observation(_mk_rec(1, (10, 10, 10)))
        du1 = g_unk.check_before_action(s0, "click_at", {"x": 400, "y": 400, "label": "确认支付"})
        self.assertEqual(du1.decision, "allow")
        g_unk.record_outcome(step=1, from_state_id=s0, action_key=du1.action_key, target_key=du1.target_key, desc=du1.desc, to_state_id=s0, outcome="outcome_unknown", had_visual_change=False)
        du2 = g_unk.check_before_action(s0, "click_at", {"x": 400, "y": 400, "label": "确认支付"})
        self.assertEqual(du2.decision, "stop")
        self.assertEqual(du2.reason, "outcome_unknown_no_retry")


class TestP0BStreakAndBatchIntegration(unittest.TestCase):
    def test_budget_survives_drift_tool_swap_ref_coord_swap_readonly_and_batch_calls(self):
        # Mixing click_at, click, double_click, ±15px drift, and read-only calls must NOT reset budget!
        g = VisualLoopGuard(utterance="查看地图详情")
        g.register_observation(_mk_rec(1, (10, 10, 10)))
        calls = [
            ("click_at", {"x": 800, "y": 600}),
            ("click", {"x": 812, "y": 592}),
            ("double_click", {"x": 790, "y": 608}),
            ("click_at", {"x": 805, "y": 603}),
        ]
        for idx, (tname, targs) in enumerate(calls, 1):
            cur = g.current_state_id
            d = g.check_before_action(cur, tname, targs)
            self.assertEqual(d.decision, "allow")
            if idx >= 3:
                self.assertIn("核对", d.advisory)
            # Interleave read-only observe_screen (must not reset streak)
            self.assertEqual(g.check_before_action(cur, "observe_screen", {}).decision, "allow")
            nxt, _ = g.register_observation(_mk_rec(idx + 1, (idx * 50, idx * 40, idx * 30)))
            g.record_outcome(step=idx, from_state_id=cur, action_key=d.action_key, target_key=d.target_key, desc=d.desc, to_state_id=nxt, outcome="dispatched", had_visual_change=True)
        # 5th attempt on same region MUST be intercepted even though screen changed every time!
        d5 = g.check_before_action(g.current_state_id, "click_at", {"x": 808, "y": 598})
        self.assertEqual(d5.decision, "intercept")
        self.assertEqual(d5.reason, "repeated_action_streak")
        # Intercepted action is NOT recorded; stubborn 6th attempt without pivot stops cleanly!
        d6 = g.check_before_action(g.current_state_id, "click_at", {"x": 808, "y": 598})
        self.assertEqual(d6.decision, "stop")
        self.assertEqual(d6.reason, "repeated_action_streak")

        # Same-batch 5 clicks checked one-by-one via mark_dispatched!
        gb = VisualLoopGuard(utterance="操作按钮")
        s0, _ = gb.register_observation(_mk_rec(1, (10, 10, 10)))
        batch_decisions = []
        for k in range(5):
            db = gb.check_before_action(s0, "click_at", {"x": 300 + k, "y": 300})
            batch_decisions.append(db.decision)
            if db.decision == "allow":
                gb.mark_dispatched(action_key=db.action_key, target_key=db.target_key, desc=db.desc)
        self.assertEqual(batch_decisions, ["allow", "allow", "allow", "allow", "intercept"])

        # Explicit single click ("点一下按钮") caps at exactly 1 in-batch!
        gb1 = VisualLoopGuard(utterance="点一下按钮")
        s0_1, _ = gb1.register_observation(_mk_rec(1, (10, 10, 10)))
        b1 = []
        for k in range(3):
            d1b = gb1.check_before_action(s0_1, "click_at", {"x": 300, "y": 300})
            b1.append(d1b.decision)
            if d1b.decision == "allow":
                gb1.mark_dispatched(action_key=d1b.action_key, target_key=d1b.target_key, desc=d1b.desc, exact_scope_matched=d1b.exact_scope_matched)
        self.assertEqual(b1, ["allow", "stop", "stop"])

        # Alternating target_ref (resolved to desktop xy) & raw desktop xy shares one cluster budget
        from live_pilot.visual_targets import resolve_click
        rec_ref = _mk_rec(1, (10, 10, 10), size=(1280, 720))
        rec_ref.ocr_elements = [{"text": "下一页", "xy": [1100, 680], "bbox": [1080, 665, 1120, 695]}]
        g_ref = VisualLoopGuard(utterance="查看下一页")
        g_ref.register_observation(rec_ref)
        for k in range(1, 5):
            raw_arg = {"target_ref": "1.1"} if k % 2 == 1 else {"x": 1105, "y": 682, "space": "desktop"}
            resolved = resolve_click(rec_ref, raw_arg)
            cur = g_ref.current_state_id
            dr = g_ref.check_before_action(cur, "click_at", resolved)
            self.assertEqual(dr.decision, "allow")
            nxt, _ = g_ref.register_observation(_mk_rec(k + 1, (k * 40, k * 40, k * 40)))
            g_ref.record_outcome(step=k, from_state_id=cur, action_key=dr.action_key, target_key=dr.target_key, desc=dr.desc, to_state_id=nxt, outcome="confirmed_effect", had_visual_change=True)
        dr5 = g_ref.check_before_action(g_ref.current_state_id, "click_at", resolve_click(rec_ref, {"target_ref": "1.1"}))
        self.assertEqual(dr5.decision, "intercept")

        # Normal explicit multi-page pagination ("连续翻5页"): allows 5, blocks 6th
        g_pg = VisualLoopGuard(utterance="连续翻5页")
        g_pg.register_observation(_mk_rec(1, (10, 10, 10)))
        for k in range(1, 6):
            cur = g_pg.current_state_id
            dp = g_pg.check_before_action(cur, "click_at", {"x": 1100, "y": 680, "label": "下一页"})
            self.assertEqual(dp.decision, "allow")
            nxt, _ = g_pg.register_observation(_mk_rec(k + 1, (k * 35, 60, 90)))
            g_pg.record_outcome(step=k, from_state_id=cur, action_key=dp.action_key, target_key=dp.target_key, desc=dp.desc, to_state_id=nxt, outcome="confirmed_effect", had_visual_change=True, exact_scope_matched=dp.exact_scope_matched)
        dp6 = g_pg.check_before_action(g_pg.current_state_id, "click_at", {"x": 1100, "y": 680, "label": "下一页"})
        self.assertEqual(dp6.decision, "stop")
        self.assertEqual(dp6.reason, "exact_count_reached")

    def test_end_to_end_visual_qa_stops_runaway_zoom_and_allows_pivot_or_answer(self):
        # Primary acceptance scenario: user asks a visual Q&A question; mis-clicking zoom-out
        # gets intercepted after 2 clicks (NOT 17!), and model answers directly.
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
        frames = iter([_mk_frame((i * 35 % 250, i * 50 % 250, 120)) for i in range(1, 12)])
        last_f = [_mk_frame((35, 50, 120))]

        def _cap():
            try:
                last_f[0] = next(frames)
            except StopIteration:
                pass
            return last_f[0]

        steps = iter([
            ([{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 1200, "y": 680, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
            ([{"id": "c2", "function": {"name": "click_at", "arguments": {"x": 1200, "y": 680, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
            # 3rd click on visual Q&A -> intercepted BEFORE dispatch!
            ([{"id": "c3", "function": {"name": "click_at", "arguments": {"x": 1200, "y": 680, "space": "desktop"}}}], "", {"wall_ms": 1.0}),
            # Model sees loop_prevented and answers directly based on visible evidence
            ([{"id": "r1", "function": {"name": "reply_user", "arguments": {"message": "当前画面可见地标文字与底图建筑位置存在偏移，可能是底图坐标偏移所致；如需精确核对具体商场名称请告知。", "outcome": "completed"}}}], "", {"wall_ms": 1.0}),
        ])
        llm = Mock(model="deepseek-flash", supports_vision=True)
        llm.chat_with_tools.side_effect = lambda *a, **kw: next(steps)
        brain = AgentBrain(
            registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker,
            capture_fn=_cap, auto_observe_after_action=True, attach_initial_frame=True, enable_inline_wait=False,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Maps"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Maps"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr = brain.run_turn("底图和标识不一致，这里是某个商场吗？", threading.Event())

        self.assertEqual(tr.status, "completed")
        self.assertEqual(vm.click_at.call_count, 2)  # 3rd click intercepted before dispatch!
        self.assertEqual(tr.steps[2]["status"], "loop_prevented")


class TestP0CBacktrackAndPruning(unittest.TestCase):
    def test_backtrack_abcba_intercepts_undo_while_preserving_normal_return_and_readonly(self):
        g = VisualLoopGuard(utterance="查看一下详情")
        # 1. Normal single-step return: List(S0) -> Detail(S1) -> Back to List(S0) -> Click other item(S2): MUST ALLOW!
        s0, _ = g.register_observation(_mk_rec(1, (20, 20, 20)))
        d1 = g.check_before_action(s0, "click_at", {"x": 200, "y": 200})
        self.assertEqual(d1.decision, "allow")
        s1, _ = g.register_observation(_mk_rec(2, (200, 200, 200)))
        g.record_outcome(step=1, from_state_id=s0, action_key=d1.action_key, target_key=d1.target_key, desc=d1.desc, to_state_id=s1, outcome="confirmed_effect", had_visual_change=True)
        # Repeat registering identical frame_id must be idempotent
        s1_dup, rev_dup = g.register_observation(_mk_rec(2, (200, 200, 200)))
        self.assertEqual(s1_dup, s1)
        self.assertFalse(rev_dup)
        # Return to list
        d2 = g.check_before_action(s1, "click_at", {"x": 50, "y": 50, "label": "返回"})
        self.assertEqual(d2.decision, "allow")
        s0_back, rev_back = g.register_observation(_mk_rec(3, (20, 20, 20)))
        self.assertEqual(s0_back, s0)
        self.assertTrue(rev_back)
        g.record_outcome(step=2, from_state_id=s1, action_key=d2.action_key, target_key=d2.target_key, desc=d2.desc, to_state_id=s0_back, outcome="confirmed_effect", had_visual_change=True)
        # Click DIFFERENT item on list -> allowed!
        d3 = g.check_before_action(s0_back, "click_at", {"x": 200, "y": 400})
        self.assertEqual(d3.decision, "allow")

        # 2. Unintended 2-step backtrack oscillation: A(10) -> B(11) -> C(12) -> B(11) -> A(10) -> continuing oscillation!
        gb = VisualLoopGuard(utterance="查看校园位置")
        a, _ = gb.register_observation(_mk_rec(1, (10, 10, 10)))
        b, _ = gb.register_observation(_mk_rec(2, (120, 10, 10)))
        c, _ = gb.register_observation(_mk_rec(3, (240, 10, 10)))
        # Manually run transitions A -> B -> C -> B -> A
        gb2 = VisualLoopGuard(utterance="查看校园位置")
        st_a, _ = gb2.register_observation(_mk_rec(1, (10, 10, 10)))
        seq = [
            ((900, 700), (120, 10, 10)),   # A -> B (+)
            ((900, 700), (240, 10, 10)),   # B -> C (+)
            ((900, 760), (120, 10, 10)),   # C -> B (-)
            ((900, 760), (10, 10, 10)),    # B -> A (-)
        ]
        for idx, (xy, col) in enumerate(seq, 1):
            cur = gb2.current_state_id
            dec = gb2.check_before_action(cur, "click_at", {"x": xy[0], "y": xy[1]})
            self.assertEqual(dec.decision, "allow")
            nxt, _ = gb2.register_observation(_mk_rec(idx + 1, col))
            gb2.record_outcome(step=idx, from_state_id=cur, action_key=dec.action_key, target_key=dec.target_key, desc=dec.desc, to_state_id=nxt, outcome="confirmed_effect", had_visual_change=True)
        # Next attempt continuing "-" (or "+") MUST be intercepted by backtrack_abcba!
        d_bt = gb2.check_before_action(gb2.current_state_id, "click_at", {"x": 900, "y": 760})
        self.assertEqual(d_bt.decision, "intercept")
        self.assertEqual(d_bt.reason, "state_backtrack_oscillation")
        # Read-only observe / reply_user / genuinely new pivot region remain allowed!
        self.assertEqual(gb2.check_before_action(gb2.current_state_id, "observe_screen", {}).decision, "allow")
        self.assertEqual(gb2.check_before_action(gb2.current_state_id, "reply_user", {"message": "ok"}).decision, "allow")
        self.assertEqual(gb2.check_before_action(gb2.current_state_id, "click_at", {"x": 100, "y": 100}).decision, "allow")

    def test_prune_history_strips_stale_coords_preserves_tool_pairing_and_user_correction(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": "原始任务：检查画面"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,IMG0"}}]},
        ]
        # Append 4 old multi-tool/single-tool completed groups with repeated stale coord (2521, 1441)
        for i in range(1, 5):
            msgs.append({
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": f"tc_{i}a", "function": {"name": "click_at", "arguments": {"x": 2521, "y": 1441, "label": "旧按钮"}}},
                    {"id": f"tc_{i}b", "function": {"name": "observe_screen", "arguments": {"include_ocr": True}}},
                ],
            })
            msgs.append({"role": "tool", "tool_call_id": f"tc_{i}a", "content": json.dumps({"ok": True, "status": "posted_unverified", "xy": [2521, 1441]})})
            msgs.append({"role": "tool", "tool_call_id": f"tc_{i}b", "content": json.dumps({"ok": True, "status": "observed", "elements": [{"t": "foo", "xy": [2521, 1441]}]})})
            if i == 2:
                msgs.append({"role": "user", "content": "用户中途纠正：不要再点右下角"})
            msgs.append({"role": "user", "content": [{"type": "text", "text": f"画面 {i}"}, {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,IMG{i}"}}]})

        before_raw = json.dumps(msgs, ensure_ascii=False)
        pruned = prune_history_images(msgs, max_images=1)
        after_raw = json.dumps(pruned, ensure_ascii=False)

        # Old repeated coordinates dropped dramatically: 0 occurrences in all stale groups before recent window!
        self.assertGreater(before_raw.count("2521"), after_raw.count("2521"))
        stale_head_raw = json.dumps(pruned[:-8], ensure_ascii=False)
        self.assertEqual(stale_head_raw.count("2521"), 0)
        # Recent window retains latest valid evidence
        self.assertGreater(json.dumps(pruned[-8:], ensure_ascii=False).count("2521"), 0)
        # Original task and user correction preserved!
        self.assertIn("原始任务：检查画面", after_raw)
        self.assertIn("用户中途纠正：不要再点右下角", after_raw)
        # Intent ("旧按钮") preserved in stale group
        self.assertIn("旧按钮", after_raw)
        # Strict 1:1 tool_call <-> tool_call_id pairing intact across every assistant group!
        for idx, m in enumerate(pruned):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                expected_ids = [tc["id"] for tc in m["tool_calls"]]
                got_ids = []
                j = idx + 1
                while j < len(pruned) and pruned[j].get("role") == "tool":
                    got_ids.append(pruned[j]["tool_call_id"])
                    j += 1
                self.assertEqual(got_ids, expected_ids)


class TestP0DSelfWindowExclusionAndSafety(unittest.TestCase):
    def test_resolve_target_skips_pilot_self_only_and_cross_verifies_identity(self):
        PILOT_BAR = 2295552
        PILOT_OV = 2295553
        PILOT_PID = 32904
        CHROME = 2950876
        CHROME_PID = 9001
        POPUP = 7777777
        POPUP_PID = 8888

        # 1. Pilot bar occludes unique expected Chrome target -> skips Pilot bar, hits Chrome!
        root, pid, err = _resolve_target_root_at(
            833, 1441,
            exclude_hwnds=(PILOT_BAR, PILOT_OV),
            self_pid=PILOT_PID,
            expected_hwnd=CHROME,
            expected_pid=CHROME_PID,
            top_hit_fn=lambda x, y: (PILOT_BAR, PILOT_PID),
            below_windows_fn=lambda x, y, h: [(PILOT_OV, PILOT_PID), (CHROME, CHROME_PID)],
        )
        self.assertEqual((root, pid, err), (CHROME, CHROME_PID, ""))

        # 2. Third-party popup sits between Pilot bar and Chrome -> NEVER skip popup!
        root2, pid2, err2 = _resolve_target_root_at(
            833, 1441,
            exclude_hwnds=(PILOT_BAR,),
            self_pid=PILOT_PID,
            expected_hwnd=CHROME,
            expected_pid=CHROME_PID,
            top_hit_fn=lambda x, y: (PILOT_BAR, PILOT_PID),
            below_windows_fn=lambda x, y, h: [(POPUP, POPUP_PID), (CHROME, CHROME_PID)],
        )
        self.assertEqual(err2, "occluded_by_other_window")

        # 3. Third-party popup on top (no Pilot bar) -> blocked!
        _, _, err3 = _resolve_target_root_at(
            833, 1441,
            exclude_hwnds=(PILOT_BAR,),
            self_pid=PILOT_PID,
            expected_hwnd=CHROME,
            expected_pid=CHROME_PID,
            top_hit_fn=lambda x, y: (POPUP, POPUP_PID),
        )
        self.assertEqual(err3, "occluded_by_other_window")

        # 4. Target vanished underneath Pilot bar -> self_occluded_no_target!
        _, _, err4 = _resolve_target_root_at(
            833, 1441,
            exclude_hwnds=(PILOT_BAR,),
            self_pid=PILOT_PID,
            expected_hwnd=CHROME,
            expected_pid=CHROME_PID,
            top_hit_fn=lambda x, y: (PILOT_BAR, PILOT_PID),
            below_windows_fn=lambda x, y, h: [],
        )
        self.assertEqual(err4, "self_occluded_no_target")

        # 5. Same HWND reused by a DIFFERENT PID -> target_pid_mismatch!
        _, _, err5 = _resolve_target_root_at(
            833, 1441,
            exclude_hwnds=(PILOT_BAR,),
            self_pid=PILOT_PID,
            expected_hwnd=CHROME,
            expected_pid=CHROME_PID,
            top_hit_fn=lambda x, y: (CHROME, 99999),
        )
        self.assertEqual(err5, "target_pid_mismatch")

    def test_independent_driver_zero_messages_to_wrong_or_self_window_and_drag_release(self):
        PILOT_BAR = 2295552
        PILOT_PID = 32904
        CHROME = 2950876
        CHROME_PID = 9001
        POPUP = 7777777
        POPUP_PID = 8888

        direct = Mock()
        resolved_chrome = ResolvedChildTarget(True, CHROME, CHROME, CHROME_PID, "Chrome_WidgetWin_1", (833, 1441), (833, 1441), "")
        direct.resolve_child_target.return_value = resolved_chrome
        direct.post_click_sequence.return_value = DeliveryReceipt("post_message", True, True, False, False, CHROME, CHROME, "Chrome_WidgetWin_1", (833, 1441))
        direct.post_wheel.return_value = DeliveryReceipt("post_message", True, True, False, False, CHROME, CHROME, "Chrome_WidgetWin_1", (833, 1441))
        direct.release_held_mouse.return_value = True

        # A: Pilot bar occludes Chrome -> delivers to Chrome, ZERO messages to Pilot bar!
        drv = IndependentVisualMouseDriver(
            direct_driver=direct,
            get_exclude_hwnds=lambda: [PILOT_BAR],
            get_expected_target=lambda: (CHROME, CHROME_PID),
            below_windows_fn=lambda x, y, h: [(CHROME, CHROME_PID)],
            exclude_self_pid=False,
        )
        with patch("live_pilot.visual_mouse._target_root_at", return_value=(PILOT_BAR, PILOT_PID)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False):
            res = drv.click_at(833, 1441, token=threading.Event())
        self.assertTrue(res.ok)
        self.assertEqual(res.target_hwnd, CHROME)
        direct.post_click_sequence.assert_called_once()
        self.assertEqual(direct.resolve_child_target.call_args[0][0], CHROME)

        # B: Third-party popup occludes Chrome -> ZERO post_click_sequence / post_wheel calls!
        direct.reset_mock()
        drv_occ = IndependentVisualMouseDriver(
            direct_driver=direct,
            get_exclude_hwnds=lambda: [PILOT_BAR],
            get_expected_target=lambda: (CHROME, CHROME_PID),
            below_windows_fn=lambda x, y, h: [(POPUP, POPUP_PID), (CHROME, CHROME_PID)],
            exclude_self_pid=False,
        )
        with patch("live_pilot.visual_mouse._target_root_at", return_value=(PILOT_BAR, PILOT_PID)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False):
            r_click = drv_occ.click_at(833, 1441, token=threading.Event())
            r_wheel = drv_occ.scroll_at(833, 1441, token=threading.Event())
        self.assertFalse(r_click.ok)
        self.assertEqual(r_click.status, "occluded_by_other_window")
        self.assertFalse(r_wheel.ok)
        direct.post_click_sequence.assert_not_called()
        direct.post_wheel.assert_not_called()

        # C: Target vanishes -> triggers on_self_occlusion dodge callback & ZERO messages
        dodged = []
        drv_vanish = IndependentVisualMouseDriver(
            direct_driver=direct,
            get_exclude_hwnds=lambda: [PILOT_BAR],
            get_expected_target=lambda: (CHROME, CHROME_PID),
            below_windows_fn=lambda x, y, h: [],
            on_self_occlusion=dodged.append,
            exclude_self_pid=False,
        )
        with patch("live_pilot.visual_mouse._target_root_at", return_value=(PILOT_BAR, PILOT_PID)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False):
            r_van = drv_vanish.click_at(833, 1441, token=threading.Event())
        self.assertFalse(r_van.ok)
        self.assertEqual(r_van.status, "self_occluded_no_target")
        self.assertEqual(dodged, [(833, 1441)])
        direct.post_click_sequence.assert_not_called()

        # D: Target changes MID-ANIMATION -> guard blocks before posting!
        direct.reset_mock()
        direct.resolve_child_target.return_value = resolved_chrome
        hit_seq = iter([(PILOT_BAR, PILOT_PID), (POPUP, POPUP_PID)])
        drv_mid = IndependentVisualMouseDriver(
            direct_driver=direct,
            get_exclude_hwnds=lambda: [PILOT_BAR],
            get_expected_target=lambda: (CHROME, CHROME_PID),
            below_windows_fn=lambda x, y, h: [(CHROME, CHROME_PID)],
            exclude_self_pid=False,
        )
        with patch("live_pilot.visual_mouse._target_root_at", side_effect=lambda x, y: next(hit_seq, (POPUP, POPUP_PID))), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False):
            r_mid = drv_mid.click_at(833, 1441, token=threading.Event())
        self.assertFalse(r_mid.ok)
        self.assertEqual(r_mid.status, "occluded_by_other_window")
        direct.post_click_sequence.assert_not_called()

        # E: Drag aborted mid-flight because target occluded -> MUST call release_held_mouse!
        direct.reset_mock()
        direct.resolve_child_target.return_value = resolved_chrome
        direct.release_held_mouse.return_value = True
        drag_hits = iter([
            (CHROME, CHROME_PID),  # initial
            (CHROME, CHROME_PID),  # guard
            (CHROME, CHROME_PID),  # end check
            (POPUP, POPUP_PID),    # mid-drag step 1 occluded!
        ])
        drv_drag = IndependentVisualMouseDriver(
            direct_driver=direct,
            get_exclude_hwnds=lambda: [PILOT_BAR],
            get_expected_target=lambda: (CHROME, CHROME_PID),
            exclude_self_pid=False,
        )
        with patch("live_pilot.visual_mouse._target_root_at", side_effect=lambda x, y: next(drag_hits, (POPUP, POPUP_PID))), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False), \
             patch("live_pilot.independent_input._post_message", return_value=(True, 0)), \
             patch("live_pilot.independent_input._screen_to_client", return_value=(850, 1441)):
            r_drag = drv_drag.drag(833, 1441, 900, 1441, token=threading.Event(), steps=4)
        self.assertFalse(r_drag.ok)
        self.assertTrue(r_drag.partial)
        direct.release_held_mouse.assert_called_once()

        # F: SkydiveOverlayApp._get_self_hwnds collects bar, overlay, AA sprite, annotations & popups
        app = object.__new__(SkydiveOverlayApp)
        app.bar_hwnd = 101
        app.overlay_hwnd = 102
        app._aa_cursor_win = Mock(hwnd=103)
        app._annotations = [{"aa_stroke_win": Mock(hwnd=104), "aa_label_win": Mock(hwnd=105)}]
        app._popup_hwnds = {106}
        self.assertEqual(set(app._get_self_hwnds()), {101, 102, 103, 104, 105, 106})

    def test_password_field_and_keyboard_focus_drift_zero_input_zero_enter(self):
        from live_pilot.assistant_local import Gate
        from live_pilot.input_monitor import PhysicalInputMonitor, PointerStateTracker
        from live_pilot.screen_agent import WindowTargetSnapshot
        from live_pilot.task_controller import UnifiedInputSubmitter

        gate = Gate()
        pt = PointerStateTracker()
        mon = PhysicalInputMonitor(pointer_tracker=pt, install_hooks=False)
        sub = UnifiedInputSubmitter(gate=gate, input_monitor=mon, pointer_tracker=pt)
        token = threading.Event()
        sent_events = []

        # 1. Keyboard focus drifted to WRONG window -> ZERO text chunks and ZERO Enter key sent!
        with patch.object(sub, "_submit_atomic", side_effect=lambda **kw: (sent_events.append(kw), (True, ""))[1]):
            ok_txt, sent_n, reason_txt = sub.submit_text_chunked(
                token=token,
                target_hwnd=2950876,
                target_pid=9001,
                text="hello world",
                recipient_check_fn=lambda: (False, "foreground_drifted_to_wrong_window"),
            )
        self.assertFalse(ok_txt)
        self.assertEqual(sent_n, 0)
        self.assertIn("foreground_drifted", reason_txt)
        self.assertEqual(sent_events, [])

        # 2. Password field blocked in tool_registry type_and_enter -> ZERO submit_text_chunked / submit_key calls!
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        snap = WindowTargetSnapshot(
            hwnd=2950876,
            pid=9001,
            title="Login",
            cls="Chrome_WidgetWin_1",
            exe_name="chrome.exe",
            app_category="browser",
            display_app_name="Chrome",
            client_rect_screen=(0, 0, 1280, 720),
            window_rect=(0, 0, 1280, 720),
            dpi=96,
            focus_hwnd=2950876,
        )
        sa = Mock()
        sa.active_target = None
        sa.authorize_keyboard_fn.return_value = True
        sa._current_target_snapshot.return_value = snap
        sa.executor = Mock()
        sa.executor.submitter = Mock()
        uia = Mock()
        uia.focused_element_info.return_value = {
            "ok": True,
            "identity": "pw-1",
            "runtime_id": "pw-1",
            "control_type": "ControlType.Edit",
            "is_password": True,
            "editable": True,
            "has_value_pattern": True,
            "pid": 9001,
            "hwnd": 2950876,
        }
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=sa, uia=uia, grounder=Mock(),
            recent_actions_getter=lambda: [], visual_mouse=Mock(independent=True),
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 2950876, "fg_pid": 9001, "focus_hwnd": 2950876}):
            r_pw_te = reg.execute("type_and_enter", {"text": "secret123", "submit": True}, token)
            r_pw_tt = reg.execute("type_text", {"text": "secret123"}, token)
        self.assertFalse(r_pw_te.ok)
        self.assertIn(r_pw_te.status, ("password_blocked", "recipient_unverifiable"))
        self.assertFalse(r_pw_tt.ok)
        self.assertEqual(r_pw_tt.status, "password_blocked")
        sa.executor.submitter.submit_text_chunked.assert_not_called()
        sa.executor.submitter.submit_key.assert_not_called()
        sa.executor.submitter.submit_hotkey.assert_not_called()


class TestP1ECompletionVerificationTimeline(unittest.TestCase):
    def _make_brain(self, *, capture_fn=None):
        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        brain = AgentBrain(
            registry=Mock(ocr_grounder=None),
            app_index=Mock(),
            llm_client=Mock(),
            state_tracker=tracker,
            capture_fn=capture_fn,
        )
        return brain, tracker

    def _build_1bb532079a_trace(self):
        tr = AgentTurnTrace(utterance="切换卫星图", model="deepseek-flash")
        tr.steps = [
            # Step 1: hit Pilot self bar -> global_diff=0.0, false major_change from hwnd -> Live Pilot
            {
                "step": 1, "tool": "click_at", "args": {"x": 833, "y": 1441, "label": "图层缩略图"},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": True, "global_diff": 0.0, "max_tile_diff": 0.0, "changed_tiles": 0,
                "post_fg_title": "Live Pilot", "non_self_context_changed": False,
            },
            # Step 2: wait_for_change timed out / settled_unchanged
            {
                "step": 2, "tool": "wait_for_change", "args": {"timeout_ms": 2000},
                "ok": True, "status": "settled_unchanged", "verified": False,
            },
            # Step 3: hit Pilot self bar again -> global_diff=0.0
            {
                "step": 3, "tool": "click_at", "args": {"x": 833, "y": 1441, "label": "图层缩略图"},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": False, "global_diff": 0.0, "max_tile_diff": 0.0, "changed_tiles": 0,
            },
            # Step 4: retry SAME target hits Chrome -> huge pixel diff 0.599
            {
                "step": 4, "tool": "click_at", "args": {"x": 833, "y": 1441, "label": "图层缩略图"},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": True, "global_diff": 0.59913, "max_tile_diff": 1.0, "changed_tiles": 30,
                "post_fg_title": "重庆师范大学 - Google 地图 - Google Chrome", "non_self_context_changed": True,
            },
        ]
        return tr

    def test_opposite_assertions_unsettled_raw_log_vs_settled_recheck(self):
        # Assertion A (raw log without settled frame): MUST NOT force pass!
        brain_raw, tracker_raw = self._make_brain(capture_fn=None)
        tracker_raw._last_observed = _mk_rec(10, (40, 90, 40), hwnd=2950876, title="重庆师范大学 - Google 地图 - Google Chrome")
        tr_raw = self._build_1bb532079a_trace()
        ver_raw = brain_raw._evaluate_completion_claim(
            tr_raw, "已切换到卫星图", requires_reobserve_after_abort=False, last_frame_stable=False,
        )
        self.assertFalse(ver_raw["verified_success"])
        self.assertEqual(ver_raw["uncertain_reasons"], ["frame_not_settled"])

        # Assertion B (bounded local settle recheck captures 2 stable non-loading frames):
        # Earlier blank clicks + old wait timeout no longer veto the verified settled result!
        sat_frame = _mk_frame((35, 95, 45))
        cap_seq = iter([sat_frame, sat_frame, sat_frame])
        brain_ok, tracker_ok = self._make_brain(capture_fn=lambda: next(cap_seq, sat_frame))
        tracker_ok._last_observed = _mk_rec(10, (35, 95, 45), hwnd=2950876, title="重庆师范大学 - Google 地图 - Google Chrome", size=(1280, 720))
        tr_ok = self._build_1bb532079a_trace()
        with patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 2950876, "fg_pid": 9001, "focus_hwnd": 2950876}), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="重庆师范大学 - Google 地图 - Google Chrome"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            ver_ok = brain_ok._evaluate_completion_claim(
                tr_ok, "已切换到卫星图", requires_reobserve_after_abort=False,
                last_frame_stable=False, allow_settle_recheck=True,
            )
        self.assertTrue(ver_ok["verified_success"], ver_ok)
        self.assertTrue(ver_ok["recheck_performed"])

        # Consistency between direct_reply and reply_user on the same trace
        tr_ru = self._build_1bb532079a_trace()
        tr_ru.steps.append({"step": 5, "tool": "reply_user", "args": {"message": "已切换到卫星图", "outcome": "completed"}, "ok": True, "status": "replied", "verified": True})
        ver_ru = brain_raw._evaluate_completion_claim(
            tr_ru, "已切换到卫星图", requires_reobserve_after_abort=False, last_frame_stable=False,
        )
        self.assertEqual(ver_ru["uncertain_reasons"], ver_raw["uncertain_reasons"])

    def test_negative_cases_cannot_fake_completion(self):
        brain, tracker = self._make_brain(capture_fn=None)
        tracker._last_observed = _mk_rec(10, (40, 90, 40), hwnd=2950876, title="Maps")

        # 1. All blank clicks (including Step 1 self-window hwnd change with global_diff=0) -> rejected!
        tr_blank = AgentTurnTrace(utterance="切换卫星图", model="mock")
        tr_blank.steps = [
            {
                "step": 1, "tool": "click_at", "args": {"x": 833, "y": 1441},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": True, "global_diff": 0.0, "changed_tiles": 0, "post_fg_title": "Live Pilot",
            },
            {
                "step": 2, "tool": "click_at", "args": {"x": 833, "y": 1441},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": False, "global_diff": 0.0, "changed_tiles": 0,
            },
        ]
        v_blank = brain._evaluate_completion_claim(tr_blank, "已切换到卫星图", requires_reobserve_after_abort=False, last_frame_stable=True)
        self.assertFalse(v_blank["verified_success"])
        self.assertIn("posted_without_visible_change", v_blank["uncertain_reasons"])

        # 2. Unrelated click at a distant location or unrelated key press MUST NOT cancel earlier blank click!
        tr_unrel = AgentTurnTrace(utterance="切换卫星图", model="mock")
        tr_unrel.steps = [
            {
                "step": 1, "tool": "click_at", "args": {"x": 833, "y": 1441, "label": "图层"},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": False, "global_diff": 0.0, "changed_tiles": 0,
            },
            {
                "step": 2, "tool": "click_at", "args": {"x": 100, "y": 100, "label": "广告"},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": True, "global_diff": 0.25, "changed_tiles": 10,
            },
            {
                "step": 3, "tool": "press_key", "args": {"key": "esc"},
                "ok": True, "status": "pressed", "verified": True,
            },
        ]
        v_unrel = brain._evaluate_completion_claim(tr_unrel, "已切换到卫星图", requires_reobserve_after_abort=False, last_frame_stable=True)
        self.assertFalse(v_unrel["verified_success"])
        self.assertIn("posted_without_visible_change", v_unrel["uncertain_reasons"])

        # 3. Latest action STILL followed by wait_for_change(settled_unchanged) -> MUST keep last_wait_timed_out_no_change!
        tr_wait = AgentTurnTrace(utterance="切换卫星图", model="mock")
        tr_wait.steps = [
            {
                "step": 1, "tool": "click_at", "args": {"x": 833, "y": 1441},
                "ok": True, "status": "posted_unverified", "verified": False,
                "visual_change": True, "global_diff": 0.2, "changed_tiles": 10,
            },
            {
                "step": 2, "tool": "wait_for_change", "args": {"timeout_ms": 2000},
                "ok": True, "status": "settled_unchanged", "verified": False,
            },
        ]
        v_wait = brain._evaluate_completion_claim(tr_wait, "已切换到卫星图", requires_reobserve_after_abort=False, last_frame_stable=True)
        self.assertFalse(v_wait["verified_success"])
        self.assertIn("last_wait_timed_out_no_change", v_wait["uncertain_reasons"])

        # 4. Bounded settle recheck fails when screen keeps changing -> preserves frame_not_settled!
        moving = iter([_mk_frame(((i * 45) % 250, (i * 45) % 250, (i * 45) % 250)) for i in range(1, 12)])
        brain_mov, tracker_mov = self._make_brain(capture_fn=lambda: next(moving))
        tracker_mov._last_observed = _mk_rec(10, (10, 50, 50), hwnd=2950876, title="Maps", size=(1280, 720))
        v_mov = brain_mov._evaluate_completion_claim(
            self._build_1bb532079a_trace(), "已切换到卫星图",
            requires_reobserve_after_abort=False, last_frame_stable=False, allow_settle_recheck=True,
        )
        self.assertFalse(v_mov["verified_success"])
        self.assertIn("frame_not_settled", v_mov["uncertain_reasons"])


class TestV066CrossWindowAndHeadlessKeyClosure(unittest.TestCase):
    def _make_cached_tracker(self, hwnds):
        from types import SimpleNamespace
        s = DesktopStateTracker()
        self.addCleanup(s.close)
        for h in hwnds:
            s.observe_and_cache(
                SimpleNamespace(width=320, height=240, image=Image.new("RGB", (320, 240), "white" if h == 101 else "blue")),
                fg_hwnd=h, focus_hwnd=h, fg_title=str(h), include_ocr=False,
                ocr_fn=Mock(), extract_fn=Mock(), prepare_vlm_jpeg=False, fg_pid=h,
            )
        return s

    def test_cross_window_four_counterexamples_both_reply_paths_zero_false_positive(self):
        # Formalizes all 4 Codex cross.py cases across BOTH direct_reply and reply_user!
        tracker = self._make_cached_tracker([101, 202, 202])
        brain = AgentBrain(registry=Mock(), app_index=Mock(), llm_client=Mock(), state_tracker=tracker)
        step_a = dict(step=1, tool="click_at", target_hwnd=101, args=dict(x=200, y=150, label="卫星图"), ok=True, status="posted_unverified", verified=False)
        for x in (220, 20):
            for verified_flag in (False, True):
                step_c = dict(
                    step=2, tool="click_at", target_hwnd=202,
                    args=dict(x=x, y=150, label="关闭菜单"),
                    ok=True, status="ok" if verified_flag else "posted_unverified",
                    verified=verified_flag, visual_change=True, global_diff=0.6, max_tile_diff=1.0, changed_tiles=30,
                )
                self.assertFalse(brain._same_target_retry(step_a, step_c), f"x={x}, verified={verified_flag}")
                # Entry 1: direct_reply
                tr_direct = AgentTurnTrace(utterance="切换卫星图", model="offline", steps=[step_a, step_c])
                r_direct = brain._evaluate_completion_claim(tr_direct, "已切换到卫星图。", requires_reobserve_after_abort=False, last_frame_stable=True)
                self.assertEqual(r_direct["last_valid_frame_id"], 3)
                self.assertFalse(r_direct["verified_success"], f"direct x={x} v={verified_flag}")
                self.assertEqual(r_direct["uncertain_reasons"], ["posted_without_visible_change"])
                # Entry 2: reply_user
                tr_ru = AgentTurnTrace(
                    utterance="切换卫星图", model="offline",
                    steps=[step_a, step_c, {"step": 3, "tool": "reply_user", "args": {"message": "已切换到卫星图。", "outcome": "completed"}, "ok": True, "status": "replied", "verified": True}],
                )
                r_ru = brain._evaluate_completion_claim(tr_ru, "已切换到卫星图。", requires_reobserve_after_abort=False, last_frame_stable=True)
                self.assertFalse(r_ru["verified_success"], f"reply_user x={x} v={verified_flag}")
                self.assertEqual(r_ru["uncertain_reasons"], ["posted_without_visible_change"])

    def test_same_window_opposite_buttons_unrelated_wait_same_target_retry_and_legit_cross_doc(self):
        # 1. Same window, adjacent opposite buttons (+ vs - only 30px apart) -> MUST NOT merge or confirm!
        t1 = self._make_cached_tracker([101, 101])
        b1 = AgentBrain(registry=Mock(), app_index=Mock(), llm_client=Mock(), state_tracker=t1)
        s_plus = dict(step=1, tool="click_at", target_hwnd=101, target_pid=101, args=dict(x=2521, y=1388, label="放大 +"), ok=True, status="posted_unverified", verified=False)
        s_minus = dict(step=2, tool="click_at", target_hwnd=101, target_pid=101, args=dict(x=2521, y=1418, label="缩小 -"), ok=True, status="ok", verified=True, visual_change=True, global_diff=0.35, changed_tiles=18)
        self.assertFalse(b1._same_target_retry(s_plus, s_minus))
        tr_opp = AgentTurnTrace(utterance="放大地图", model="offline", steps=[s_plus, s_minus])
        r_opp = b1._evaluate_completion_claim(tr_opp, "已放大地图。", requires_reobserve_after_abort=False, last_frame_stable=True)
        self.assertFalse(r_opp["verified_success"])
        self.assertIn("posted_without_visible_change", r_opp["uncertain_reasons"])

        # 2. Unrelated wait_for_change on ANOTHER window (202 != 101) -> MUST NOT clear pending step on 101!
        t2 = self._make_cached_tracker([101, 202])
        b2 = AgentBrain(registry=Mock(), app_index=Mock(), llm_client=Mock(), state_tracker=t2)
        s_wait_other = dict(step=2, tool="wait_for_change", target_hwnd=202, fg_hwnd=202, ok=True, status="changed", verified=True)
        tr_uw = AgentTurnTrace(utterance="切换卫星图", model="offline", steps=[
            dict(step=1, tool="click_at", target_hwnd=101, args=dict(x=200, y=150, label="卫星图"), ok=True, status="posted_unverified", verified=False),
            s_wait_other,
        ])
        r_uw = b2._evaluate_completion_claim(tr_uw, "已切换到卫星图。", requires_reobserve_after_abort=False, last_frame_stable=True)
        self.assertFalse(r_uw["verified_success"])
        self.assertIn("posted_without_visible_change", r_uw["uncertain_reasons"])

        # 3. Positive case A: Same window + same target retry succeeds with direct visual change -> PASSES!
        t3 = self._make_cached_tracker([101, 101])
        b3 = AgentBrain(registry=Mock(), app_index=Mock(), llm_client=Mock(), state_tracker=t3)
        s_try1 = dict(step=1, tool="click_at", target_hwnd=101, target_pid=101, args=dict(x=200, y=150, label="卫星图"), ok=True, status="posted_unverified", verified=False, visual_change=False, global_diff=0.0, changed_tiles=0)
        s_try2 = dict(step=2, tool="click_at", target_hwnd=101, target_pid=101, args=dict(x=206, y=152, label="卫星图"), ok=True, status="posted_unverified", verified=False, visual_change=True, global_diff=0.55, max_tile_diff=1.0, changed_tiles=28)
        self.assertTrue(b3._same_target_retry(s_try1, s_try2))
        for steps_case in ([s_try1, s_try2], [s_try1, s_try2, {"step": 3, "tool": "reply_user", "args": {"message": "已切换到卫星图。", "outcome": "completed"}, "ok": True, "status": "replied", "verified": True}]):
            r_ok = b3._evaluate_completion_claim(AgentTurnTrace(utterance="切换卫星图", model="offline", steps=steps_case), "已切换到卫星图。", requires_reobserve_after_abort=False, last_frame_stable=True)
            self.assertTrue(r_ok["verified_success"], r_ok)

        # 4. Positive case B: Legitimate cross-window document open verified by new document window identity & visible OCR!
        t4 = DesktopStateTracker()
        self.addCleanup(t4.close)
        rec_doc = _mk_rec(2, (245, 245, 245), hwnd=303, pid=3030, title="项目计划.docx - Word")
        rec_doc.ocr_elements = [{"text": "2026 第一季度项目计划", "xy": [160, 80]}]
        t4._last_observed = rec_doc
        b4 = AgentBrain(registry=Mock(), app_index=Mock(), llm_client=Mock(), state_tracker=t4)
        s_open = dict(step=1, tool="click_at", target_hwnd=101, target_pid=1010, args=dict(x=180, y=220, label="项目计划.docx", double=True), ok=True, status="posted_unverified", verified=False, visual_change=False, global_diff=0.0, changed_tiles=0)
        for steps_doc in ([s_open], [s_open, {"step": 2, "tool": "reply_user", "args": {"message": "已打开项目计划.docx。", "outcome": "completed"}, "ok": True, "status": "replied", "verified": True}]):
            r_doc = b4._evaluate_completion_claim(AgentTurnTrace(utterance="打开 项目计划.docx", model="offline", steps=steps_doc), "已打开项目计划.docx。", requires_reobserve_after_abort=False, last_frame_stable=True)
            self.assertTrue(r_doc["verified_success"], r_doc)

    def test_run_turn_propagates_actual_delivery_target_identity_and_blocks_cross_window_false_done(self):
        # End-to-end run_turn with simulated backend PostMessageW executor:
        # Foreground window stays 999 throughout, while backend delivers Step 1 -> hwnd 101 (no change)
        # and Step 2 -> hwnd 202 (huge change). Verify actual delivery hwnd/pid/child_hwnd reach trace.steps
        # WITHOUT being overwritten by foreground 999, and BOTH reply paths block false completion!
        for use_reply_user in (False, True):
            tracker = DesktopStateTracker()
            self.addCleanup(tracker.close)
            idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
            sa = Mock()
            sa.active_target = None
            vm = Mock(independent=True)
            click_results = iter([
                Mock(ok=True, status="posted_unverified", xy=(200, 150), target_hwnd=101, target_pid=1010, yielded=False, partial=False, error="", extra={"child_hwnd": 1011, "child_class": "MapCanvas"}),
                Mock(ok=True, status="posted_unverified", xy=(220, 150), target_hwnd=202, target_pid=2020, yielded=False, partial=False, error="", extra={"child_hwnd": 2021, "child_class": "MenuPane"}),
            ])
            vm.click_at.side_effect = lambda *a, **kw: next(click_results)
            reg = build_default_tool_registry(
                app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(),
                recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker,
            )
            f0 = _mk_frame((240, 240, 240))
            f2 = _mk_frame((25, 35, 190))
            cap_seq = iter([f0, f0, f2, f2])
            last_cap = [f0]

            def _cap():
                try:
                    last_cap[0] = next(cap_seq)
                except StopIteration:
                    pass
                return last_cap[0]

            reply_step = (
                ([{"id": "r1", "function": {"name": "reply_user", "arguments": {"message": "已切换到卫星图。", "outcome": "completed"}}}], "", {"wall_ms": 1.0})
                if use_reply_user
                else ([], "已切换到卫星图。", {"wall_ms": 1.0})
            )
            llm_seq = iter([
                ([{"id": "c1", "function": {"name": "click_at", "arguments": {"x": 200, "y": 150, "space": "desktop", "label": "卫星图"}}}], "", {"wall_ms": 1.0}),
                ([{"id": "c2", "function": {"name": "click_at", "arguments": {"x": 220, "y": 150, "space": "desktop", "label": "关闭菜单"}}}], "", {"wall_ms": 1.0}),
                reply_step,
            ])
            llm = Mock(model="deepseek-flash", supports_vision=True)
            llm.chat_with_tools.side_effect = lambda *a, **kw: next(llm_seq)
            brain = AgentBrain(
                registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker,
                capture_fn=_cap, auto_observe_after_action=True, attach_initial_frame=True, enable_inline_wait=False,
            )
            with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 999, "fg_pid": 9990, "focus_hwnd": 999}), \
                 patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 999, "fg_pid": 9990, "focus_hwnd": 999}), \
                 patch("live_pilot.desktop_state.get_window_title_fast", return_value="Host999"), \
                 patch("live_pilot.agent_brain.get_window_title_fast", return_value="Host999"), \
                 patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
                tr = brain.run_turn("切换卫星图", threading.Event())

            # Actual delivery target identities MUST be preserved on trace.steps (NOT fg_hwnd 999!)
            self.assertEqual(tr.steps[0]["target_hwnd"], 101)
            self.assertEqual(tr.steps[0]["target_pid"], 1010)
            self.assertEqual(tr.steps[0]["target_child_hwnd"], 1011)
            self.assertEqual(tr.steps[1]["target_hwnd"], 202)
            self.assertEqual(tr.steps[1]["target_pid"], 2020)
            self.assertEqual(tr.steps[1]["target_child_hwnd"], 2021)
            # Cross-window unrelated visual change MUST NOT confirm earlier step on window 101!
            self.assertEqual(tr.status, "unverified", f"use_reply_user={use_reply_user}, tr={tr.verification}")
            self.assertIn("posted_without_visible_change", tr.verification["uncertain_reasons"])

    def test_headless_and_visual_fuzzy_key_bounded_exact_stop_forbid_zero_and_yield_no_continue(self):
        def _run_keys(utterance, *, with_frames: bool, max_steps: int = 12, yield_on_first: bool = False):
            tracker = DesktopStateTracker()
            self.addCleanup(tracker.close)
            idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
            sa = Mock()
            sa.active_target = None
            reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [], state_tracker=tracker)
            key_calls = [0]

            def _fake_key(_a, _t):
                key_calls[0] += 1
                if yield_on_first and key_calls[0] == 1:
                    return ToolResult(False, "yielded", verified=False, side_effect=True, error="用户接管")
                return ToolResult(True, "pressed", verified=True, side_effect=True)

            reg.register(ToolSpec("press_key", "mock key", {"type": "object", "properties": {"key": {"type": "string"}}}, _fake_key, side_effect=True))
            frames = iter([_mk_frame(((i * 35) % 250, (i * 55) % 250, 120)) for i in range(1, 25)])
            last_f = [_mk_frame((35, 55, 120))]

            def _cap():
                try:
                    last_f[0] = next(frames)
                except StopIteration:
                    pass
                return last_f[0]

            if yield_on_first:
                llm_calls = [
                    ([
                        {"id": "k1", "function": {"name": "press_key", "arguments": {"key": "enter"}}},
                        {"id": "k2", "function": {"name": "press_key", "arguments": {"key": "enter"}}},
                    ], "", {"wall_ms": 1.0}),
                    ([], "已停止。", {"wall_ms": 1.0}),
                ]
            else:
                llm_calls = [
                    ([{"id": f"k{i}", "function": {"name": "press_key", "arguments": {"key": "enter"}}}], "", {"wall_ms": 1.0})
                    for i in range(max_steps)
                ] + [([], "完成。", {"wall_ms": 1.0})]
            llm = Mock(model="mock", supports_vision=with_frames)
            llm.chat_with_tools.side_effect = llm_calls
            brain = AgentBrain(
                registry=reg, app_index=idx, llm_client=llm, state_tracker=tracker,
                capture_fn=_cap if with_frames else None,
                auto_observe_after_action=with_frames,
                attach_initial_frame=with_frames,
                enable_inline_wait=False,
            )
            with patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
                 patch("live_pilot.agent_brain.get_window_title_fast", return_value="App"), \
                 patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
                tr = brain.run_turn(utterance, threading.Event())
            return tr, key_calls[0]

        # 1. Headless fuzzy ("连续按回车"): bounded (5 dispatches -> intercept -> stop, NEVER 12 or 32!)
        tr_hf, n_hf = _run_keys("连续按回车", with_frames=False)
        self.assertEqual(tr_hf.status, "stopped")
        self.assertEqual(tr_hf.termination_reason, "repeated_action_streak")
        self.assertEqual(n_hf, 5)

        # 2. Visual fuzzy ("连续按回车"): identically bounded at 5 dispatches!
        tr_vf, n_vf = _run_keys("连续按回车", with_frames=True)
        self.assertEqual(tr_vf.status, "stopped")
        self.assertEqual(tr_vf.termination_reason, "repeated_action_streak")
        self.assertEqual(n_vf, 5)

        # 3. Exact count ("按3次回车"): stops accurately at 3 in both headless and visual modes!
        for wf in (False, True):
            tr_ex, n_ex = _run_keys("按3次回车", with_frames=wf)
            self.assertEqual(tr_ex.status, "stopped", f"with_frames={wf}")
            self.assertEqual(tr_ex.termination_reason, "exact_count_reached")
            self.assertEqual(n_ex, 3)

        # 4. Forbidden negation ("不要按回车"): ZERO dispatches in both headless and visual modes!
        for wf in (False, True):
            tr_no, n_no = _run_keys("不要按回车", with_frames=wf)
            self.assertEqual(tr_no.status, "stopped", f"with_frames={wf}")
            self.assertEqual(tr_no.termination_reason, "forbidden_by_user_intent")
            self.assertEqual(n_no, 0)

        # 5. User takeover (yielded): immediately aborts remaining batch, NEVER dispatches 2nd key!
        tr_y, n_y = _run_keys("连续按回车", with_frames=False, yield_on_first=True)
        self.assertEqual(n_y, 1)
        self.assertEqual(tr_y.termination_reason, "aborted_without_reverify")


if __name__ == "__main__":
    unittest.main()
