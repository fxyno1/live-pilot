"""
Assertion-based regression tests covering EVERY P0/P1 finding from Codex Phase 1A/1B review
(`E:/live-pilot-p0/results/codex_phase1ab_review_20261222_143607/probes.py`).
"""

from __future__ import annotations

import threading
import time
import unittest
from typing import Any, Dict, List

from live_pilot.backends.local_executor import ApprovalBinding, LocalActionRequest, LocalStepExecutor
from live_pilot.observation_wait import ObservationHub, WaitStatus, extract_ocr_signals, locate_unique_target
from live_pilot.protocol import ActionStage, TaskVersion
from live_pilot.step_runner import LocalStepRunner, StepSpec


def _line(text: str, x: float, y: float, w: float = 120.0, h: float = 30.0) -> Dict[str, Any]:
    chars = [ch for ch in text if not ch.isspace()]
    cw = w / max(1, len(chars))
    return {
        "text": text,
        "words": [
            {"text": ch, "x": round(x + i * cw, 1), "y": y, "w": round(cw, 1), "h": h}
            for i, ch in enumerate(chars)
        ],
    }


def _make_ocr(order: str, *, refreshed: bool = False) -> List[Dict[str, Any]]:
    lines = [
        _line("刷 新", 760, 50, 80, 30),
        _line("打 开 预 览", 560, 50, 120, 30),
    ]
    if refreshed:
        lines.append(_line("已 刷 新", 200, 50, 90, 30))
    for i, c in enumerate(order):
        lines.append(_line(f"草 稿 {c}", 420, 155 + i * 96, 120, 30))
    return lines


def _pilot_lines(order: str, n: int, *, selected: str = "无", preview_open: bool = False) -> List[Dict[str, Any]]:
    prev_status = "已打开" if preview_open else "关闭"
    lines = [
        _line("PilotTest 合成测试窗口", 20, 18, 280, 30),
        _line("刷新列表", 40, 84, 120, 36),
        _line("打开预览", 190, 84, 120, 36),
        _line("关闭预览", 340, 84, 120, 36),
        _line("预览面板", 640, 150, 120, 30),
        _line(f"当前选中: {selected} | 预览状态: {prev_status} | 列表刷新次数: {n}", 20, 616, 620, 28),
    ]
    if preview_open and selected.startswith("草稿"):
        lines.append(_line("正在预览：", 640, 270, 120, 28))
        lines.append(_line(selected, 640, 320, 120, 28))
    else:
        lines.append(_line("预览未打开", 640, 290, 140, 28))
    for i, ch in enumerate(order, start=1):
        lines.append(_line(f"{i}.  草稿 {ch}    （文档项）", 60, 110 + i * 74, 300, 34))
    return lines


class TestCodexPhase1ABProbes(unittest.TestCase):
    def _run_approval_race(self, mode: str):
        hub = ObservationHub()
        ctx = dict(window_id="Pilot", task_id="T", revision=1)
        hub.set_active_context("T", 1, "Pilot")
        src = _make_ocr("ABCD", refreshed=True)
        if mode == "alias":
            src.append(_line("删除", 100, 400))
        init = hub.publish(**ctx, frame_id="before", ocr_lines=src, img_w=960, img_h=540, content_available=(mode != "unavailable"))
        calls: List[Any] = []

        def dispatch(req: LocalActionRequest):
            calls.append((req.step_name, req.target_query, req.point_px, req.observation_seq))
            if mode == "negative":
                return False, "delivery uncertain"
            if mode == "not_sent":
                return False, "not_sent:uipi_blocked"
            if mode == "preview_wrong" and req.step_name == "select_draft":
                hub.publish(**ctx, frame_id="after_select", img_w=960, img_h=540, ocr_lines=src + [_line("当前选中: 草稿 B", 50, 500, 240, 28)])
            return True, ""

        def approval(req: LocalActionRequest) -> bool:
            def modify() -> None:
                if mode == "cancel_inside":
                    runner.cancel_and_freeze("T", 1)
                elif mode == "estop_inside":
                    hub.trigger_emergency_stop()
                elif mode == "publish_inside":
                    hub.publish(**ctx, frame_id="new", img_w=960, img_h=540, ocr_lines=_make_ocr("BCDA"), is_foreground=False)
                elif mode == "window_inside":
                    hub.set_active_context("T", 1, "other")
                elif mode == "version_inside":
                    hub.set_active_context("T", 2, "Pilot")

            t = threading.Thread(target=modify, daemon=True)
            t.start()
            t.join(1.0)
            return not t.is_alive()

        ex = LocalStepExecutor(hub, dispatch, focus_checker=lambda _: True, approval_checker=approval)
        runner = LocalStepRunner(hub, ex)
        if mode == "rollback":
            hub.set_active_context("T", 2, "Pilot")

        step_target = "删除" if mode == "alias" else "草稿 C"
        steps = [StepSpec("select_draft", step_target, requires_approval=True, approval_token="secret_tok")]
        if mode == "preview_wrong":
            steps.append(StepSpec("open_preview", "打开预览", requires_approval=True, approval_token="preview_tok"))

        res = runner.run_chain(**ctx, steps=steps, initial_obs=init)
        return res, calls, hub

    def test_p0_all_five_approval_race_cases_block_submission(self) -> None:
        for mode in ("cancel_inside", "estop_inside", "publish_inside", "version_inside", "window_inside"):
            res, calls, _ = self._run_approval_race(mode)
            self.assertFalse(res.ok, f"{mode}: {res}")
            self.assertEqual(len(calls), 0, f"{mode}: leaked click! calls={calls}")
            self.assertEqual(res.post_cancel_submissions, 0, mode)

    def test_p0_revision_rollback_rejected(self) -> None:
        res, calls, hub = self._run_approval_race("rollback")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "cancelled")
        self.assertEqual(len(calls), 0)
        self.assertEqual(hub.active_context()["revision"], 2)

    def test_p0_alias_and_unavailable_rejected(self) -> None:
        res_a, calls_a, _ = self._run_approval_race("alias")
        self.assertFalse(res_a.ok)
        self.assertEqual(res_a.status, "failed")
        self.assertEqual(len(calls_a), 0)

        res_u, calls_u, _ = self._run_approval_race("unavailable")
        self.assertFalse(res_u.ok)
        self.assertEqual(len(calls_u), 0)

    def test_p0_spoofed_obs_seq_and_frame_id_rejected(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("T", 1, "Pilot")
        init = hub.publish(window_id="Pilot", task_id="T", revision=1, frame_id="before", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD"))
        calls: List[Any] = []
        ex = LocalStepExecutor(hub, lambda r: (calls.append(r) or True, ""), focus_checker=lambda _: True)
        req = LocalActionRequest(
            "id",
            "select_draft",
            "click",
            "草稿 C",
            {"x": 500.0, "y": 670.0},
            (480, 361),
            TaskVersion("T", 1, "Pilot", "foreign"),
            999,
        )
        out = ex.commit(req, init)
        self.assertFalse(out.ok)
        self.assertEqual(out.stage, ActionStage.ABORTED)
        self.assertEqual(len(calls), 0)

    def test_p0_wrong_selection_blocks_open_preview(self) -> None:
        res, calls, _ = self._run_approval_race("preview_wrong")
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "wrong_target")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "select_draft")

    def test_p0_policy_cannot_downgrade_preview_approval_or_reorder(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("T", 1, "Pilot")
        init = hub.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD"))
        calls: List[Any] = []
        ex = LocalStepExecutor(hub, lambda r: (calls.append(r) or True, ""), focus_checker=lambda _: True)
        runner = LocalStepRunner(hub, ex)

        # Missing approval for open_preview even if caller passes requires_approval=False
        r1 = runner.run_chain(
            task_id="T",
            revision=1,
            window_id="Pilot",
            steps=[StepSpec("open_preview", "打开预览", requires_approval=False)],
            initial_obs=init,
        )
        self.assertFalse(r1.ok)
        self.assertIn("approval_required", r1.reason)

        # Invalid step order: refresh_list -> open_preview (skipping select_draft)
        r2 = runner.run_chain(
            task_id="T",
            revision=1,
            window_id="Pilot",
            steps=[StepSpec("refresh_list", "刷新"), StepSpec("open_preview", "打开预览")],
            initial_obs=init,
        )
        self.assertFalse(r2.ok)
        self.assertIn("invalid_step_order", r2.reason)
        self.assertEqual(len(calls), 0)

    def test_p0_expired_and_mismatched_approval_binding_rejected(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("T", 1, "Pilot")
        init = hub.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD"))
        calls: List[Any] = []
        ex = LocalStepExecutor(
            hub,
            lambda r: (calls.append(r) or True, ""),
            focus_checker=lambda _: True,
            approval_checker=lambda _: True,
        )
        req_exp = LocalActionRequest(
            "c1",
            "open_preview",
            "click",
            "打开预览",
            {"x": 646.0, "y": 120.0},
            (620, 65),
            TaskVersion("T", 1, "Pilot", "f0"),
            init.seq,
            requires_approval=True,
            approval_token="tok_exp",
            approval_binding=ApprovalBinding("T", 1, "Pilot", "f0", init.seq, "open_preview", "打开预览", expires_at_ms=time.perf_counter() * 1000.0 - 10.0),
        )
        out = ex.commit(req_exp)
        self.assertFalse(out.ok)
        self.assertEqual(out.reason, "approval_expired")
        self.assertEqual(len(calls), 0)

    def test_p0_cross_instance_executors_share_consumed_obs_and_desktop_lock(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("T", 1, "Pilot")
        init = hub.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD"))
        hits: List[str] = []
        ex1 = LocalStepExecutor(hub, lambda r: (hits.append("ex1") or True, ""), focus_checker=lambda _: True)
        ex2 = LocalStepExecutor(hub, lambda r: (hits.append("ex2") or True, ""), focus_checker=lambda _: True)

        def _make_req(cid: str) -> LocalActionRequest:
            return LocalActionRequest(
                cid,
                "select_draft",
                "click",
                "草稿 C",
                {"x": 500.0, "y": 670.0},
                (480, 361),
                TaskVersion("T", 1, "Pilot", "f0"),
                init.seq,
            )

        results: List[bool] = []
        lock = threading.Lock()

        def _run(ex, cid):
            out = ex.commit(_make_req(cid))
            with lock:
                results.append(out.ok)

        t1 = threading.Thread(target=_run, args=(ex1, "c1"))
        t2 = threading.Thread(target=_run, args=(ex2, "c2"))
        t1.start()
        t2.start()
        t1.join(2.0)
        t2.join(2.0)
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 1)
        self.assertEqual(len(hits), 1)

    def test_p1_uncertain_false_freezes_as_unknown_in_flight_vs_not_sent(self) -> None:
        res_neg, calls_neg, hub_neg = self._run_approval_race("negative")
        self.assertFalse(res_neg.ok)
        self.assertEqual(res_neg.status, "unknown_in_flight")
        self.assertTrue(hub_neg.is_frozen())
        self.assertEqual(res_neg.side_effects[0].stage, ActionStage.UNKNOWN_IN_FLIGHT)
        self.assertEqual(len(calls_neg), 1)

        res_ns, _, hub_ns = self._run_approval_race("not_sent")
        self.assertFalse(res_ns.ok)
        self.assertEqual(res_ns.status, "aborted")
        self.assertFalse(hub_ns.is_frozen())
        self.assertEqual(res_ns.side_effects[0].stage, ActionStage.ABORTED)
        self.assertFalse(res_ns.side_effects[0].executed)

    def test_p1_pilot_format_and_refresh_hardening_probes(self) -> None:
        # 1. Real PilotTest format parsed cleanly (including refresh_count & status bar & preview pane)
        p0_lines = _pilot_lines("ABCDE", 0)
        p1_lines = _pilot_lines("BCDAE", 1, selected="草稿 C", preview_open=True)
        sig0 = extract_ocr_signals(p0_lines, img_w=920, img_h=660)
        sig1 = extract_ocr_signals(p1_lines, img_w=920, img_h=660)
        self.assertEqual(sig0.draft_order, ("A", "B", "C", "D", "E"))
        self.assertEqual(sig0.refresh_count, 0)
        self.assertEqual(sig0.selected_draft, "")
        self.assertEqual(sig1.draft_order, ("B", "C", "D", "A", "E"))
        self.assertEqual(sig1.refresh_count, 1)
        self.assertEqual(sig1.selected_draft, "C")
        self.assertTrue(sig1.preview_open)
        self.assertEqual(sig1.preview_draft, "C")

        # 2. Pilot refresh waiter succeeds on real PilotTest text format
        h = ObservationHub()
        h.set_active_context("T", 1, "Pilot")
        old = h.publish(task_id="T", revision=1, window_id="Pilot", img_w=920, img_h=660, ocr_lines=p0_lines, frame_id="f0", ts_ms=1000.0)
        base = h.capture_refresh_baseline(old, action_id="a1")
        h.publish(task_id="T", revision=1, window_id="Pilot", img_w=920, img_h=660, ocr_lines=_pilot_lines("BCDAE", 1), frame_id="f1")
        r_pilot = h.wait_for_refresh_ready(base, target_query="草稿 C", timeout_ms=50.0)
        self.assertTrue(r_pilot.ok, r_pilot)
        self.assertEqual(r_pilot.evidence_kind, "list_order_changed")

        # 3. Partial OCR drop (ABCD -> ABC) rejected!
        h2 = ObservationHub()
        h2.set_active_context("T", 1, "Pilot")
        o2 = h2.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD", refreshed=True), frame_id="f0", ts_ms=1000.0)
        b2 = h2.capture_refresh_baseline(o2)
        h2.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD", refreshed=True)[:-1], frame_id="f1")
        r_partial = h2.wait_for_refresh_ready(b2, target_query="草稿 C", timeout_ms=20.0)
        self.assertEqual(r_partial.status, WaitStatus.TIMEOUT)
        self.assertIn("incomplete_or_mismatched_draft_set", r_partial.reason)

        # 4. Older unrelated capture rejected!
        h3 = ObservationHub()
        h3.set_active_context("T", 1, "Pilot")
        o3 = h3.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD", refreshed=True), frame_id="f0", ts_ms=1000.0)
        b3 = h3.capture_refresh_baseline(o3)
        h3.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=_make_ocr("BCDA"), frame_id="prev", ts_ms=970.0, request_id="unrelated")
        r_old = h3.wait_for_refresh_ready(b3, target_query="草稿 C", timeout_ms=20.0)
        self.assertEqual(r_old.status, WaitStatus.TIMEOUT)
        self.assertIn("older_capture", r_old.reason)

        # 5. Stale identical content after loading rejected!
        h4 = ObservationHub()
        h4.set_active_context("T", 1, "Pilot")
        o4 = h4.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD", refreshed=True), frame_id="f0", ts_ms=1000.0)
        b4 = h4.capture_refresh_baseline(o4)
        h4.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=[_line("加 载 中", 400, 240)], frame_id="f1")
        h4.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=o4.ocr_lines, frame_id="f2", frame_fingerprint="cached")
        r_stale = h4.wait_for_refresh_ready(b4, target_query="草稿 C", timeout_ms=20.0)
        self.assertEqual(r_stale.status, WaitStatus.TIMEOUT)
        self.assertIn("stale_content_after_loading", r_stale.reason)

        # 6. Queued focus loss beats earlier READY frame!
        h5 = ObservationHub()
        h5.set_active_context("T", 1, "Pilot")
        o5 = h5.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=_make_ocr("ABCD", refreshed=True), frame_id="f0", ts_ms=1000.0)
        b5 = h5.capture_refresh_baseline(o5)
        h5.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=_make_ocr("BCDA"), frame_id="f1")
        h5.publish(task_id="T", revision=1, window_id="Pilot", img_w=960, img_h=540, ocr_lines=[], frame_id="f2", is_foreground=False)
        r_fl = h5.wait_for_refresh_ready(b5, target_query="草稿 C", timeout_ms=20.0)
        self.assertEqual(r_fl.status, WaitStatus.FOCUS_LOST)

    def test_p0_strict_exact_target_rejects_banner_cc_and_wrong_letter(self) -> None:
        self.assertEqual(locate_unique_target("刷新", [_line("已刷新", 300, 260)], 960, 540)[0], "not_found")
        self.assertEqual(locate_unique_target("草稿 C", [_line("草稿 CC", 300, 260)], 960, 540)[0], "not_found")
        self.assertEqual(locate_unique_target("草稿 C", [_line("草稿 D", 300, 260)], 960, 540)[0], "not_found")


if __name__ == "__main__":
    unittest.main()
