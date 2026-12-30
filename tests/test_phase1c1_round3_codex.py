"""
Round-3 Codex Follow-Up Regression Tests:
1. Full 3-step `LocalStepRunner` replay using real saved V2 PilotTest screenshots (Seed 201 & Seed 202)
   verifying pre-select order & target row carry-over into `open_preview`.
2. Tightened blue-row multi-evidence guard:
   - rows 4 & 5 simultaneously unreadable & swapped -> fails closed (NOT confirmed!)
   - two blue rows (even if caller sets blue_ambiguous=False!) -> fails closed!
   - OCR status conflicts ("草稿 B", "无", preview "草稿 D") -> fails closed!
3. Independent authoritative coordinate check in `LocalStepExecutor`:
   - rejects forged click coords with `target_bounds_norm=None`
   - rejects forged click coords with full-screen `target_bounds_norm`
   - rejects missing/absent target in `auth_obs.ocr_lines`.
"""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple

from live_pilot.paths import WORK_DIR
from live_pilot.backends.local_executor import LocalActionRequest, LocalStepExecutor
from live_pilot.grounding import LocalFastGrounder
from live_pilot.observation_wait import ObservationHub, WaitStatus, extract_ocr_signals
from live_pilot.observers.pure_visual_pilot import detect_pilot_selected_row_blue
from live_pilot.protocol import ActionStage, TaskVersion
from live_pilot.step_runner import LocalStepRunner, StepSpec

V2_DIR = WORK_DIR / "results/phase1c1_v2_20261222"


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


def _pilot_frame(
    order: str,
    n: int,
    *,
    status_text: str,
    row_override: Dict[int, str] | None = None,
    preview_lines: List[Dict[str, Any]] | None = None,
) -> List[Dict[str, Any]]:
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


class TestPhase1C1Round3Codex(unittest.TestCase):
    def test_v2_real_screenshots_full_three_step_replay_seed_201_and_202(self) -> None:
        if not (V2_DIR / "init_201.jpg").exists():
            self.skipTest("V2 screenshots directory not found")

        grounder = LocalFastGrounder(vlm_fallback_url="", vlm_fallback_model="")
        try:
            grounder.warmup()
            for seed, target_draft, exp_sel_ev, exp_prev_ev in (
                (201, "草稿 C", "selection_confirmed_multi_evidence", "preview_confirmed_multi_evidence"),
                (202, "草稿 E", "selection_confirmed", "preview_confirmed"),
            ):
                frames: Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any], int, int]] = {}
                for stage in ("init", "refreshed", "selected", "preview"):
                    raw = (V2_DIR / f"{stage}_{seed}.jpg").read_bytes()
                    ocr = grounder.ocr.recognize(raw)
                    self.assertTrue(ocr.get("ok"), f"{seed}/{stage}")
                    lines = list(ocr.get("lines") or [])
                    ev = detect_pilot_selected_row_blue(raw, ocr_lines=lines)
                    frames[stage] = (lines, ev, int(ocr["width"]), int(ocr["height"]))

                hub = ObservationHub()
                task_id = f"replay_{seed}"
                hub.set_active_context(task_id, 1, "hwnd_v2", pid=100, hwnd=0x200)
                dispatched: List[LocalActionRequest] = []

                def _pub(stage: str, frame_id: str) -> None:
                    lines, ev, w, h = frames[stage]
                    hub.publish(
                        window_id="hwnd_v2",
                        task_id=task_id,
                        revision=1,
                        frame_id=frame_id,
                        img_w=w,
                        img_h=h,
                        pid=100,
                        hwnd=0x200,
                        ocr_lines=lines,
                        meta={"selection_evidence": ev},
                    )

                def _dispatcher(req: LocalActionRequest) -> Tuple[bool, str]:
                    dispatched.append(req)
                    if req.step_name == "refresh_list":
                        _pub("refreshed", f"f_ref_{seed}")
                    elif req.step_name == "select_draft":
                        _pub("selected", f"f_sel_{seed}")
                    elif req.step_name == "open_preview":
                        _pub("preview", f"f_prev_{seed}")
                    return True, ""

                ex = LocalStepExecutor(
                    hub,
                    _dispatcher,
                    focus_checker=lambda wid: wid == "hwnd_v2",
                    approval_checker=lambda req: req.approval_token == f"tok_{seed}",
                    bound_pid=100,
                    bound_hwnd=0x200,
                )
                runner = LocalStepRunner(
                    hub,
                    ex,
                    approval_requester=lambda step, obs, ver: (True, f"tok_{seed}"),
                )
                _pub("init", f"f_init_{seed}")
                res = runner.run_chain(
                    task_id=task_id,
                    revision=1,
                    window_id="hwnd_v2",
                    steps=[
                        StepSpec("refresh_list", "刷新列表"),
                        StepSpec("select_draft", target_draft),
                        StepSpec("open_preview", "打开预览", requires_approval=True),
                    ],
                )
                self.assertTrue(res.ok, f"seed={seed}: {res}")
                self.assertEqual(res.completed_steps, ["refresh_list", "select_draft", "open_preview"])
                self.assertEqual(len(dispatched), 3)
                sel_ev = [e for e in res.timeline if e.phase == "confirm_select"][0]
                prev_ev = [e for e in res.timeline if e.phase == "confirm_preview"][0]
                self.assertEqual(sel_ev.evidence_kind, exp_sel_ev, f"seed={seed}: {sel_ev}")
                self.assertEqual(prev_ev.evidence_kind, exp_prev_ev, f"seed={seed}: {prev_ev}")
                # Check refresh button pixel coordinate matches Codex independent replay (108, 118)
                self.assertEqual(dispatched[0].point_px, (108, 118))
                # Check open_preview pixel coordinate matches Codex independent replay (292, 118)
                self.assertEqual(dispatched[2].point_px, (292, 118))
        finally:
            grounder.close()

    def test_rows_4_and_5_both_unreadable_and_swapped_fails_closed(self) -> None:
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
        # Rows 4 and 5 are BOTH unreadable (e.g. swapped C/D behind garbled OCR!)
        hub.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1_swapped_unreadable",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame(
                "ABEDC",  # conceptually swapped on screen!
                1,
                status_text="当 前 选 中 ： 草 稿 （ | 顺 览 状 态 ： 关 闭 | 列 表 刷 新 次 数 ： 1",
                row_override={4: "4 · 草 稿 （", 5: "5 · 草 稿 ？"},
            ),
            meta={
                "selection_evidence": {
                    "blue_selected_row_1based": 4,
                    "blue_ambiguous": False,
                    "blue_row_ratios": {"1": 0.0, "2": 0.0, "3": 0.0, "4": 1.0, "5": 0.0},
                }
            },
        )
        res = hub.wait_for_selection_confirmed(
            base, "C", timeout_ms=40.0, expected_row_1based=4, pre_select_order=order
        )
        self.assertEqual(res.status, WaitStatus.TIMEOUT, res)
        self.assertIn("incomplete_unselected_row_anchors:3/4", res.reason)

    def test_double_blue_rows_rejected_even_without_ambiguous_flag(self) -> None:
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
        hub.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1_two_blue",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame(
                "ABECD",
                1,
                status_text="当 前 选 中 ： 草 稿 （ | 顺 览 状 态 ： 关 闭 | 列 表 刷 新 次 数 ： 1",
                row_override={4: "4 · 草 稿 （"},
            ),
            meta={
                "selection_evidence": {
                    "blue_selected_row_1based": 4,
                    "blue_ambiguous": False,  # Caller lies! Ratio map still exposes 2 blue rows!
                    "blue_row_ratios": {"1": 0.0, "2": 0.85, "3": 0.0, "4": 0.95, "5": 0.0},
                }
            },
        )
        res = hub.wait_for_selection_confirmed(
            base, "C", timeout_ms=40.0, expected_row_1based=4, pre_select_order=order
        )
        self.assertEqual(res.status, WaitStatus.TIMEOUT, res)
        self.assertIn("multiple_blue_highlighted_rows", res.reason)

    def test_ocr_status_conflicts_with_blue_row_rejected(self) -> None:
        order = ("A", "B", "E", "C", "D")

        # 1) Select: status says "草稿 B", blue says row 4 ("C") -> WRONG_TARGET
        h1 = ObservationHub()
        h1.set_active_context("T", 1, "Pilot")
        b1 = h1.capture_refresh_baseline(
            h1.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1"))
        )
        h1.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 草稿 B | 预览状态: 关闭 | 列表刷新次数: 1"),
            meta={"selection_evidence": {"blue_selected_row_1based": 4, "blue_ambiguous": False, "blue_row_ratios": {"1": 0.0, "2": 0.0, "3": 0.0, "4": 1.0, "5": 0.0}}},
        )
        r1 = h1.wait_for_selection_confirmed(b1, "C", timeout_ms=40.0, expected_row_1based=4, pre_select_order=order)
        self.assertEqual(r1.status, WaitStatus.WRONG_TARGET)

        # 2) Preview: status explicitly says "当前选中: 无", preview says open, blue says row 4 -> WRONG_TARGET!
        h2 = ObservationHub()
        h2.set_active_context("T", 1, "Pilot")
        b2 = h2.capture_refresh_baseline(
            h2.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1"))
        )
        h2.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame(
                "ABECD",
                1,
                status_text="当前选中: 无 | 预览状态: 已打开 | 列表刷新次数: 1",
                row_override={4: "4 · 草 稿 （"},
                preview_lines=[_line("正在预览：", 660, 320, 120, 28), _line("草稿 （", 660, 370, 120, 28), _line("状态：已打开", 660, 420, 140, 28)],
            ),
            meta={"selection_evidence": {"blue_selected_row_1based": 4, "blue_ambiguous": False, "blue_row_ratios": {"1": 0.0, "2": 0.0, "3": 0.0, "4": 1.0, "5": 0.0}}},
        )
        r2 = h2.wait_for_preview_confirmed(b2, "C", timeout_ms=40.0, expected_row_1based=4, pre_select_order=order)
        self.assertEqual(r2.status, WaitStatus.WRONG_TARGET)

        # 3) Preview: preview OCR says "草稿 D" while blue says row 4 ("C") -> WRONG_TARGET!
        h3 = ObservationHub()
        h3.set_active_context("T", 1, "Pilot")
        b3 = h3.capture_refresh_baseline(
            h3.publish(window_id="Pilot", task_id="T", revision=1, frame_id="f0", img_w=960, img_h=760, ocr_lines=_pilot_frame("ABECD", 1, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 1"))
        )
        h3.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            ocr_lines=_pilot_frame(
                "ABECD",
                1,
                status_text="当 前 选 中 ： 草 稿 （ | 顺 览 状 态 ： 已 打 开 | 列 表 刷 新 次 数 ： 1",
                row_override={4: "4 · 草 稿 （"},
                preview_lines=[_line("正在预览：", 660, 320, 120, 28), _line("草稿 D", 660, 370, 120, 28), _line("状态：已打开", 660, 420, 140, 28)],
            ),
            meta={"selection_evidence": {"blue_selected_row_1based": 4, "blue_ambiguous": False, "blue_row_ratios": {"1": 0.0, "2": 0.0, "3": 0.0, "4": 1.0, "5": 0.0}}},
        )
        r3 = h3.wait_for_preview_confirmed(b3, "C", timeout_ms=40.0, expected_row_1based=4, pre_select_order=order)
        self.assertEqual(r3.status, WaitStatus.WRONG_TARGET)

    def test_executor_independently_rejects_forged_coords_without_or_with_fake_bounds(self) -> None:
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
            bound_pid=100,
            bound_hwnd=0xABC,
        )

        # 1) Missing target_bounds_norm + coords pointing far away from "刷新列表"
        req_no_bounds = LocalActionRequest(
            "c1",
            "refresh_list",
            "click",
            "刷新列表",
            {"x": 500.0, "y": 500.0},
            (480, 380),
            TaskVersion("T", 1, "Pilot", "f0"),
            obs.seq,
            target_bounds_norm=None,
        )
        out1 = ex.commit(req_no_bounds)
        self.assertFalse(out1.ok)
        self.assertEqual(out1.stage, ActionStage.ABORTED)
        self.assertIn("authoritative_target_bounds", out1.reason)

        # 2) Forged full-screen target_bounds_norm + coords clicking "打开预览" while claiming "刷新列表"
        req_fake_bounds = LocalActionRequest(
            "c2",
            "refresh_list",
            "click",
            "刷新列表",
            {"x": 292.0, "y": 155.0},
            (280, 118),
            TaskVersion("T", 1, "Pilot", "f0"),
            obs.seq,
            target_bounds_norm={"x": 0.0, "y": 0.0, "width": 1000.0, "height": 1000.0},
        )
        out2 = ex.commit(req_fake_bounds)
        self.assertFalse(out2.ok)
        self.assertEqual(out2.stage, ActionStage.ABORTED)
        self.assertIn("authoritative_target_bounds", out2.reason)

        # 3) Absent target in auth_obs.ocr_lines ("草稿 E" omitted)
        obs2 = hub.publish(
            window_id="Pilot",
            task_id="T",
            revision=1,
            frame_id="f1",
            img_w=960,
            img_h=760,
            pid=100,
            hwnd=0xABC,
            ocr_lines=_pilot_frame("ABCD", 0, status_text="当前选中: 无 | 预览状态: 关闭 | 列表刷新次数: 0"),
        )
        req_missing = LocalActionRequest(
            "c3",
            "select_draft",
            "click",
            "草稿 E",
            {"x": 150.0, "y": 700.0},
            (144, 531),
            TaskVersion("T", 1, "Pilot", "f1"),
            obs2.seq,
        )
        out3 = ex.commit(req_missing)
        self.assertFalse(out3.ok)
        self.assertIn("authoritative_target_not_found", out3.reason)
        self.assertEqual(len(calls), 0)


if __name__ == "__main__":
    unittest.main()
