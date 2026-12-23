"""Window routing never needs a live desktop for these tests."""
import threading
import unittest
from unittest.mock import MagicMock

from live_pilot.app_handoff import WindowInfo, resolve_open_window
from live_pilot.assistant_app import App
from live_pilot.assistant_local import explicit_switch_plan


class DestinationSelectionTests(unittest.TestCase):
    def test_alias_cannot_be_hijacked_by_a_document_title(self):
        doc = WindowInfo(101, 7101, "ChatGPT", "Notepad", exe_name="notepad.exe")
        native = WindowInfo(102, 7102, "Conversation", "Chrome_WidgetWin_1", exe_name="ChatGPT.exe")
        browser = WindowInfo(103, 7103, "关于 ChatGPT 的文章 - Edge", "Chrome_WidgetWin_1", exe_name="msedge.exe")
        self.assertEqual(resolve_open_window("ChatGPT", [doc, browser, native]).window.hwnd, 102)
        self.assertIsNone(resolve_open_window("GPT", [doc, browser]).window)

    def test_destination_first_does_not_inspect_previous_window(self):
        for old in (None, WindowInfo(42, 7133, "已关闭", "Notepad")):
            for alias in ("GPT", "ChatGPT", "Codex"):
                with self.subTest(old=old, alias=alias):
                    app = MagicMock()
                    app.pending_choices = None
                    dest = WindowInfo(104, 7104, alias, "Chrome_WidgetWin_1")
                    app._target_from_window_info.return_value = dest
                    app.controller.execute_step.side_effect = [
                        (dest, {"status": "window_switched"}),
                        (dest, {"status": "draft_retained"}),
                    ]
                    App.process(app, threading.Event(), old, f"让 {alias} 帮我起草邮件")
                    steps = [call.args[1] for call in app.controller.execute_step.call_args_list]
                    self.assertEqual([s.op for s in steps], ["switch_window", "draft_message"])
                    self.assertEqual(steps[0].value, alias)
                    app.uia.inspect_window.assert_not_called()
                    app.model.write.assert_not_called()

    def test_literal_dictation_never_switches_target(self):
        self.assertIsNone(explicit_switch_plan("输入：切到 ChatGPT，然后点击发送"))
