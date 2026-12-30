"""
Regression tests for Codex's Phase 1C-1 follow-up findings:
1. Trusted PID/HWND binding cannot be overridden by req.expected_pid or bypassed by missing PID/HWND.
2. Standalone `refresh_list` MUST wait for post-refresh evidence (never falsely succeeds without new frame).
3. Exact target-point occlusion blocks commit at the LocalStepExecutor commit boundary.
4. Multi-evidence selection/preview confirmation handles bold 'C' -> '（' ONLY when blue highlight,
   pre-click row anchor, and intact unselected rows all agree — and fails closed on ANY contradiction.
5. Norm -> client px -> screen px unit conversion matches Codex's (113, 155) -> (108, 118).
"""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any, Dict, List

from live_pilot.paths import WORK_DIR
from live_pilot.backends.local_executor import LocalActionRequest, LocalStepExecutor
from live_pilot.observation_wait import ObservationHub, WaitStatus
from live_pilot.observers.pure_visual_pilot import client_point_to_screen, detect_pilot_selected_row_blue
from live_pilot.protocol import ActionStage, TaskVersion
from live_pilot.step_runner import LocalStepRunner, StepSpec


def _line(text: str, x: float, y: float, w: float = 200.0, h: float = 30.0) -> Dict[str, Any]:
    chars = [ch for ch in text if not ch.isspace()]
    cw = w / max(1, len(chars))
    return {
        "text": text,
        "words": [
            {"text": ch, "x": round(x + i * cw, 1), "y": y, "w": round(cw, 1), "h": h}
            for i, ch in enumerate(chars)
        ],
    }


def _pilot_frame(order: str, n: int, *, status_text: str, row_override: Dict[int, str] | None = None, preview_lines: List[Dict[str, Any]] | None = None) -> List[Dict[str, Any]]:
    lines = [
        _line("PilotTest 合成测试窗口", 20, 18, 280, 30),
        _line("刷新列表", 40, 100, 120, 36),
        _line("打开预览", 220, 100, 120, 36),
        _line("预览面板", 660, 150, 120, 30),
        _line(status_text, 20, 710, 620, 28),
    ]
    for i, ch in enumerate(order, start=1):
        txt = row_override[i] if (row_override and i in row_override) else f"{i}.  草稿 {ch}    （文档项）"
        lines.append(_line(txt, 60, 150 + i * 90, 300, 34))
    if preview_lines:
        lines.extend(preview_lines)
    return lines


class TestPhase1C1CodexFollowup(unittest.TestCase):
    def test_pid_and_hwnd_binding_cannot_be_overridden_or_missing(self) -> None:
        base_lines = _pilot_frame("ABCDE", 0, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 0")
        for case, obs_pid, req_pid, obs_hwnd, req_hwnd, expected_err in (
            ("wrong_pid_req_tries_override", 101, 101, 0xABC, 0xABC, "pid_mismatch"),
            ("missing_obs_pid", None, None, 0xABC, 0xABC, "missing_obs_pid"),
            ("wrong_hwnd_req_tries_override", 100, 100, 0xDEF, 0xDEF, "hwnd_mismatch"),
            ("missing_obs_hwnd", 100, 100, None, None, "missing_obs_hwnd"),
        ):
            hub = ObservationHub()
            hub.set_active_context("T", 1, "Pilot", pid=100, hwnd=0xABC)
            obs = hub.publish(
                window_id="Pilot",
                task_id="T",
                revision=1,
                frame_id="f0",
                img_w=960,
                img_h=760,
                pid=obs_pid,
                hwnd=obs_hwnd,
                ocr_lines=base_lines,
            )
            calls: List[Any] = []
            ex = LocalStepExecutor(
                hub,
                lambda r: (calls.append(r) or True, ""),
                focus_checker=lambda _: True,
                bound_pid=100,
                bound_hwnd=0xABC,
            )
            req = LocalActionRequest(
                "c1",
                "refresh_list",
                "click",
                "刷新列表",
                {"x": 104.0, "y": 155.0},
                (100, 118),
                TaskVersion("T", 1, "Pilot", "f0"),
                obs.seq,
                expected_pid=req_pid,
                expected_hwnd=req_hwnd,
            )
            out = ex.commit(req)
            self.assertFalse(out.ok, f"{case}: should fail!")
            self.assertEqual(out.stage, ActionStage.ABORTED, case)
            self.assertIn(expected_err, out.reason, case)
            self.assertEqual(len(calls), 0, case)

        # Hub also rejects rebinding PID for same task_id
        hub2 = ObservationHub()
        self.assertTrue(hub2.set_active_context("T2", 1, "Pilot", pid=100, hwnd=0xABC))
        self.assertFalse(hub2.set_active_context("T2", 1, "Pilot", pid=101, hwnd=0xABC))
        self.assertEqual(hub2.active_context()["pid"], 100)

    def test_standalone_refresh_waits_for_post_refresh_frame(self) -> None:
        base_lines = _pilot_frame("ABCDE", 0, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 0")
        fresh_lines = _pilot_frame("BCDAE", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1")

        # 1) No new frame -> MUST timeout (NOT succeeded!)
        h1 = ObservationHub()
        h1.set_active_context("T", 1, "Pilot", pid=100, hwnd=0xABC)
        o1 = h1.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, pid=100, hwnd=0xABC, ocr_lines=base_lines)
        ex1 = LocalStepExecutor(h1, lambda r: (True, ""), focus_checker=lambda _: True, bound_pid=100, bound_hwnd=0xABC)
        r1 = LocalStepRunner(h1, ex1).run_chain(
            task_id="T",
            revision=1,
            window_id="Pilot",
            steps=[StepSpec("refresh_list", "刷新列表", wait_timeout_ms=50.0)],
            initial_obs=o1,
        )
        self.assertFalse(r1.ok, r1)
        self.assertEqual(r1.status, "timeout")
        self.assertEqual(r1.completed_steps, [])

        # 2) Fresh frame emitted -> MUST succeed with evidence_seq > baseline_seq!
        h2 = ObservationHub()
        h2.set_active_context("T", 1, "Pilot", pid=100, hwnd=0xABC)
        o2 = h2.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, pid=100, hwnd=0xABC, ocr_lines=base_lines)

        def _disp_refresh(r):
            h2.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f1", img_w=960, img_h=760, pid=100, hwnd=0xABC, ocr_lines=fresh_lines)
            return True, ""

        ex2 = LocalStepExecutor(h2, _disp_refresh, focus_checker=lambda _: True, bound_pid=100, bound_hwnd=0xABC)
        r2 = LocalStepRunner(h2, ex2).run_chain(
            task_id="T",
            revision=1,
            window_id="Pilot",
            steps=[StepSpec("refresh_list", "刷新列表", wait_timeout_ms=200.0)],
            initial_obs=o2,
        )
        self.assertTrue(r2.ok, r2)
        self.assertEqual(r2.completed_steps, ["refresh_list"])
        ev = [e for e in r2.timeline if e.phase == "wait_refresh"][0]
        self.assertEqual(ev.baseline_seq, 1)
        self.assertEqual(ev.evidence_seq, 2)

    def test_exact_target_point_occlusion_blocks_commit(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("T", 1, "Pilot", pid=100, hwnd=0xABC)
        obs = hub.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f0",
            img_w=960,
            img_h=760,
            pid=100,
            hwnd=0xABC,
            ocr_lines=_pilot_frame("ABCDE", 0, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 0"),
        )
        calls: List[Any] = []
        ex = LocalStepExecutor(
            hub,
            lambda r: (calls.append(r) or True, ""),
            focus_checker=lambda _: True,
            point_occlusion_checker=lambda px, bnd, w, h: (True, "foreign_hwnds:['0x999']"),
            bound_pid=100,
            bound_hwnd=0xABC,
        )
        req = LocalActionRequest(
            "c1",
            "refresh_list",
            "click",
            "刷新列表",
            {"x": 113.0, "y": 155.0},
            (108, 118),
            TaskVersion("T", 1, "Pilot", "f0"),
            obs.seq,
        )
        out = ex.commit(req)
        self.assertFalse(out.ok)
        self.assertIn("target_point_occluded", out.reason)
        self.assertEqual(len(calls), 0)

    def test_multi_evidence_selection_bold_c_and_contradiction_guards(self) -> None:
        order = ("A", "B", "E", "C", "D")
        hub = ObservationHub()
        hub.set_active_context("T", 1, "Pilot")
        o0 = hub.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f0",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1"),
        )
        base = hub.capture_refresh_baseline(o0)

        # 1) Bold 'C' -> '（' in status bar AND row 4, WITH unique blue row 4 + intact unselected rows 1,2,3,5
        o_ok = hub.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame(
                "ABECD",
                1,
                status_text="当 前 选 中 ： 草 稿 （ | 顺 览 状 态 ： 关 闭 | 列 表 刷 新 次 数 ： 1",
                row_override={4: "4 · 草 稿 （"},
            ),
            meta={"selection_evidence": {"blue_selected_row_1based": 4, "blue_ambiguous": False}},
        )
        res_ok = hub.wait_for_selection_confirmed(base, "C", timeout_ms=50.0, expected_row_1based=4, pre_select_order=order)
        self.assertTrue(res_ok.ok, res_ok)
        self.assertEqual(res_ok.evidence_kind, "selection_confirmed_multi_evidence")

        # 2) Preview panel confirms open + bold 'C' -> '（' with intact blue row 4
        p_base = hub.capture_refresh_baseline(o_ok)
        hub.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f2_prev",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame(
                "ABECD",
                1,
                status_text="当 前 选 中 ： 草 稿 （ | 顺 览 状 态 ： 已 打 开 | 列 表 刷 新 次 数 ： 1",
                row_override={4: "4 · 草 稿 （"},
                preview_lines=[_line("正在预览：", 660, 320, 120, 28), _line("草稿 （", 660, 370, 120, 28), _line("状态：已打开", 660, 420, 140, 28)],
            ),
            meta={"selection_evidence": {"blue_selected_row_1based": 4, "blue_ambiguous": False}},
        )
        res_prev = hub.wait_for_preview_confirmed(p_base, "C", timeout_ms=50.0, expected_row_1based=4, pre_select_order=order)
        self.assertTrue(res_prev.ok, res_prev)
        self.assertEqual(res_prev.evidence_kind, "preview_confirmed_multi_evidence")

        # 3) Contradiction: OCR says B while blue says row 4 (C) -> WRONG_TARGET!
        h_c = ObservationHub()
        h_c.set_active_context("T", 1, "Pilot")
        b_c = h_c.capture_refresh_baseline(
            h_c.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1"))
        )
        h_c.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 草稿 B | 预览状态: 关闭 | 列表刷新次数: 1"),
            meta={"selection_evidence": {"blue_selected_row_1based": 4, "blue_ambiguous": False}},
        )
        r_c = h_c.wait_for_selection_confirmed(b_c, "C", timeout_ms=50.0, expected_row_1based=4, pre_select_order=order)
        self.assertEqual(r_c.status, WaitStatus.WRONG_TARGET)

        # 4) Contradiction: list reshuffled (row 1 is E instead of A) -> WRONG_TARGET!
        h_s = ObservationHub()
        h_s.set_active_context("T", 1, "Pilot")
        b_s = h_s.capture_refresh_baseline(
            h_s.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1"))
        )
        h_s.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame("EBACD", 1, status_text="当 前 选 中 ： 草 稿 （ | 顺 览 状 态 ： 关 闭 | 列 表 刷 新 次 数 ： 1", row_override={4: "4 · 草 稿 （"}),
            meta={"selection_evidence": {"blue_selected_row_1based": 4, "blue_ambiguous": False}},
        )
        r_s = h_s.wait_for_selection_confirmed(b_s, "C", timeout_ms=50.0, expected_row_1based=4, pre_select_order=order)
        self.assertEqual(r_s.status, WaitStatus.WRONG_TARGET)

        # 5) Two blue rows (ambiguous) -> TIMEOUT fail-closed!
        h_a = ObservationHub()
        h_a.set_active_context("T", 1, "Pilot")
        b_a = h_a.capture_refresh_baseline(
            h_a.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1"))
        )
        h_a.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame("ABECD", 1, status_text="当 前 选 中 ： 草 稿 （ | 顺 览 状 态 ： 关 闭 | 列 表 刷 新 次 数 ： 1", row_override={4: "4 · 草 稿 （"}),
            meta={"selection_evidence": {"blue_selected_row_1based": None, "blue_ambiguous": True}},
        )
        r_a = h_a.wait_for_selection_confirmed(b_a, "C", timeout_ms=30.0, expected_row_1based=4, pre_select_order=order)
        self.assertEqual(r_a.status, WaitStatus.TIMEOUT)

    def test_coord_unit_conversion_and_real_saved_selected_201_blue_row(self) -> None:
        px = round(113 * (960 - 1) / 1000.0)
        py = round(155 * (760 - 1) / 1000.0)
        self.assertEqual((px, py), (108, 118))
        self.assertEqual(client_point_to_screen((180, 90, 1140, 850), px, py), (288, 208))

        jpg_path = WORK_DIR / "results/phase1c1_readonly_20261222/selected_201.jpg"
        if jpg_path.exists():
            ev = detect_pilot_selected_row_blue(jpg_path.read_bytes())
            self.assertEqual(ev["blue_selected_row_1based"], 4, ev)
            self.assertFalse(ev["blue_ambiguous"], ev)


if __name__ == "__main__":
    unittest.main()
