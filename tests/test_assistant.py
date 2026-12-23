import threading
import unittest
from unittest.mock import Mock, patch
import sys

from live_pilot.assistant_local import Action, Gate, Cancelled, instruction, LocalModel, StreamGuard, validate_plan


class LocalTests(unittest.TestCase):
    def test_spoken_interrupt(self):
        for s in ("停一下，别打开预览。","停！","暂停","取消","别点了","等一下。"):
            self.assertEqual(instruction(s),("",False))
        self.assertEqual(instruction("停一下，改成介绍机器学习。"),("改成介绍机器学习",True))
        self.assertEqual(instruction("输入停车场。"),("输入停车场",False))
        self.assertEqual(instruction("输入请改成星期三。"),("输入请改成星期三",False))

    def test_late_plan_and_late_asr(self):
        g = Gate()
        old = g.change()
        current = g.change()
        fn = Mock()
        with self.assertRaises(Cancelled):
            g.run(old,fn)
        g.change(freeze=True)
        with self.assertRaises(Cancelled):
            g.run(current,fn)
        with self.assertRaises(Cancelled):
            g.run(g.change(),fn)
        g.resume()
        with self.assertRaises(Cancelled):
            g.run(current,fn)
        fn.assert_not_called()
        g.run(g.change(),fn)
        fn.assert_called_once()

    def test_plan_is_validated_before_execution(self):
        for action in ({"op":"shell","value":"foo"},{"op":"key","value":"WIN"},
                       {"op":"type","value":"abc\tx"},{"op":"type","value":"x"*1001}):
            with self.assertRaises(ValueError):
                validate_plan({"steps":[{"op":"scroll","value":"上"},action]})
        with self.assertRaises(ValueError):
            validate_plan({"steps":[{"op":"click","value":"x"}]*6})

    def test_fast_path(self):
        m = LocalModel()
        self.assertEqual(m.plan("输入你好",threading.Event()),[Action("type","你好")])
        self.assertEqual(m.plan("向下滚动",threading.Event()),[Action("scroll","下")])
        self.assertEqual(m.plan("按一下回车键",threading.Event()),[Action("key","回车")])
        self.assertEqual(m.plan("点击设置图标",threading.Event()),[Action("icon","设置")])
        self.assertEqual(m.plan("点击刷新按钮",threading.Event()),[Action("click","刷新")])
        self.assertEqual(m.plan("请帮我点击体验演示按钮",threading.Event()),[Action("click","体验演示")])
        self.assertEqual(m.plan("向下滚动，然后点击设置",threading.Event()),
                         [Action("scroll","下"),Action("click","设置")])
        self.assertEqual(list(m.write("帮我输入你好世界",threading.Event())),["你好世界"])
        self.assertIsNone(m.proc)

    def test_repetition_crosses_chunk_boundaries(self):
        guard = StreamGuard()
        guard.feed("今天下雨，明天可能也会下雨。")
        guard.feed("今天天气很好\n今天")
        guard.feed("天气很好  今天")
        with self.assertRaisesRegex(ValueError,"重复"):
            guard.feed("天气很好")
        with self.assertRaisesRegex(ValueError,"空白"):
            StreamGuard().feed("\n"*40)

    def test_block_duplicate_action_cycles(self):
        seq = [{"op":"click","value":"保存"},{"op":"key","value":"回车"}]
        with self.assertRaisesRegex(ValueError,"重复动作"):
            validate_plan({"steps":seq*2})
        self.assertEqual(len(validate_plan({"steps":seq})),2)

    def test_stop_during_blocked_model_read(self):
        import socket
        token = threading.Event()
        done = threading.Event()
        model = LocalModel()
        errors = []
        def read():
            try:
                list(model.stream("test","test",None,token))
            except Exception as err:
                errors.append(err)
            finally:
                done.set()
        with socket.socket() as server, patch.object(model,"start"):
            server.bind(("127.0.0.1",0))
            server.settimeout(2)
            server.listen()
            model.port = server.getsockname()[1]
            worker = threading.Thread(target=read,daemon=True)
            worker.start()
            with server.accept()[0] as peer:
                peer.settimeout(2)
                peer.recv(8192)
                token.set()
                self.assertTrue(done.wait(1))
            worker.join(1)
        self.assertIsInstance(errors[0],Cancelled)

    def test_hidden_output_limit_and_clean_json(self):
        import json
        m = LocalModel()
        token = threading.Event()
        with patch.object(m,"start"),patch("live_pilot.assistant_local.ModelSocket"),patch("http.client.HTTPConnection") as conn:
            response = conn.return_value.getresponse
            response.return_value = [json.dumps({"message":{"thinking":"a"*97}})]
            with self.assertRaisesRegex(ValueError,"重复|作答"):
                list(m.stream("sys","user",None,token))
            response.return_value = [json.dumps({"message":{"content":'{"steps":[]}'}}),b"invalid"]
            self.assertEqual(m.ask("sys","user",{"type":"object"},token),{"steps":[]})


@unittest.skipUnless(sys.platform=="win32","Windows")
class WindowTests(unittest.TestCase):
    def test_ocr_unique_or_reject(self):
        from live_pilot.assistant_windows import text_point
        line = {"words":[dict(x=5,y=5,w=15,h=20,text="设"),dict(x=20,y=5,w=15,h=20,text="置")]}
        self.assertEqual(text_point("设置",[line]),(20,15))
        with self.assertRaises(ValueError):
            text_point("设置",[line,line])
        self.assertIsNone(text_point("设定",[line]))

    def test_unicode_and_key_sequences(self):
        from live_pilot.assistant_windows import char_events, key_events
        self.assertEqual(len(char_events("中")),2)
        self.assertEqual(len(char_events("🙂")),4)
        self.assertEqual(len(key_events("保存")),4)

    def test_approval_is_cancelled_on_new_voice(self):
        from live_pilot import assistant_windows as win
        g = Gate()
        obj = win.WindowActions.__new__(win.WindowActions)
        obj.gate, obj.t = g, Mock()
        obj.guard = Mock()
        obj.ask = Mock(side_effect=lambda *args:g.change())
        with patch.object(win,"focus",return_value=42),patch.object(win,"send") as fn:
            for action in (Action("key","回车"),Action("type","你好"),Action("key","保存"),Action("key","删除")):
                with self.assertRaises(Cancelled):
                    obj.perform(action,g.change())
            fn.assert_not_called()
            self.assertEqual(obj.ask.call_count,4)

    def test_edit_does_not_overwrite_user_text(self):
        import tkinter as tk
        from live_pilot.assistant_app import Draft
        root = tk.Tk()
        root.withdraw()
        try:
            w = tk.Text(root)
            w.insert("1.0","前文")
            draft = Draft(w)
            draft.begin(False)
            draft.append("旧内容")
            draft.begin(True)
            draft.append("新内容")
            w.insert("end","手动修改")
            with self.assertRaises(ValueError):
                draft.begin(True)
            self.assertEqual(draft.content(),"前文新内容手动修改")
        finally:
            root.destroy()
