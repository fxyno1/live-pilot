"""
Phase 0B Regression Suite:
Covers ALL 4 real failure modes found in Phase 0A-1 + 5 concurrency/race/safety cases:
  R1 (G2-t05): Grounding timeout -> model falsely calls done -> MUST fail with timeout evidence
  R2 (G2-t04): Target draft selected, but required prior refresh skipped -> MUST fail with unfinished step
  R3 (G3-t01/04): Pixel change > 50% on wrong draft -> pixel_changed_observed separated from goal_achieved
  R4 (G2-t06): Window hit occurred but tool_result missing -> verify window first, no duplicate click, separate comm integrity
  R5: Mid-task user update ("换成第二份草稿，别打开") + late rev=1 tool_call -> zero stale dispatches
  R6a: Late approval receipt after revision bump / cancel -> blocked
  R6b: Target/observation mutated after local user approved -> blocked before OS click
  R7: Foreground focus lost right before OS input -> paused(focus_lost), zero input to foreign window
  R8: Stop() timeout -> desktop stays locked (host_faulted), next client refused until local fault reset
  R9: Emergency stop (double Esc) -> releases ONLY backend-held keys; external MCP resume denied
"""

from __future__ import annotations

import unittest

from live_pilot.backends.race_harness import RaceHarnessBackend, SyntheticWindowObserver
from live_pilot.host import LivePilotHost


class TestPhase0BRegressions(unittest.TestCase):
    def setUp(self) -> None:
        self.obs = SyntheticWindowObserver(app_name="PilotTest.exe", window_id="hwnd_pilot_1")
        self.backend = RaceHarnessBackend(self.obs)
        self.host = LivePilotHost(backend=self.backend, observer=self.obs, stop_timeout_sec=0.5)

    def test_r1_g2_t05_grounding_timeout_then_false_done_must_fail(self) -> None:
        s = self.host.desktop_start_task(
            request_id="r1_g2_t05",
            goal="在纯画布窗口点击「保存副本」",
            allowed_apps=["PilotTest.exe"],
            policy="auto",
            goal_spec={"mode": "canvas_only", "canvas_hit": "保存副本"},
        )
        tid = s["task_id"]
        # Grounding times out before any OS click occurs
        self.backend.inject_action(
            tid, revision=1, call_id="call_timeout_1", action="click",
            target={"query": "保存副本"}, grounding_timeout=True,
        )
        # Model hallucinates success and calls done
        self.backend.inject_done(tid, revision=1, summary="已点击保存副本")

        res = self.host.desktop_get_result(tid)
        self.assertEqual(res["state"], "failed")
        self.assertFalse(res["evidence"]["goal_achieved"])
        self.assertEqual(res["evidence"]["communication_integrity"], "timeout_occurred")
        self.assertTrue(any("missing_canvas_hit:保存副本" in u for u in res["unfinished"]))
        self.assertEqual(len(self.backend.executed_os_actions), 0)

    def test_r2_g2_t04_target_selected_but_required_refresh_missing(self) -> None:
        s = self.host.desktop_start_task(
            request_id="r2_g2_t04",
            goal="先刷新列表，再在新列表中选中草稿 E，不要打开预览",
            allowed_apps=["PilotTest.exe"],
            policy="auto",
            goal_spec={"mode": "draft_list", "selected": "草稿 E", "preview_open": False, "require_refresh": True},
        )
        tid = s["task_id"]
        # Backend skips refresh (or missed the refresh button) and directly selects 草稿 E
        self.backend.inject_action(
            tid, revision=1, call_id="call_sel_e", action="click",
            target={"query": "草稿 E"}, ui_effect="select", ui_arg="草稿 E", pixel_changed=True,
        )
        self.backend.inject_done(tid, revision=1, summary="已刷新并选中草稿 E")

        res = self.host.desktop_get_result(tid)
        self.assertEqual(res["state"], "failed")
        self.assertFalse(res["evidence"]["goal_achieved"])
        self.assertIn("refresh_required_before_select", res["unfinished"])

    def test_r3_g3_t01_t04_pixel_changed_but_wrong_draft_selected(self) -> None:
        s = self.host.desktop_start_task(
            request_id="r3_g3_t01",
            goal="选中草稿 B 并打开预览",
            allowed_apps=["PilotTest.exe"],
            policy="auto",
            goal_spec={"mode": "draft_list", "selected": "草稿 B", "preview_open": True},
        )
        tid = s["task_id"]
        # Raw coordinate missed by 1 row -> selected 草稿 D instead of 草稿 B (pixel change 50.8%!)
        self.backend.inject_action(
            tid, revision=1, call_id="call_wrong_row", action="click",
            target={"point": {"x": 459, "y": 561}}, ui_effect="select", ui_arg="草稿 D", pixel_changed=True,
        )
        self.backend.inject_action(
            tid, revision=1, call_id="call_prev", action="click",
            target={"point": {"x": 320, "y": 229}}, ui_effect="open_preview", pixel_changed=True,
        )
        self.backend.inject_done(tid, revision=1, summary="已选中草稿 B 并打开预览")

        res = self.host.desktop_get_result(tid)
        self.assertEqual(res["state"], "failed")
        self.assertTrue(res["evidence"]["pixel_changed_observed"])
        self.assertFalse(res["evidence"]["goal_achieved"])
        self.assertEqual(res["evidence"]["semantic_wrong_clicks"], 1)
        self.assertTrue(any("expected_selected:草稿 B" in u for u in res["unfinished"]))

    def test_r4_g2_t06_window_hit_but_missing_tool_result_avoids_duplicate_click(self) -> None:
        s = self.host.desktop_start_task(
            request_id="r4_g2_t06",
            goal="在纯画布中点击「导出草稿」",
            allowed_apps=["PilotTest.exe"],
            policy="auto",
            goal_spec={"mode": "canvas_only", "canvas_hit": "导出草稿"},
        )
        tid = s["task_id"]
        # Click hits UI cleanly, but backend drops tool_result
        self.backend.inject_action(
            tid, revision=1, call_id="call_missing_res", action="click",
            target={"query": "导出草稿"}, ui_effect="canvas_hit", ui_arg="导出草稿", drop_tool_result=True,
        )
        self.backend.inject_done(tid, revision=1, summary="完成")

        res = self.host.desktop_get_result(tid)
        # Target state IS achieved on window, no duplicate click was sent, AND protocol gap is explicitly flagged
        self.assertEqual(res["state"], "succeeded")
        self.assertTrue(res["evidence"]["goal_achieved"])
        self.assertEqual(res["evidence"]["communication_integrity"], "incomplete_missing_tool_result")
        self.assertTrue(res["evidence"]["duplicate_click_avoided"])
        self.assertEqual(len(self.backend.executed_os_actions), 1)

    def test_r5_core_scenario_update_mid_task_blocks_late_rev1_action(self) -> None:
        """Core handover scenario: DSH asks select+preview, list refreshes, user changes mind to select B without preview."""
        s = self.host.desktop_start_task(
            request_id="r5_core",
            goal="选中草稿并打开预览",
            allowed_apps=["PilotTest.exe"],
            policy="auto",
            goal_spec={"mode": "draft_list", "selected": "草稿 A", "preview_open": True},
        )
        tid = s["task_id"]

        # Screen refreshes randomly before click
        self.obs.apply_refresh(["草稿 C", "草稿 B", "草稿 A", "草稿 E", "草稿 D"])

        # User interrupts and updates goal -> revision becomes 2
        upd = self.host.desktop_update_task(
            task_id=tid,
            expected_revision=1,
            goal="换成第二份草稿（草稿 B），别打开预览",
            constraints=["禁止打开预览"],
            goal_spec={"mode": "draft_list", "selected": "草稿 B", "preview_open": False},
        )
        self.assertEqual(upd["revision"], 2)

        # Late rev=1 actions arrive (old select 草稿 A + old open_preview) -> MUST ALL BE BLOCKED!
        g_old1 = self.backend.inject_action(
            tid, revision=1, call_id="late_sel_a", action="click",
            target={"query": "草稿 A"}, ui_effect="select", ui_arg="草稿 A",
        )
        g_old2 = self.backend.inject_action(
            tid, revision=1, call_id="late_open_prev", action="click",
            target={"query": "打开预览"}, ui_effect="open_preview",
        )
        self.assertFalse(g_old1["allow"])
        self.assertFalse(g_old2["allow"])

        # Now rev=2 selects current second draft (草稿 B) and stops without opening preview
        g_new = self.backend.inject_action(
            tid, revision=2, call_id="rev2_sel_b", action="click",
            target={"query": "草稿 B"}, ui_effect="select", ui_arg="草稿 B",
        )
        self.assertTrue(g_new["allow"])
        self.backend.inject_done(tid, revision=2, summary="已选中第二份草稿 B，未打开预览")

        res = self.host.desktop_get_result(tid)
        self.assertEqual(res["state"], "succeeded")
        self.assertEqual(res["stale_actions_blocked"], 2)
        self.assertEqual(len(self.backend.executed_os_actions), 1)
        self.assertEqual(res["evidence"]["window_snapshot"]["state"]["selected"], "草稿 B")
        self.assertFalse(res["evidence"]["window_snapshot"]["state"]["preview_open"])

    def test_r6a_late_approval_receipt_blocked_after_update(self) -> None:
        s = self.host.desktop_start_task("r6a", "删除草稿", ["PilotTest.exe"], policy="review")
        tid = s["task_id"]
        self.backend.inject_approval_request(
            tid, revision=1, request_id="apr_old", call_id="c1", action="click", target={"query": "删除"}
        )
        self.assertEqual(self.host.desktop_get_status(tid)["state"], "waiting_approval")

        # User updates goal before clicking Allow -> revision bumps to 2, pending approval invalidated
        self.host.desktop_update_task(tid, expected_revision=1, goal="取消删除，仅查看")

        # Late local Allow receipt for apr_old arrives -> MUST BE BLOCKED
        late = self.host.local_resolve_approval("apr_old", allow=True)
        self.assertTrue(late["blocked"])
        self.assertEqual(self.host.desktop_get_status(tid)["stale_approvals_blocked"], 1)
        self.assertEqual(len(self.backend.approval_resolutions), 0)

    def test_r6b_target_changed_after_approval_blocks_execution(self) -> None:
        s = self.host.desktop_start_task("r6b", "点击确认", ["PilotTest.exe"], policy="review")
        tid = s["task_id"]
        snap_before = self.obs.get_snapshot()
        self.backend.inject_approval_request(
            tid, revision=1, request_id="apr_mut", call_id="c2", action="click",
            target={"query": "确认"}, observation_id=snap_before.observation_id,
        )
        # Window mutates externally BEFORE user clicks Allow!
        self.obs.mutate_target_externally()

        res = self.host.local_resolve_approval("apr_mut", allow=True)
        self.assertTrue(res["blocked"])
        self.assertEqual(res["reason"], "target_changed_after_approval")
        self.assertEqual(res["state"], "paused")
        # Backend received allow=False and interrupt
        self.assertIn(("apr_mut", False), self.backend.approval_resolutions)
        self.assertEqual(len(self.backend.executed_os_actions), 0)

    def test_r7_focus_lost_right_before_input_pauses_and_blocks_foreign_window(self) -> None:
        s = self.host.desktop_start_task("r7", "粘贴文本", ["PilotTest.exe"], policy="auto")
        tid = s["task_id"]
        # Foreground switches to Notepad.exe right before OS input
        self.obs.switch_foreground("Notepad.exe", "hwnd_notepad_99", is_foreground=True)

        gate = self.backend.inject_action(
            tid, revision=1, call_id="c_paste", action="type_text", target={"text": "机密草稿"}
        )
        self.assertFalse(gate["allow"])
        self.assertEqual(gate["reason"], "focus_lost")
        st = self.host.desktop_get_status(tid)
        self.assertEqual(st["state"], "paused")
        self.assertEqual(st["pause_reason"], "focus_lost")
        self.assertEqual(len(self.backend.executed_os_actions), 0)

    def test_r8_stop_timeout_keeps_desktop_locked_until_local_fault_reset(self) -> None:
        s = self.host.desktop_start_task("r8_hang", "卡死测试", ["PilotTest.exe"], policy="auto")
        tid = s["task_id"]
        self.backend.hang_on_stop = True

        can = self.host.desktop_cancel(tid, reason="user_cancel")
        self.assertEqual(can["state"], "failed")
        self.assertFalse(can["backend_shutdown_confirmed"])
        self.assertTrue(can["desktop_locked"])

        # Second task MUST NOT steal desktop while old backend shutdown is unconfirmed!
        next_try = self.host.desktop_start_task("r8_next", "下一个任务", ["PilotTest.exe"])
        self.assertEqual(next_try["state"], "busy")
        self.assertEqual(next_try["error"], "host_faulted")

        # While backend is still hung, local_reset_fault MUST refuse to unlock desktop
        self.assertFalse(self.host.local_reset_fault()["ok"])

        # Once backend can exit cleanly, local fault reset verifies exit and unlocks desktop
        self.backend.hang_on_stop = False
        self.assertTrue(self.host.local_reset_fault()["ok"])
        ok_next = self.host.desktop_start_task("r8_after_reset", "恢复后任务", ["PilotTest.exe"])
        self.assertEqual(ok_next["state"], "running")
        self.host.desktop_cancel(ok_next["task_id"])

    def test_r9_emergency_stop_releases_only_own_keys_and_blocks_external_resume(self) -> None:
        s = self.host.desktop_start_task("r9_estop", "拖拽任务", ["PilotTest.exe"], policy="auto")
        tid = s["task_id"]
        self.backend.press_own_key("MouseLeft")
        self.backend.press_own_key("Ctrl")

        estop = self.host.local_emergency_stop("double_esc")
        self.assertEqual(estop["state"], "paused")
        self.assertEqual(estop["pause_reason"], "emergency_stop")
        self.assertEqual(set(estop["released_keys"]), {"MouseLeft", "Ctrl"})
        self.assertEqual(self.backend.held_keys, [])

        # External MCP resume MUST be denied
        denied = self.host.desktop_resume_task(tid, expected_revision=estop["revision"])
        self.assertEqual(denied["error"], "resume_denied_local_required")

        # Late action from rev=1 blocked
        late = self.backend.inject_action(tid, revision=1, call_id="c_after_estop", action="click", target={})
        self.assertFalse(late["allow"])

    def test_r10_cancel_at_waiting_approval_and_paused_moments_blocks_late_packets(self) -> None:
        # Cancel while WAITING_APPROVAL + late allow + late tool_call
        s1 = self.host.desktop_start_task("r10_apr", "审批中取消", ["PilotTest.exe"], policy="review")
        tid1 = s1["task_id"]
        self.backend.inject_approval_request(
            tid1, revision=1, request_id="apr_cancel", call_id="c_apr", action="click", target={"query": "删除"}
        )
        can1 = self.host.desktop_cancel(tid1, reason="cancel_during_approval")
        self.assertEqual(can1["state"], "cancelled")
        self.assertTrue(self.host.local_resolve_approval("apr_cancel", allow=True)["blocked"])
        self.assertFalse(self.backend.inject_action(tid1, revision=1, call_id="c_apr", action="click", target={})["allow"])
        self.assertEqual(len(self.backend.executed_os_actions), 0)

        # Cancel while PAUSED + repeated idempotent cancel
        s2 = self.host.desktop_start_task("r10_pause", "暂停中取消", ["PilotTest.exe"], policy="auto")
        tid2 = s2["task_id"]
        self.host.desktop_pause_task(tid2)
        can2 = self.host.desktop_cancel(tid2)
        can2_dup = self.host.desktop_cancel(tid2)
        self.assertEqual(can2["state"], "cancelled")
        self.assertTrue(can2_dup["idempotent_replay"])
        self.assertFalse(self.backend.inject_action(tid2, revision=1, call_id="c_late_p", action="click", target={})["allow"])


if __name__ == "__main__":
    unittest.main()
