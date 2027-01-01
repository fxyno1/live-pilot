import unittest
from unittest.mock import patch, Mock

from live_pilot import independent_input as inp
from live_pilot.agent_brain import _automatic_tab
from live_pilot.pilot_cursor_engine import plan_move_duration_s


class PointerFirstTests(unittest.TestCase):
    def test_navigation(self):
        for text in ("打开更新信息", "打开 tablet", "别用 Tab"):
            self.assertTrue(_automatic_tab("press_key", {"key": "Tab"}, text))
            self.assertTrue(_automatic_tab("hotkey", {"combo": "shift + tab"}, text))
        self.assertFalse(_automatic_tab("press_key", {"key": "tab"}, "请按一下Tab键"))
        self.assertFalse(_automatic_tab("hotkey", {"combo": "alt+tab"}, "切换窗口"))
        self.assertFalse(_automatic_tab("press_key", {"key": "enter"}, "提交"))

    def test_glide(self):
        self.assertLess(plan_move_duration_s(150), .15)
        self.assertGreater(plan_move_duration_s(1650), .4)
        self.assertLessEqual(plan_move_duration_s(4800), .46)
        self.assertLess(plan_move_duration_s(120, streaming=True), .04)

    def test_frame_resolution(self):
        api = Mock()
        api.IsIconic.return_value = 0
        api.ChildWindowFromPointEx.return_value = 22
        with patch.multiple(inp, _user32=api, _window_pid={11: 1, 22: 2, 33: 3}.get,
                            _screen_to_client=lambda *args: (188, 902),
                            _window_class_name=lambda h: "test", _root_ancestor=lambda h: 11), \
             patch.object(inp, "_verified_frame_content", return_value=False) as verified:
            resolve = inp.DirectWindowMessageDriver().resolve_child_target
            self.assertEqual(resolve(11, 1, (428, 1116)).reason, "child_identity_mismatch")
            verified.return_value = True
            result = resolve(11, 1, (428, 1116))
            self.assertTrue(result.ok)
            self.assertEqual((result.child_hwnd, result.child_pid), (22, 2))
            api.ChildWindowFromPointEx.side_effect = [22, 33]
            self.assertEqual(resolve(11, 1, (428, 1116)).reason, "child_identity_mismatch")
            api.IsIconic.return_value = 1
            self.assertEqual(resolve(11, 1, (428, 1116)).reason, "window_minimized")

    @unittest.skipUnless(inp._user32, "Windows")
    def test_host_checks(self):
        import ctypes
        from pathlib import Path
        system = ctypes.create_unicode_buffer(512)
        inp._kernel32.GetSystemDirectoryW(system, len(system))
        api = Mock()
        api.GetParent.return_value = 11
        classes = {11: "ApplicationFrameWindow", 22: "Windows.UI.Core.CoreWindow"}
        with patch.multiple(inp, _user32=api, _window_class_name=classes.get,
                            _window_pid={11: 1, 22: 2}.get, _root_ancestor=lambda h: 11), \
             patch("live_pilot.app_handoff.get_process_image_info") as image, \
             patch("live_pilot.app_index.get_process_integrity_level", return_value=8192) as level, \
             patch.object(inp, "_packaged_process", return_value=True) as packaged, \
             patch.object(ctypes, "WinDLL", return_value=api):
            def check():
                return inp._verified_frame_content(11, 1, 22, 2)
            image.return_value = ("", str(Path(system.value) / "ApplicationFrameHost.exe"))
            self.assertTrue(check())
            packaged.return_value = False
            self.assertFalse(check())
            packaged.return_value = True
            level.side_effect = [12288, 8192]
            self.assertFalse(check())
            level.side_effect = None
            image.return_value = ("", r"C:\other\ApplicationFrameHost.exe")
            self.assertFalse(check())
            api.GetParent.return_value = 55
            self.assertFalse(check())
