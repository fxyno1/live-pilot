"""Regression & architecture tests for Plan 1 (OpenAI Skydive SendInput + dwExtraInfo + WH_MOUSE_LL)."""
from __future__ import annotations

import threading
import unittest
from unittest.mock import Mock, patch

from live_pilot.app_handoff import WindowInfo
from live_pilot.app_index import AppIndex, InstalledAppEntry
from live_pilot.desktop_state import CachedFrameRecord
from live_pilot.input_monitor import (
    PILOT_INPUT_EXTRA_INFO,
    PhysicalInputMonitor,
)
from live_pilot.skydive_overlay_app import SkydiveOverlayApp
from live_pilot.tool_registry import build_default_tool_registry
from live_pilot.visual_mouse import (
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_MOVE_NOCOALESCE,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL,
    SkydiveVisualMouseDriver,
)


class SkydiveSendInputEngineTests(unittest.TestCase):
    def test_random_pilot_tag_minting_and_discrimination(self):
        mon = PhysicalInputMonitor(install_hooks=False)
        mon.start()
        t1 = mon.mint_pilot_tag(kind="action")
        t2 = mon.mint_pilot_tag(kind="action")
        tp = mon.mint_pilot_tag(kind="probe")
        self.assertNotEqual(t1, t2)
        self.assertEqual(t1 & 0xFF000000, 0xD2000000)
        self.assertEqual(tp & 0xFF000000, 0xC0000000)
        self.assertTrue(mon.is_pilot_extra_info(t1))
        self.assertTrue(mon.is_pilot_extra_info(tp))
        self.assertTrue(mon.is_pilot_extra_info(PILOT_INPUT_EXTRA_INFO))
        self.assertFalse(mon.is_pilot_extra_info(0))
        self.assertFalse(mon.is_pilot_extra_info(0xDEADBEEF))

        # Pilot-tagged injected events never trigger user activity; foreign/physical events do!
        self.assertFalse(mon.inject_test_event(kind="mouse", category="move", injected=True, extra_info=t1, pt_xy=(100, 100)))
        self.assertEqual(mon.snapshot().total_pilot_events, 1)
        self.assertEqual(mon.snapshot().total_user_events, 0)
        self.assertTrue(mon.inject_test_event(kind="mouse", category="move", injected=True, extra_info=0xDEADBEEF, pt_xy=(130, 130)))
        self.assertEqual(mon.snapshot().total_user_events, 1)
        self.assertTrue(mon.inject_test_event(kind="mouse", category="move", injected=False, extra_info=0, pt_xy=(180, 180)))
        self.assertEqual(mon.snapshot().total_user_events, 2)

    def test_split_stage_click_tags_events_and_honors_restore_anchor_flag(self):
        mon = PhysicalInputMonitor(install_hooks=False, idle_threshold_ms=0.0)
        mon.start()
        sent_events = []

        def _fake_send(inputs):
            for ev in inputs:
                sent_events.append((int(ev.u.mi.dwFlags), int(ev.u.mi.dwExtraInfo) & 0xFFFFFFFF))
            return (len(inputs), 0)

        abs_move = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        drv = SkydiveVisualMouseDriver(
            input_monitor=mon,
            idle_wait_s=0.05,
            restore_anchor=False,
            hover_settle_s=0.0,
            press_hold_s=0.0,
            restore_delay_s=0.0,
        )
        with patch.object(drv, "_send", side_effect=_fake_send), \
             patch("live_pilot.visual_mouse._target_root_at", return_value=(1001, 2002)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False), \
             patch("live_pilot.visual_mouse.get_cursor_pos", return_value=(50, 60)):
            res = drv.click_at(320, 240, button="right", token=threading.Event())

        self.assertTrue(res.ok)
        self.assertEqual(res.status, "clicked")
        self.assertFalse(res.restored)
        self.assertEqual([f for f, _ in sent_events], [abs_move, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP])
        tags = {t for _, t in sent_events}
        self.assertEqual(len(tags), 1)
        tag = next(iter(tags))
        self.assertTrue(mon.is_pilot_extra_info(tag))
        self.assertEqual(tag & 0xFF000000, 0xD2000000)

    def test_yield_during_hover_aborts_before_down_and_never_snaps_anchor(self):
        mon = PhysicalInputMonitor(install_hooks=False, idle_threshold_ms=0.0)
        mon.start()
        sent_flags = []

        def _fake_send(inputs):
            for ev in inputs:
                f = int(ev.u.mi.dwFlags)
                sent_flags.append(f)
                # User physically moves mouse immediately after MOVE before DOWN!
                if f & MOUSEEVENTF_MOVE:
                    mon.inject_test_event(kind="mouse", category="move", injected=False, extra_info=0, pt_xy=(900, 600))
            return (len(inputs), 0)

        drv = SkydiveVisualMouseDriver(
            input_monitor=mon,
            idle_wait_s=0.05,
            restore_anchor=True,
            hover_settle_s=0.0,
            press_hold_s=0.0,
            restore_delay_s=0.0,
        )
        with patch.object(drv, "_send", side_effect=_fake_send), \
             patch("live_pilot.visual_mouse._target_root_at", return_value=(1001, 2002)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False), \
             patch("live_pilot.visual_mouse.get_cursor_pos", return_value=(50, 60)):
            res = drv.click_at(320, 240, token=threading.Event())

        self.assertFalse(res.ok)
        self.assertEqual(res.status, "yielded")
        self.assertTrue(res.yielded)
        self.assertNotIn(MOUSEEVENTF_LEFTDOWN, sent_flags)
        self.assertNotIn(MOUSEEVENTF_LEFTUP, sent_flags)
        self.assertEqual(len(sent_flags), 1)  # Only initial MOVE; zero anchor snap-back!

    def test_self_occlusion_dodges_pilot_bar_before_sendinput_and_blocks_if_stuck(self):
        PILOT_BAR, PILOT_PID = 500, 999
        SETTINGS, SETTINGS_PID = 700, 1234
        dodged = []
        sent = []

        # Case 1: Bar initially covers target, dodges cleanly on callback -> click succeeds on Settings!
        hits = iter([
            (PILOT_BAR, PILOT_PID),  # initial _resolve_target_at
            (PILOT_BAR, PILOT_PID),  # physical top check -> triggers dodge
            (SETTINGS, SETTINGS_PID),  # after dodge -> clear!
            (SETTINGS, SETTINGS_PID),  # re-verify after dodge
            (SETTINGS, SETTINGS_PID),  # mid-animation re-verify
            (SETTINGS, SETTINGS_PID),  # physical top check mid-animation
        ])
        drv = SkydiveVisualMouseDriver(
            idle_wait_s=0.05,
            restore_anchor=False,
            get_exclude_hwnds=lambda: [PILOT_BAR],
            get_expected_target=lambda x, y: (SETTINGS, SETTINGS_PID),
            on_self_occlusion=dodged.append,
            exclude_self_pid=False,
            below_windows_fn=lambda x, y, h: [(SETTINGS, SETTINGS_PID)],
            hover_settle_s=0.0,
            press_hold_s=0.0,
            restore_delay_s=0.0,
        )
        with patch.object(drv, "_send", side_effect=lambda ins: (sent.extend(ins) or (len(ins), 0))), \
             patch("live_pilot.visual_mouse._target_root_at", side_effect=lambda x, y: next(hits, (SETTINGS, SETTINGS_PID))), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False), \
             patch("live_pilot.visual_mouse.get_cursor_pos", return_value=(10, 10)):
            r1 = drv.click_at(400, 500, token=threading.Event())
        self.assertTrue(r1.ok)
        self.assertEqual(r1.target_hwnd, SETTINGS)
        self.assertEqual(dodged, [(400, 500)])
        self.assertEqual(len(sent), 3)

        # Case 2: Bar fails to move away -> MUST refuse with self_occluded and send ZERO clicks!
        sent.clear()
        drv_stuck = SkydiveVisualMouseDriver(
            idle_wait_s=0.05,
            restore_anchor=False,
            get_exclude_hwnds=lambda: [PILOT_BAR],
            get_expected_target=lambda x, y: (SETTINGS, SETTINGS_PID),
            on_self_occlusion=lambda _xy: None,
            exclude_self_pid=False,
            below_windows_fn=lambda x, y, h: [(SETTINGS, SETTINGS_PID)],
        )
        with patch.object(drv_stuck, "_send", side_effect=lambda ins: (sent.extend(ins) or (len(ins), 0))), \
             patch("live_pilot.visual_mouse._target_root_at", return_value=(PILOT_BAR, PILOT_PID)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False):
            r2 = drv_stuck.click_at(400, 500, token=threading.Event())
        self.assertFalse(r2.ok)
        self.assertEqual(r2.status, "self_occluded")
        self.assertEqual(len(sent), 0)

    def test_unhealthy_input_monitor_refuses_sendinput_and_release_held_works(self):
        mon = PhysicalInputMonitor(install_hooks=False)  # Not started -> unhealthy!
        sent = []
        drv = SkydiveVisualMouseDriver(input_monitor=mon, idle_wait_s=0.05)
        with patch.object(drv, "_send", side_effect=lambda ins: (sent.extend(ins) or (len(ins), 0))), \
             patch("live_pilot.visual_mouse._target_root_at", return_value=(100, 200)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False):
            res = drv.click_at(100, 100, token=threading.Event())
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "input_monitor_unhealthy")
        self.assertEqual(len(sent), 0)

        # Emergency stop release_held sends UP for any held button
        drv._held_buttons.add("left")
        with patch.object(drv, "_send", side_effect=lambda ins: (sent.extend([int(i.u.mi.dwFlags) for i in ins]) or (len(ins), 0))):
            self.assertTrue(drv.release_held())
        self.assertEqual(sent, [MOUSEEVENTF_LEFTUP])
        self.assertEqual(len(drv._held_buttons), 0)

    def test_scroll_at_split_stage_and_anchor_restore(self):
        mon = PhysicalInputMonitor(install_hooks=False, idle_threshold_ms=0.0)
        mon.start()
        flags = []
        drv = SkydiveVisualMouseDriver(
            input_monitor=mon,
            idle_wait_s=0.05,
            restore_anchor=True,
            hover_settle_s=0.0,
            restore_delay_s=0.0,
        )
        with patch.object(drv, "_send", side_effect=lambda ins: (flags.extend([int(i.u.mi.dwFlags) for i in ins]) or (len(ins), 0))), \
             patch("live_pilot.visual_mouse._target_root_at", return_value=(100, 200)), \
             patch("live_pilot.visual_mouse.is_window_elevated", return_value=False), \
             patch("live_pilot.visual_mouse.get_cursor_pos", return_value=(10, 20)):
            res = drv.scroll_at(500, 400, direction="down", notches=3, token=threading.Event())
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "scrolled")
        self.assertTrue(res.restored)
        abs_move = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE
        self.assertEqual(flags, [abs_move, MOUSEEVENTF_WHEEL, abs_move])

    def test_overlay_expected_pointer_target_and_launch_application_missing_imports_fixed(self):
        # 1. Verify SkydiveOverlayApp._get_expected_pointer_target works (os is imported!)
        app = object.__new__(SkydiveOverlayApp)
        app.bar_hwnd = 10
        app.overlay_hwnd = 11
        app._aa_cursor_win = None
        app._annotations = []
        app._popup_hwnds = set()
        rec = CachedFrameRecord(
            frame_id=1,
            state_revision=1,
            captured_monotonic_ms=1000.0,
            fg_hwnd=555,
            focus_hwnd=555,
            fg_title="Settings",
            width=1920,
            height=1080,
            visible_windows_z=[(555, 777, (0, 0, 1920, 1080))],
        )
        app.state_tracker = Mock(last_observed=rec)
        app.agent = Mock(active_target=None)
        self.assertEqual(app._get_expected_pointer_target(400, 300), (555, 777))

        # 2. Verify launch_application duplicate-launch compact matcher works (re is imported!)
        win = WindowInfo(
            hwnd=888,
            pid=999,
            title="Microsoft   Settings",
            cls="ApplicationFrameWindow",
            exe_name="ApplicationFrameHost.exe",
            app_category="other",
            display_app_name="",
            is_minimized=False,
        )
        idx = AppIndex(
            cache_path=None,
            scanner=lambda: [InstalledAppEntry(name="Microsoft Settings", app_id="windows.immersivecontrolpanel_cw5n1h2txyewy!microsoft.windows.immersivecontrolpanel", source="start_apps", launch_target="ms-settings:", exe_name="")],
            window_enumerator=lambda **kw: [win],
        )
        idx.get_installed(force_refresh=True)
        sa = Mock()
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        with patch("live_pilot.tool_registry.activate_window_hwnd", return_value=True):
            res = reg.execute("launch_application", {"launch_target": "ms-settings:", "name": "Microsoft Settings"}, threading.Event())
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "reused_existing_window")

    def test_probe_loopback_echoes_minted_tag_offline(self):
        mon = PhysicalInputMonitor(install_hooks=False)
        mon.start()
        drv = SkydiveVisualMouseDriver(input_monitor=mon)

        def _fake_send(inputs):
            tag = int(inputs[0].u.mi.dwExtraInfo) & 0xFFFFFFFF
            mon.inject_test_event(kind="mouse", category="move", injected=True, extra_info=tag, pt_xy=(100, 100))
            return (1, 0)

        with patch.object(drv, "_send", side_effect=_fake_send), \
             patch("live_pilot.visual_mouse.get_cursor_pos", return_value=(100, 100)):
            probe = drv.probe_loopback(timeout_s=0.2)
        self.assertTrue(probe["receipt_ok"])
        self.assertFalse(probe["moved_cursor"])
        self.assertEqual(probe["echoed_extra_info"], probe["expected_extra_info"])
        self.assertEqual(mon.snapshot().total_user_events, 0)
        self.assertEqual(mon.snapshot().total_pilot_events, 1)

    def test_scroll_at_and_drag_resolve_image_space_and_reject_ambiguous_scaled_coords(self):
        from PIL import Image
        from live_pilot.screen_agent import ScreenFrame
        from live_pilot.visual_targets import encode_jpeg_resized, resolve_drag, resolve_scroll

        big = Image.new("RGB", (2560, 1600), "white")
        thumb_jpg = encode_jpeg_resized(big, max_edge=960)
        rec = CachedFrameRecord(
            frame_id=7,
            state_revision=7,
            captured_monotonic_ms=1000.0,
            fg_hwnd=4655480,
            focus_hwnd=4655480,
            fg_title="Settings",
            width=2560,
            height=1600,
            origin_x=0,
            origin_y=0,
            frame=ScreenFrame(image=big, jpeg_bytes=b"j", width=2560, height=1600),
            vlm_jpeg_bytes=thumb_jpg,
            ocr_elements=[],
        )
        # 1. Explicit space="image" converts 960x600 center (450, 300) -> ~2560x1600 center (1201, 801)!
        out_img = resolve_scroll(rec, {"x": 450, "y": 300, "space": "image", "direction": "up", "notches": 6})
        self.assertTrue(1195 <= out_img["x"] <= 1205, out_img)
        self.assertTrue(795 <= out_img["y"] <= 805, out_img)

        # 2. Unmarked (450, 300) on scaled 2560x1600 frame raises ambiguous_coordinate_space instead of scrolling top-left corner!
        with self.assertRaises(ValueError) as cm:
            resolve_scroll(rec, {"x": 450, "y": 300, "direction": "up", "notches": 6})
        self.assertEqual(str(cm.exception), "ambiguous_coordinate_space")

        # 3. Omitting x,y passes cleanly (defaults to active window center)
        out_omit = resolve_scroll(rec, {"direction": "down", "notches": 4})
        self.assertNotIn("x", out_omit)
        self.assertNotIn("y", out_omit)

        # 4. Explicit space="desktop" passes raw desktop coords directly
        out_desk = resolve_scroll(rec, {"x": 1400, "y": 900, "space": "desktop", "direction": "down"})
        self.assertEqual((out_desk["x"], out_desk["y"]), (1400, 900))

        # 5. drag with space="image" converts both endpoints accurately
        out_drag = resolve_drag(rec, {"x0": 240, "y0": 150, "x1": 720, "y1": 450, "space": "image"})
        self.assertTrue(635 <= out_drag["x0"] <= 645 and 395 <= out_drag["y0"] <= 405, out_drag)
        self.assertTrue(1915 <= out_drag["x1"] <= 1925 and 1195 <= out_drag["y1"] <= 1205, out_drag)

    def test_dead_scroll_spot_intercepts_before_oscillation_abort_and_lets_model_recover(self):
        from PIL import Image
        from live_pilot.agent_brain import AgentBrain
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        static_fr = ScreenFrame(image=Image.new("RGB", (640, 400), "white"), jpeg_bytes=b"s")
        tracker = DesktopStateTracker()
        self.addCleanup(tracker.close)
        tracker.observe_and_cache(
            static_fr, fg_hwnd=100, focus_hwnd=100, fg_title="Settings",
            include_ocr=False, ocr_fn=Mock(), extract_fn=Mock(), prepare_vlm_jpeg=False,
        )
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa, vm = Mock(), Mock(independent=False)
        sa.active_target = None
        vm.scroll_at.return_value = Mock(ok=True, status="scrolled", xy=(120, 120), target_hwnd=100, target_pid=1, yielded=False, partial=False, error="", extra={})
        reg = build_default_tool_registry(
            app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(),
            recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker,
        )
        # Repro: 2 zero-change up scrolls at (120, 120), then model flips to down at SAME dead spot (120, 120)!
        # Should be intercepted with input_nack: scroll_dead_spot so model can reply_user cleanly instead of dying!
        llm = Mock(model="mock", supports_vision=False)
        llm.chat_with_tools.side_effect = [
            ([{"id": "1", "function": {"name": "scroll_at", "arguments": {"x": 120, "y": 120, "space": "desktop", "direction": "up", "notches": 6}}}], "", {"wall_ms": 1.0}),
            ([{"id": "2", "function": {"name": "scroll_at", "arguments": {"x": 120, "y": 120, "space": "desktop", "direction": "up", "notches": 10}}}], "", {"wall_ms": 1.0}),
            ([{"id": "3", "function": {"name": "scroll_at", "arguments": {"x": 120, "y": 120, "space": "desktop", "direction": "down", "notches": 12}}}], "", {"wall_ms": 1.0}),
            ([{"id": "4", "function": {"name": "reply_user", "arguments": {"message": "已打开设置并查看更新页面"}}}], "", {"wall_ms": 1.0}),
        ]
        brain = AgentBrain(
            registry=reg, app_index=idx, llm_client=llm,
            state_tracker=tracker, capture_fn=lambda: static_fr,
            strict_guards=False, auto_observe_after_action=True,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 100, "fg_pid": 1, "focus_hwnd": 100}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Settings"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Settings"), \
             patch("live_pilot.desktop_state.get_window_rect_and_dpi", return_value=(None, 0)):
            tr = brain.run_turn("帮我打开设置并查看更新信息", threading.Event())
        self.assertEqual(tr.steps[2]["status"], "loop_prevented")
        self.assertEqual(vm.scroll_at.call_count, 2)  # 3rd dead-spot scroll was intercepted before dispatch!
        self.assertEqual(tr.status, "completed")


if __name__ == "__main__":
    unittest.main()
