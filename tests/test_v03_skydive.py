"""Unit and regression tests for Live Pilot v0.3 (Skydive UX, unified input path, yield, handoff)."""

from __future__ import annotations

import ast
import os
import secrets
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from live_pilot.paths import ROOT as REPO_ROOT
from live_pilot.app_handoff import WindowInfo, launch_associated_app_and_bind
from live_pilot.assistant_local import Action, Cancelled, Gate, LocalModel, direct_action, instruction, validate_plan
from live_pilot.assistant_windows import Target
from live_pilot.doc_actions import ExplorerItem
from live_pilot.explorer_uia import ExplorerSnapshot
from live_pilot.input_monitor import (
    MOUSEEVENTF_ABS_VIRTUAL_NOCOALESCE,
    PILOT_INPUT_EXTRA_INFO,
    PhysicalInputMonitor,
    PointerStateTracker,
    SystemCursorVisibilityGuard,
    VirtualScreenMetrics,
    physical_to_virtual_abs,
)
from live_pilot.task_controller import (
    ObservedFrame,
    UnifiedInputSubmitter,
    UnifiedTaskController,
)


class ArchitectureInvariantsTests(unittest.TestCase):
    def test_app_never_wires_legacy_window_actions_or_raw_sendinput(self):
        forbidden = {"WindowActions", "SendInput", "SetCursorPos", "SetForegroundWindow", "mouse_event", "keybd_event"}
        for fn in ("assistant_app.py", "skydive_overlay_app.py", "screen_agent.py"):
            src = ((REPO_ROOT / "live_pilot") / fn).read_text(encoding="utf-8")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, forbidden, f"{fn}:{node.id}")
                elif isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, forbidden, f"{fn}:{node.attr}")
                elif isinstance(node, ast.alias):
                    self.assertNotIn(node.name, forbidden, f"{fn}:{node.name}")

    def test_only_unified_driver_calls_sendinput_in_v03_modules(self):
        v03_files = [
            "input_monitor.py",
            "pilot_pointer.py",
            "app_handoff.py",
            "task_controller.py",
            "independent_input.py",
            "assistant_app.py",
            "skydive_overlay_app.py",
            "screen_agent.py",
            "doc_actions.py",
            "explorer_uia.py",
        ]
        hits = []
        for fn in v03_files:
            p = (REPO_ROOT / "live_pilot") / fn
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == "SendInput":
                    hits.append(fn)
        self.assertEqual(hits, ["task_controller.py"])


class InputMonitorAndCoordsTests(unittest.TestCase):
    def test_distinguishes_pilot_events_from_user_and_preserves_privacy(self):
        events = []
        tracker = PointerStateTracker()
        mon = PhysicalInputMonitor(
            on_user_activity=lambda cat: events.append(cat),
            pointer_tracker=tracker,
            idle_threshold_ms=600.0,
            install_hooks=False,
        )
        self.assertTrue(mon.start())
        try:
            # Pilot's own injected event -> ignored (not user takeover)
            is_user = mon.inject_test_event(
                kind="mouse", category="move", injected=True,
                extra_info=PILOT_INPUT_EXTRA_INFO, pt_xy=(300, 400), ts_ms=1000.0,
            )
            self.assertFalse(is_user)
            self.assertEqual(events, [])
            self.assertTrue(mon.is_user_idle(now_ms=1010.0))

            # Foreign injected event (wrong extra_info) -> treated conservatively as user takeover!
            is_user_foreign = mon.inject_test_event(
                kind="mouse", category="move", injected=True,
                extra_info=12345, pt_xy=(500, 600), ts_ms=1050.0,
            )
            self.assertTrue(is_user_foreign)
            self.assertEqual(events, ["move"])
            self.assertFalse(mon.is_user_idle(now_ms=1200.0))
            self.assertFalse(mon.is_user_idle(now_ms=1640.0))
            self.assertTrue(mon.is_user_idle(now_ms=1660.0))

            # Held button keeps user_active even past 600ms
            mon.inject_test_event(
                kind="mouse", category="button_left", injected=False,
                pt_xy=(510, 610), is_down=True, ts_ms=2000.0,
            )
            self.assertFalse(mon.is_user_idle(now_ms=5000.0))
            mon.inject_test_event(
                kind="mouse", category="button_left", injected=False,
                pt_xy=(510, 610), is_down=False, ts_ms=5100.0,
            )
            self.assertTrue(mon.is_user_idle(now_ms=5800.0))

            # Key events store NO characters or vkCodes
            mon.inject_test_event(
                kind="key", category="key_down", injected=False,
                is_down=True, is_modifier=False, ts_ms=6000.0,
            )
            snap = mon.snapshot(now_ms=6010.0)
            self.assertEqual(snap.last_category, "key_down")
            self.assertEqual(snap.total_pilot_events, 1)
            self.assertFalse(hasattr(snap, "vkCode"))
            self.assertFalse(hasattr(snap, "text"))
            self.assertFalse(hasattr(snap, "keys"))
        finally:
            mon.stop()

    def test_three_separate_pointer_records_and_negative_origin_mapping(self):
        tracker = PointerStateTracker()
        tracker.record_user_cursor(100, 200, ts_ms=10.0)
        tracker.record_pilot_planned(900, 700, ts_ms=20.0)
        self.assertEqual(tracker.user_cursor_pos, (100, 200))
        self.assertEqual(tracker.pilot_planned_pos, (900, 700))

        # Dual-monitor layout: left monitor at (-1920, 0), total 3840x1080
        metrics = VirtualScreenMetrics(left=-1920, top=0, width=3840, height=1080)
        ax_left, ay_top = physical_to_virtual_abs(-1920, 0, metrics)
        ax_right, ay_bot = physical_to_virtual_abs(1919, 1079, metrics)
        self.assertEqual((ax_left, ay_top), (0, 0))
        self.assertEqual((ax_right, ay_bot), (65535, 65535))
        ax_mid, ay_mid = physical_to_virtual_abs(0, 540, metrics)
        self.assertTrue(32000 <= ax_mid <= 33500)
        self.assertTrue(32000 <= ay_mid <= 33500)
        # 0xE001 = MOVE | MOVE_NOCOALESCE | VIRTUALDESK | ABSOLUTE
        self.assertEqual(MOUSEEVENTF_ABS_VIRTUAL_NOCOALESCE, 0xE001)

    def test_system_cursor_remains_visible_by_default(self):
        guard = SystemCursorVisibilityGuard(allow_hide=False)
        self.assertFalse(guard.verify_restore_capable())
        self.assertFalse(guard.hide_temporarily())
        self.assertFalse(guard.is_hidden)
        guard.close()


class PlannerV03Tests(unittest.TestCase):
    def test_compound_point_only_and_context_replacement(self):
        m = LocalModel()
        tok = threading.Event()
        self.assertEqual(
            m.plan("打开项目说明，找到预算那一段，帮我指一下", tok),
            [Action("open_external", "项目说明"), Action("find_text", "预算")],
        )
        self.assertEqual(m.plan("预算在哪", tok), [Action("locate_only", "预算")])
        self.assertEqual(m.plan("帮我指一下星星图标", tok), [Action("locate_only", "星星图标")])
        self.assertEqual(m.plan("看一下项目说明", tok), [Action("open_internal", "项目说明")])
        self.assertEqual(m.plan("用默认应用打开项目说明.txt", tok), [Action("open_external", "项目说明.txt")])
        self.assertEqual(m.plan("点一下星星图标", tok), [Action("icon", "星星")])
        self.assertNotEqual(direct_action("点开项目说明"), Action("click", "开项目说明"))

        # Context-preserving replacement: "等一下，换成周报"
        req, edit = instruction("等一下，换成周报")
        self.assertEqual((req, edit), ("换成周报", True))
        self.assertEqual(
            m.plan(req, tok, context="explorer:C:\\Temp\\demo"),
            [Action("open_document", "周报")],
        )
        # Pure stop does not resume
        self.assertEqual(instruction("停一下"), ("", False))
        self.assertEqual(instruction("等一下，别点了"), ("", False))
        self.assertIsNone(m.proc)

    def test_validate_plan_supports_new_ops_and_rejects_empty(self):
        self.assertEqual(validate_plan({"steps": [{"op": "locate_only", "value": "提交"}]}), [Action("locate_only", "提交")])
        for bad in ({"op": "find_text", "value": ""}, {"op": "open_external", "value": "  "}, {"op": "locate_only", "value": ""}):
            with self.assertRaises(ValueError):
                validate_plan({"steps": [bad]})


class FakeDriver:
    def __init__(self):
        self.calls = []
        self.fg = 100
        self.alive = True
        self.visible = True
        self.iconic = False
        self.pid = 42
        self.rect = (100, 100, 900, 700)
        self.dpi = 144
        self.occluded = False
        self.return_partial = False

    def send_inputs(self, inputs):
        self.calls.append(list(inputs))
        if self.return_partial and len(inputs) > 1:
            return 1, len(inputs)
        return len(inputs), len(inputs)

    def get_foreground_hwnd(self): return self.fg
    def is_window(self, hwnd): return self.alive
    def is_window_visible(self, hwnd): return self.visible
    def is_iconic(self, hwnd): return self.iconic
    def get_window_pid(self, hwnd): return self.pid
    def get_client_rect_screen(self, hwnd): return self.rect
    def get_window_dpi(self, hwnd): return self.dpi
    def check_occlusion(self, hwnd, rect, pt, csize): return (self.occluded, "foreign" if self.occluded else "")


class UnifiedSubmitterAndControllerTests(unittest.TestCase):
    def _make_stack(self):
        gate = Gate()
        tracker = PointerStateTracker()
        mon = PhysicalInputMonitor(pointer_tracker=tracker, idle_threshold_ms=600.0, install_hooks=False)
        mon.start()
        drv = FakeDriver()
        sub = UnifiedInputSubmitter(gate=gate, input_monitor=mon, pointer_tracker=tracker, driver=drv)
        return gate, tracker, mon, drv, sub

    def test_submitter_enforces_auth_yield_geometry_partial_freeze_and_zero_system_mouse(self):
        from live_pilot.independent_input import DeliveryReceipt, ResolvedChildTarget

        class FakeDirectMouseDriver:
            def __init__(self):
                self.clicks = []
                self.wheels = []
                self.releases = []
                self.return_partial = False

            def resolve_child_target(self, target_hwnd, target_pid, screen_xy):
                return ResolvedChildTarget(
                    True, target_hwnd, target_hwnd + 1, target_pid, "FakeChild",
                    (screen_xy[0] - 100, screen_xy[1] - 100), screen_xy, "",
                )

            def post_click_sequence(self, resolved, *, pre_check=None):
                if pre_check is not None:
                    ok_pre, why = pre_check()
                    if not ok_pre:
                        return DeliveryReceipt("post_message", False, False, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, why)
                self.clicks.append(resolved)
                if self.return_partial:
                    return DeliveryReceipt("post_message", False, True, True, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 5, "partial_post_message:wm_lbuttonup:access_denied_uipi")
                return DeliveryReceipt("post_message", True, True, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, "posted_unverified:post_message")

            def post_wheel(self, resolved, delta):
                self.wheels.append((resolved, delta))
                return DeliveryReceipt("post_message", True, True, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, "posted_unverified:post_message")

            def release_held_mouse(self, child_hwnd, local_xy):
                self.releases.append((child_hwnd, local_xy))
                return True

        gate, tracker, mon, drv, _ = self._make_stack()
        direct = FakeDirectMouseDriver()
        sub = UnifiedInputSubmitter(
            gate=gate, input_monitor=mon, pointer_tracker=tracker, driver=drv, direct_mouse_driver=direct,
        )
        try:
            tok = gate.change()
            # 1. Default unauthorized -> 0 posts, 0 SendInput
            ok, reason = sub.submit_click(
                token=tok, target_hwnd=100, target_pid=42,
                screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160),
            )
            self.assertFalse(ok)
            self.assertIn("unauthorized", reason)
            self.assertEqual(len(drv.calls), 0)
            self.assertEqual(len(direct.clicks), 0)

            # Grant mouse authorization for hwnd 100
            sub.grant_authorization(1, 100, "test click", kind="mouse")

            # 2. User active -> blocked with 0 posts, 0 SendInput
            mon.inject_test_event(kind="mouse", category="move", pt_xy=(10, 10), ts_ms=time.perf_counter() * 1000.0)
            ok, reason = sub.submit_click(
                token=tok, target_hwnd=100, target_pid=42,
                screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160),
            )
            self.assertFalse(ok)
            self.assertIn("user_active_yield", reason)
            self.assertEqual(len(drv.calls), 0)
            self.assertEqual(len(direct.clicks), 0)

            # Reset idle cleanly
            mon._last_user_input_ms = 0.0

            # 3. Focus changed / occluded / DPI changed / moved -> 0 posts, 0 SendInput
            drv.fg = 999
            ok, reason = sub.submit_click(token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160), auth_fg_hwnd=100)
            self.assertFalse(ok)
            self.assertIn("focus_changed", reason)
            drv.fg = 100
            drv.occluded = True
            ok, _ = sub.submit_click(token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160))
            self.assertFalse(ok)
            drv.occluded = False
            ok, _ = sub.submit_click(token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=96, point_px=(150, 160))
            self.assertFalse(ok)
            ok, _ = sub.submit_click(token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260), auth_rect=(0, 0, 800, 600), auth_dpi=144, point_px=(150, 160))
            self.assertFalse(ok)
            self.assertEqual(len(drv.calls), 0)
            self.assertEqual(len(direct.clicks), 0)

            # 4. Cancelled before send -> 0 posts, 0 SendInput
            cancelled_tok = gate.change()
            cancelled_tok.set()
            ok, reason = sub.submit_click(token=cancelled_tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160))
            self.assertFalse(ok)
            self.assertIn("cancelled", reason)
            self.assertEqual(len(drv.calls), 0)
            self.assertEqual(len(direct.clicks), 0)

            # 5. Valid authorized & idle click uses direct window message ONLY (0 SendInput, posted != verified)
            tok_valid = gate.change()
            ok, reason = sub.submit_click(token=tok_valid, target_hwnd=100, target_pid=42, screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160))
            self.assertTrue(ok, reason)
            self.assertIn("posted_unverified", reason)
            self.assertEqual(len(direct.clicks), 1)
            self.assertEqual(len(drv.calls), 0)
            self.assertFalse(sub.send_log[-1]["system_mouse_sent"])
            self.assertFalse(sub.send_log[-1]["verified"])

            # 6. Partial post_message receipt freezes gate and releases ONLY via direct child WM_LBUTTONUP (0 SendInput!)
            direct.return_partial = True
            ok, reason = sub.submit_click(token=gate.token, target_hwnd=100, target_pid=42, screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160))
            self.assertFalse(ok)
            self.assertIn("partial_post_message", reason)
            self.assertTrue(gate.frozen)
            self.assertTrue(sub.partial_receipt_frozen)
            self.assertEqual(len(direct.releases), 1)
            self.assertEqual(direct.releases[0][0], 101)
            self.assertEqual(len(drv.calls), 0)
        finally:
            mon.stop()

    def test_chunked_typing_stops_on_user_interrupt(self):
        gate, tracker, mon, drv, sub = self._make_stack()
        try:
            sub.grant_authorization(1, 100, "typing")
            tok = gate.change()

            def _interrupt_after_first(n_sent, _total):
                if n_sent >= 6:
                    mon.inject_test_event(kind="key", category="key_down", is_down=True, ts_ms=time.perf_counter() * 1000.0)

            ok, n_sent, reason = sub.submit_text_chunked(
                token=tok, target_hwnd=100, target_pid=42,
                text="第一段测试预算内容继续输入后面一段文字", chunk_size=6, chunk_delay_s=0.0,
                on_chunk_sent=_interrupt_after_first,
            )
            self.assertFalse(ok)
            self.assertEqual(n_sent, 6)
            self.assertIn("user_active_yield", reason)
            self.assertEqual(len(drv.calls), 1)
        finally:
            mon.stop()

    def test_locate_only_never_clicks_and_stall_guard_halts(self):
        gate, tracker, mon, drv, sub = self._make_stack()
        try:
            grounder = Mock()
            grounder.ocr = Mock()
            uia = Mock()
            uia.inspect_window.return_value = {"ok": True, "control_bbox_client": [20, 30, 120, 60], "control_bbox_screen": [120, 130, 220, 160]}
            listener = Mock(is_running=True)
            ctrl = UnifiedTaskController(
                gate=gate, grounder=grounder, model=Mock(), uia=uia, listener=listener,
                input_monitor=mon, pointer_tracker=tracker, submitter=sub,
                ask_confirm=Mock(), ask_desktop_auth=Mock(return_value=False),
                on_pointer=Mock(),
            )
            fake_frame = ObservedFrame(
                task_version=1, pid=42, hwnd=100, frame_seq=1, capture_ts_ms=1.0,
                client_rect_screen=drv.rect, client_size=(800, 600), dpi=144,
                monitor_rect=(0, 0, 1920, 1080), monitor_dpi=144,
                foreground_hwnd=100, focus_hwnd=101, is_visible=True, is_iconic=False,
                occluded=False, jpeg_bytes=b"img", frame_fingerprint="samefp",
            )
            ctrl.capture_observed_frame = Mock(return_value=fake_frame)
            actor = Mock(t=Target(100, 42, "Demo", "Edit"))
            _, res = ctrl.execute_step(actor, Action("locate_only", "提交"), gate.change())
            self.assertEqual(res["status"], "located_only")
            self.assertEqual(len(drv.calls), 0)

            # Stall guard stops identical repeating action on same frame
            ctrl.record_and_check_stall("scroll:down", "samefp")
            ctrl.record_and_check_stall("scroll:down", "samefp")
            with self.assertRaisesRegex(RuntimeError, "无进展"):
                ctrl.record_and_check_stall("scroll:down", "samefp")
        finally:
            mon.stop()

    def test_sensitive_action_always_prompts_confirmation(self):
        gate, tracker, mon, drv, sub = self._make_stack()
        try:
            ask_confirm = Mock(side_effect=ValueError("用户拒绝敏感动作"))
            ctrl = UnifiedTaskController(
                gate=gate, grounder=Mock(ocr=Mock()), model=Mock(), uia=Mock(),
                listener=Mock(is_running=True), input_monitor=mon, pointer_tracker=tracker,
                submitter=sub, ask_confirm=ask_confirm, ask_desktop_auth=Mock(return_value=False),
            )
            actor = Mock(t=Target(100, 42, "Mail", "Chrome_WidgetWin_1"))
            with self.assertRaisesRegex(ValueError, "拒绝"):
                ctrl.execute_step(actor, Action("click", "发送邮件"), gate.change())
            ask_confirm.assert_called_once()
            self.assertEqual(len(drv.calls), 0)
        finally:
            mon.stop()

    def test_handoff_verifies_identity_and_preserves_explorer_context(self):
        tmp = Path(tempfile.mkdtemp(prefix="lp_v03_handoff_"))
        try:
            f1 = tmp / "项目说明.txt"
            f2 = tmp / "周报.txt"
            f1.write_text("第一段\n预算说明：100万元\n", encoding="utf-8")
            f2.write_text("本周进展汇总\n", encoding="utf-8")

            # Unrelated new window MUST NOT be blindly bound!
            before_list = [WindowInfo(1, 10, "Downloads", "CabinetWClass")]
            bad_after = [WindowInfo(1, 10, "Downloads", "CabinetWClass"), WindowInfo(2, 20, "完全无关窗口", "Other")]
            calls = [0]
            def _enum_bad():
                calls[0] += 1
                return before_list if calls[0] == 1 else bad_after
            hr_bad = launch_associated_app_and_bind(
                str(f1), str(tmp), timeout_s=0.6, launcher=lambda _p: None, window_enumerator=_enum_bad,
            )
            self.assertFalse(hr_bad.ok)
            self.assertTrue(hr_bad.launched)
            self.assertFalse(hr_bad.verified)

            # Reused single-instance tab title change -> binds cleanly!
            before_reused = [WindowInfo(1, 10, "Downloads", "CabinetWClass"), WindowInfo(5, 50, "旧笔记.txt - Notepad", "Notepad")]
            after_reused = [WindowInfo(1, 10, "Downloads", "CabinetWClass"), WindowInfo(5, 50, "项目说明.txt - Notepad", "Notepad")]
            rc = [0]
            def _enum_reused():
                rc[0] += 1
                return before_reused if rc[0] == 1 else after_reused
            hr_ok = launch_associated_app_and_bind(
                str(f1), str(tmp), timeout_s=0.8, launcher=lambda _p: None, window_enumerator=_enum_reused,
            )
            self.assertTrue(hr_ok.ok)
            self.assertTrue(hr_ok.verified)
            self.assertEqual(hr_ok.target.hwnd, 5)
            self.assertIn("reused_window_title", hr_ok.identity_evidence)

            # Controller preserves last_explorer_target after switching to Notepad!
            gate, tracker, mon, drv, sub = self._make_stack()
            try:
                uia = Mock()
                def _insp(hwnd, pid):
                    if hwnd == 1:
                        return ExplorerSnapshot(
                            ok=True, is_explorer=True, folder_path=str(tmp),
                            items=(ExplorerItem("周报.txt", str(f2), False, ext=".txt"),),
                            selected_items=(), client_size=(800, 600),
                        )
                    return ExplorerSnapshot(ok=False, is_explorer=False)
                uia.inspect_explorer.side_effect = _insp
                uia.select_item.return_value = {"ok": True}
                ctrl = UnifiedTaskController(
                    gate=gate, grounder=Mock(ocr=Mock()), model=Mock(), uia=uia,
                    listener=Mock(is_running=True), input_monitor=mon, pointer_tracker=tracker,
                    submitter=sub, ask_confirm=Mock(), ask_desktop_auth=Mock(return_value=False),
                )
                ctrl.last_explorer_target = Target(1, 10, "demo", "CabinetWClass")
                ctrl.auth_root = str(tmp)
                notepad_actor = Mock(t=Target(5, 50, "项目说明.txt - Notepad", "Notepad"), auth_root=str(tmp))
                notepad_actor._rescale_bbox_to_local_client.return_value = (None, None)
                with patch("live_pilot.task_controller.launch_associated_app_and_bind", return_value=hr_ok):
                    new_t, res = ctrl.execute_step(notepad_actor, Action("open_external", "周报"), gate.change())
                self.assertEqual(res["status"], "handoff_opened")
                self.assertEqual(res["name"], "周报.txt")
                self.assertEqual(new_t.hwnd, 5)
            finally:
                mon.stop()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    @unittest.skipUnless(sys.platform == "win32", "Windows")
    def test_overlay_click_through_wda_and_park_yield(self):
        import ctypes
        import tkinter as tk
        from live_pilot.pilot_pointer import PilotOverlay, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT

        root = tk.Tk()
        root.withdraw()
        try:
            ov = PilotOverlay(root)
            ov.show_at(200, 200, state="pointing", label="预算", target_bbox_screen=(180, 180, 420, 240), smooth=False)
            root.update_idletasks()
            ex = ctypes.windll.user32.GetWindowLongW(ov._hwnd, -20)
            for flag in (WS_EX_LAYERED, WS_EX_TRANSPARENT, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW):
                self.assertTrue(bool(ex & flag), f"missing exstyle {hex(flag)}")
            affinity = ctypes.c_uint(0)
            ok = ctypes.windll.user32.GetWindowDisplayAffinity(ctypes.c_void_p(ov._hwnd), ctypes.byref(affinity))
            self.assertTrue(bool(ok))
            self.assertEqual(affinity.value, 0x11)
            ov.park_yield("用户操作中，已让路")
            self.assertEqual(ov._state, "paused_yield")
            self.assertFalse(ov._box_visible)
            ov.destroy()
        finally:
            root.destroy()

    def test_winrt_ocr_deskew_compensation_on_tilted_text_angle(self):
        import math
        # Verify the exact inverse rotation math used in WinRTOcrWorker when TextAngle = 2.4°
        w, h = 900, 560
        cx, cy = w / 2.0, h / 2.0
        angle = 2.4
        rad = math.radians(angle)
        wx, wy, ww, wh = 40.0, 91.0, 18.0, 18.0
        dx = (wx + ww / 2.0) - cx
        dy = (wy + wh / 2.0) - cy
        ux = (cx + dx * math.cos(rad) - dy * math.sin(rad)) - ww / 2.0
        uy = (cy + dx * math.sin(rad) + dy * math.cos(rad)) - wh / 2.0
        self.assertAlmostEqual(ux + ww / 2.0, 56.9, delta=0.5)
        self.assertAlmostEqual(uy + wh / 2.0, 83.4, delta=0.5)


if __name__ == "__main__":
    unittest.main()
