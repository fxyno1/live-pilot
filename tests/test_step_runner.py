"""
Phase 1B Offline Tests: Local OCR Chained Execution (`LocalStepRunner` + `LocalStepExecutor`).

Covers:
1. Full 2-step & 3-step chain (refresh -> select draft C -> open preview) with reshuffled rows,
   verifying ZERO stale coordinate reuse and local approval single-action scope.
2. Approval token reuse blocked (approval for refresh CANNOT authorize open_preview).
3. Cancel / barge-in at ALL 4 stages:
   (a) waiting for post-refresh frame
   (b) target located, before commit
   (c) waiting approval, before commit
   (d) after step 1 already committed (reports side effect honestly, blocks step 2/3!)
4. Focus loss right before commit -> ABORTED, 0 OS submissions.
5. Observation superseded between locate and commit -> ABORTED, 0 stale clicks.
6. Disallowed step names (save/send/delete) and >3 steps rejected immediately.
"""

from __future__ import annotations

import threading
import time
import unittest
from typing import Any, Dict, List, Sequence, Tuple

from live_pilot.backends.local_executor import LocalActionRequest, LocalStepExecutor
from live_pilot.observation_wait import ObservationHub
from live_pilot.protocol import ActionStage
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


def _make_ocr(order: Sequence[str], *, refreshed: bool = False) -> List[Dict[str, Any]]:
    lines = [
        _line("刷 新", 760, 50, 80, 30),
        _line("打 开 预 览", 560, 50, 120, 30),
    ]
    if refreshed:
        lines.append(_line("已 刷 新", 200, 50, 90, 30))
    for i, c in enumerate(order):
        lines.append(_line(f"草 稿 {c}", 420, 155 + i * 96, 120, 30))
    return lines


class TestLocalStepRunner(unittest.TestCase):
    def _setup(self, initial_order: str = "ABCD", *, refreshed_init: bool = False, emit_post_select: bool = False):
        hub = ObservationHub()
        hub.set_active_context("task_1", 1, "hwnd_pilot")
        dispatched: List[LocalActionRequest] = []
        focus_ok = [True]
        valid_tokens: set[str] = set()

        def dispatcher(req: LocalActionRequest) -> Tuple[bool, str]:
            dispatched.append(req)
            if req.step_name == "refresh_list":
                # Simulate UI refreshing asynchronously 10 ms after click
                def _refresh() -> None:
                    time.sleep(0.01)
                    hub.publish(
                        window_id="hwnd_pilot",
                        task_id="task_1",
                        revision=1,
                        frame_id="f_after_refresh",
                        img_w=960,
                        img_h=540,
                        ocr_lines=_make_ocr("BCDA", refreshed=True),
                    )
                threading.Thread(target=_refresh, daemon=True).start()
            elif req.step_name == "select_draft" and emit_post_select:
                letter = req.target_query.replace("草稿", "").strip()
                hub.publish(
                    window_id="hwnd_pilot",
                    task_id="task_1",
                    revision=1,
                    frame_id="f_after_select",
                    img_w=960,
                    img_h=540,
                    ocr_lines=_make_ocr("BCDA", refreshed=True) + [_line(f"当前选中: 草稿 {letter} | 预览状态: 关闭 | 列表刷新次数: 1", 20, 500, 500, 28)],
                )
            return True, ""

        executor = LocalStepExecutor(
            hub,
            dispatcher,
            focus_checker=lambda wid: focus_ok[0] and wid == "hwnd_pilot",
            approval_checker=lambda req: req.approval_token in valid_tokens,
        )
        runner = LocalStepRunner(
            hub,
            executor,
            approval_requester=lambda step, obs, ver: (True, f"tok_{step.name}")
            if f"tok_{step.name}" in valid_tokens
            else (False, ""),
        )
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="task_1",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ocr_lines=_make_ocr(initial_order, refreshed=refreshed_init),
        )
        return hub, executor, runner, dispatched, focus_ok, valid_tokens, init_obs

    def test_three_step_refresh_select_preview_requires_fresh_obs_after_select(self) -> None:
        _, _, runner, dispatched, _, valid_tokens, init_obs = self._setup("ABCD", refreshed_init=True)
        valid_tokens.add("tok_open_preview")
        res = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[
                StepSpec("refresh_list", "刷新"),
                StepSpec("select_draft", "草稿 C", wait_timeout_ms=60.0),
                StepSpec("open_preview", "打开预览", requires_approval=True),
            ],
            initial_obs=init_obs,
        )
        # After Step 2 (select_draft), no fresh selection confirmation frame arrives -> Step 3 MUST NOT execute!
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "timeout")
        self.assertEqual(res.completed_steps, ["refresh_list"])
        self.assertEqual(len(dispatched), 2)
        self.assertTrue(232 <= dispatched[1].point_px[1] <= 306, dispatched[1].point_px)
        self.assertEqual(dispatched[1].version.observation_id, "f_after_refresh")
        self.assertIn("awaiting_selection_confirmation", res.reason)

    def test_three_step_full_chain_succeeds_with_fresh_post_select_obs(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("task_3", 1, "hwnd_pilot")
        dispatched: List[LocalActionRequest] = []
        valid_tokens = {"tok_open_preview"}

        def dispatcher(req: LocalActionRequest) -> Tuple[bool, str]:
            dispatched.append(req)
            if req.step_name == "refresh_list":
                hub.publish(
                    window_id="hwnd_pilot",
                    task_id="task_3",
                    revision=1,
                    frame_id="f_after_refresh",
                    img_w=960,
                    img_h=540,
                    ocr_lines=_make_ocr("BCDA", refreshed=True),
                )
            elif req.step_name == "select_draft":
                hub.publish(
                    window_id="hwnd_pilot",
                    task_id="task_3",
                    revision=1,
                    frame_id="f_after_select",
                    img_w=960,
                    img_h=540,
                    ocr_lines=_make_ocr("BCDA", refreshed=True)
                    + [_line("当前选中: 草稿 C | 预览状态: 关闭 | 列表刷新次数: 1", 20, 500, 520, 28)],
                )
            elif req.step_name == "open_preview":
                hub.publish(
                    window_id="hwnd_pilot",
                    task_id="task_3",
                    revision=1,
                    frame_id="f_after_preview",
                    img_w=960,
                    img_h=540,
                    ocr_lines=_make_ocr("BCDA", refreshed=True)
                    + [
                        _line("当前选中: 草稿 C | 预览状态: 已打开 | 列表刷新次数: 1", 20, 500, 520, 28),
                        _line("正在预览：草稿 C", 660, 240, 180, 28),
                    ],
                )
            return True, ""

        executor = LocalStepExecutor(
            hub,
            dispatcher,
            focus_checker=lambda wid: wid == "hwnd_pilot",
            approval_checker=lambda req: req.approval_token in valid_tokens,
        )
        runner = LocalStepRunner(
            hub,
            executor,
            approval_requester=lambda step, obs, ver: (True, f"tok_{step.name}")
            if f"tok_{step.name}" in valid_tokens
            else (False, ""),
        )
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="task_3",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ocr_lines=_make_ocr("ABCD", refreshed=True),
        )
        res = runner.run_chain(
            task_id="task_3",
            revision=1,
            window_id="hwnd_pilot",
            steps=[
                StepSpec("refresh_list", "刷新"),
                StepSpec("select_draft", "草稿 C"),
                StepSpec("open_preview", "打开预览", requires_approval=True),
            ],
            initial_obs=init_obs,
        )
        self.assertTrue(res.ok, res)
        self.assertEqual(res.completed_steps, ["refresh_list", "select_draft", "open_preview"])
        self.assertEqual([d.version.observation_id for d in dispatched], ["f_0", "f_after_refresh", "f_after_select"])
        self.assertTrue(232 <= dispatched[1].point_px[1] <= 306, dispatched[1].point_px)
        self.assertLess(res.total_ms, 350.0)

    def test_two_step_refresh_and_select_succeeds_under_350ms(self) -> None:
        _, _, runner, dispatched, _, _, init_obs = self._setup("ABCD", refreshed_init=True, emit_post_select=True)
        res = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[
                StepSpec("refresh_list", "刷新"),
                StepSpec("select_draft", "草稿 C"),
            ],
            initial_obs=init_obs,
        )
        self.assertTrue(res.ok, res)
        self.assertEqual(res.completed_steps, ["refresh_list", "select_draft"])
        self.assertEqual(len(dispatched), 2)
        self.assertTrue(232 <= dispatched[1].point_px[1] <= 306, dispatched[1].point_px)
        self.assertLess(res.total_ms, 350.0)
        wait_ev = [e for e in res.timeline if e.phase == "wait_refresh"][0]
        self.assertEqual(wait_ev.baseline_seq, 1)
        self.assertEqual(wait_ev.evidence_seq, 2)

    def test_single_action_approval_token_cannot_be_reused(self) -> None:
        hub, executor, runner, dispatched, _, valid_tokens, init_obs = self._setup("ABCD", refreshed_init=False)
        valid_tokens.add("one_shot_tok")
        req1 = LocalActionRequest(
            call_id="c1",
            step_name="refresh_list",
            action="click",
            target_query="刷新",
            point_norm={"x": 830, "y": 120},
            point_px=(796, 65),
            version=runner_ver(init_obs),
            observation_seq=init_obs.seq,
            requires_approval=True,
            approval_token="one_shot_tok",
        )
        out1 = executor.commit(req1, init_obs)
        self.assertTrue(out1.ok)
        obs2 = hub.publish(
            window_id="hwnd_pilot",
            task_id="task_1",
            revision=1,
            frame_id="f_2",
            img_w=960,
            img_h=540,
            ocr_lines=_make_ocr("BCDA", refreshed=True),
        )
        req2 = LocalActionRequest(
            call_id="c2",
            step_name="open_preview",
            action="click",
            target_query="打开预览",
            point_norm={"x": 640, "y": 120},
            point_px=(614, 65),
            version=runner_ver(obs2),
            observation_seq=obs2.seq,
            requires_approval=True,
            approval_token="one_shot_tok",  # REUSED!
        )
        out2 = executor.commit(req2, obs2)
        self.assertFalse(out2.ok)
        self.assertEqual(out2.stage, ActionStage.ABORTED)
        self.assertEqual(out2.reason, "approval_token_reused")
        self.assertNotIn("one_shot_tok", out2.reason)
        self.assertEqual(len(dispatched), 1)

    def test_cancel_while_waiting_for_refresh_zero_old_clicks(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("task_1", 1, "hwnd_pilot")
        dispatched: List[LocalActionRequest] = []

        def slow_no_refresh_dispatch(req: LocalActionRequest) -> Tuple[bool, str]:
            dispatched.append(req)
            return True, ""

        executor = LocalStepExecutor(hub, slow_no_refresh_dispatch)
        runner = LocalStepRunner(hub, executor)
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="task_1",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ocr_lines=_make_ocr("ABCD"),
        )

        def _barge_in() -> None:
            time.sleep(0.025)
            runner.cancel_and_freeze("task_1", 1, "停一下，别打开预览")

        th = threading.Thread(target=_barge_in)
        th.start()
        res = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[
                StepSpec("refresh_list", "刷新", wait_timeout_ms=2000.0),
                StepSpec("select_draft", "草稿 C", wait_timeout_ms=2000.0),
                StepSpec("open_preview", "打开预览", wait_timeout_ms=2000.0),
            ],
            initial_obs=init_obs,
        )
        th.join(timeout=2.0)
        self.assertEqual(res.status, "cancelled")
        self.assertEqual(len(dispatched), 1)  # Only refresh had already committed before user spoke
        self.assertEqual(res.already_committed_count, 1)
        self.assertEqual(res.post_cancel_submissions, 0)
        self.assertIsNotNone(res.cancel_to_freeze_ms)
        self.assertLess(res.cancel_to_freeze_ms or 999.0, 50.0)

    def test_cancel_after_locate_before_commit_blocks_click(self) -> None:
        _, _, runner, dispatched, _, _, init_obs = self._setup("ABCD", refreshed_init=True)
        res = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[StepSpec("select_draft", "草稿 C")],
            initial_obs=init_obs,
            before_commit_hook=lambda step, obs: runner.cancel_and_freeze("task_1", 1, "换成现在第二份，别打开"),
        )
        self.assertEqual(res.status, "cancelled")
        self.assertEqual(len(dispatched), 0)
        self.assertEqual(res.already_committed_count, 0)
        self.assertEqual(res.post_cancel_submissions, 0)
        self.assertLess(res.cancel_to_freeze_ms or 999.0, 50.0)

    def test_cancel_during_approval_blocks_click(self) -> None:
        hub, executor, _, dispatched, _, _, init_obs = self._setup("ABCD", refreshed_init=True)
        runner_box: List[LocalStepRunner] = []

        def approving_with_barge_in(step, obs, ver) -> Tuple[bool, str]:
            runner_box[0].cancel_and_freeze("task_1", 1, "别打开预览")
            return True, "tok_late"

        runner = LocalStepRunner(hub, executor, approval_requester=approving_with_barge_in)
        runner_box.append(runner)
        res = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[StepSpec("open_preview", "打开预览", requires_approval=True)],
            initial_obs=init_obs,
        )
        self.assertEqual(res.status, "cancelled")
        self.assertEqual(len(dispatched), 0)
        self.assertEqual(res.post_cancel_submissions, 0)

    def test_focus_loss_and_obs_superseded_abort_cleanly(self) -> None:
        hub, _, runner, dispatched, focus_ok, _, init_obs = self._setup("ABCD", refreshed_init=True)
        focus_ok[0] = False
        r_focus = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[StepSpec("select_draft", "草稿 C")],
            initial_obs=init_obs,
        )
        self.assertEqual(r_focus.status, "aborted")
        self.assertIn("focus_lost", r_focus.reason)
        self.assertEqual(len(dispatched), 0)

        # Restore focus with a fresh observation (previous obs may still be unread)
        obs_fresh = hub.publish(
            window_id="hwnd_pilot",
            task_id="task_1",
            revision=1,
            frame_id="f_fresh",
            img_w=960,
            img_h=540,
            ocr_lines=_make_ocr("ABCD", refreshed=True),
        )
        focus_ok[0] = True
        r_sup = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[StepSpec("select_draft", "草稿 C")],
            initial_obs=obs_fresh,
            before_commit_hook=lambda step, obs: hub.publish(
                window_id="hwnd_pilot",
                task_id="task_1",
                revision=1,
                frame_id="f_reshuffled",
                img_w=960,
                img_h=540,
                ocr_lines=_make_ocr("DCBA", refreshed=True),
            ),
        )
        self.assertEqual(r_sup.status, "aborted")
        self.assertIn("observation_changed_before_commit", r_sup.reason)
        self.assertEqual(len(dispatched), 0)

    def test_disallowed_steps_and_overlong_chains_rejected(self) -> None:
        _, _, runner, dispatched, _, _, init_obs = self._setup()
        r1 = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[StepSpec("delete_file", "删除")],
            initial_obs=init_obs,
        )
        self.assertEqual(r1.status, "failed")
        self.assertIn("disallowed_step", r1.reason)

        r2 = runner.run_chain(
            task_id="task_1",
            revision=1,
            window_id="hwnd_pilot",
            steps=[StepSpec("refresh_list", "刷新")] * 4,
            initial_obs=init_obs,
        )
        self.assertEqual(r2.status, "failed")
        self.assertIn("too_many_steps", r2.reason)
        self.assertEqual(len(dispatched), 0)


def runner_ver(obs):
    from live_pilot.protocol import TaskVersion
    return TaskVersion(task_id=obs.task_id, revision=obs.revision, window_id=obs.window_id, observation_id=obs.frame_id)


if __name__ == "__main__":
    unittest.main()
