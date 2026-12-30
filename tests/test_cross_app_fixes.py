"""Isolated end-to-end tests for cross-app understanding, safe switching, and decoupled background UIA.

Strict isolation guarantees:
- Zero real desktop input, zero SetForegroundWindow, zero SendInput, zero clipboard access.
- Zero access to user ChatGPT, Explorer, browsers, microphone, port 8790, or external network.
- Exercises real entrypoints wired together (`App.process`, `App._run_picked_item`, `LocalModel.plan`,
  `validate_plan_for_target`, `UnifiedTaskController.execute_step`, `UnifiedInputSubmitter`,
  `BackgroundWindowActions`, `ExplorerUiaWorker.call`, `resolve_open_window`, `classify_app`).
"""

from __future__ import annotations

import ast
import ctypes
import ctypes.wintypes
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from live_pilot.paths import ROOT as REPO_ROOT
from live_pilot.app_handoff import WindowInfo, classify_app, get_process_image_info, resolve_open_window
from live_pilot.assistant_app import App
from live_pilot.assistant_local import (
    Action,
    AppContext,
    Cancelled,
    Gate,
    LocalModel,
    instruction,
    validate_plan,
    validate_plan_for_target,
)
from live_pilot.assistant_windows import BackgroundWindowActions, ControlActionError, Target
from live_pilot.explorer_uia import ExplorerSnapshot, ExplorerUiaWorker
from live_pilot.independent_input import DeliveryReceipt, ResolvedChildTarget
from live_pilot.input_monitor import PhysicalInputMonitor, PointerStateTracker
from live_pilot.task_controller import ObservedFrame, UnifiedInputSubmitter, UnifiedTaskController


class _FakeDriver:
    def __init__(self, *, fg=999, focus=0, rects=None, pids=None):
        self.fg = fg
        self.focus_map = {} if focus is None else {"default": focus}
        self.rects = rects or {}
        self.pids = pids or {}
        self.alive = set(self.pids.keys())
        self.kbd_calls = []

    def send_inputs(self, inputs):
        self.kbd_calls.append(list(inputs))
        return len(inputs), len(inputs)

    def get_foreground_hwnd(self):
        return self.fg

    def get_window_focus_hwnd(self, hwnd):
        return self.focus_map.get(hwnd, self.focus_map.get("default", 0))

    def is_window(self, hwnd):
        return hwnd in self.alive

    def is_window_visible(self, hwnd):
        return hwnd in self.alive

    def is_iconic(self, hwnd):
        return False

    def get_window_pid(self, hwnd):
        return self.pids.get(hwnd, 0)

    def get_client_rect_screen(self, hwnd):
        return self.rects.get(hwnd, (100, 100, 900, 700))

    def get_window_dpi(self, hwnd):
        return 96

    def check_occlusion(self, hwnd, rect, pt, csize):
        return False, ""


class _FakeDirectMouse:
    def __init__(self):
        self.clicks = []
        self.wheels = []

    def resolve_child_target(self, target_hwnd, target_pid, screen_xy):
        return ResolvedChildTarget(
            True, target_hwnd, target_hwnd + 1, target_pid, "FakeChild",
            (screen_xy[0] - 100, screen_xy[1] - 100), screen_xy, "",
        )

    def post_click_sequence(self, resolved, *, pre_check=None):
        if pre_check is not None:
            ok, why = pre_check()
            if not ok:
                return DeliveryReceipt("post_message", False, False, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, why)
        self.clicks.append(resolved)
        return DeliveryReceipt("post_message", True, True, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, "posted_unverified:post_message")

    def post_wheel(self, resolved, delta):
        self.wheels.append((resolved, delta))
        return DeliveryReceipt("post_message", True, True, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, "posted_unverified:post_message")

    def release_held_mouse(self, child_hwnd, local_xy):
        return True


def _make_frame(hwnd=200, pid=88, rect=(100, 100, 900, 700), dpi=96, fg=999, focus=0, fp="fp_1"):
    return ObservedFrame(
        task_version=1, pid=pid, hwnd=hwnd, frame_seq=1, capture_ts_ms=1.0,
        client_rect_screen=rect, client_size=(rect[2] - rect[0], rect[3] - rect[1]),
        dpi=dpi, monitor_rect=(0, 0, 1920, 1080), monitor_dpi=dpi,
        foreground_hwnd=fg, focus_hwnd=focus, is_visible=True, is_iconic=False,
        occluded=False, jpeg_bytes=b"img", frame_fingerprint=fp,
    )


def _make_harness(windows_list, *, fg=999, focus=0, uia=None, ask_confirm=None, ask_desktop_auth=None, model=None):
    gate = Gate()
    tracker = PointerStateTracker()
    mon = PhysicalInputMonitor(pointer_tracker=tracker, idle_threshold_ms=600.0, install_hooks=False)
    mon.start()
    drv = _FakeDriver(
        fg=fg,
        focus=focus,
        pids={w.hwnd: w.pid for w in windows_list},
        rects={w.hwnd: (100, 100, 900, 700) for w in windows_list},
    )
    direct = _FakeDirectMouse()
    sub = UnifiedInputSubmitter(
        gate=gate, input_monitor=mon, pointer_tracker=tracker, driver=drv, direct_mouse_driver=direct,
    )
    uia = uia or Mock()
    model = model or LocalModel()
    drafts = []
    rebounds = []
    ambiguous_events = []
    statuses = []
    pointers = []
    confirm_calls = []
    auth_calls = []

    def _default_confirm(tok, desc, prev):
        confirm_calls.append(desc)
        if ask_confirm is not None:
            return ask_confirm(tok, desc, prev)

    def _default_auth(tok, title, hwnd, scope):
        auth_calls.append((title, hwnd, scope))
        if ask_desktop_auth is not None:
            return ask_desktop_auth(tok, title, hwnd, scope)
        return False

    ctrl = UnifiedTaskController(
        gate=gate,
        grounder=Mock(ocr=Mock()),
        model=model,
        uia=uia,
        listener=Mock(is_running=True),
        input_monitor=mon,
        pointer_tracker=tracker,
        submitter=sub,
        ask_confirm=_default_confirm,
        ask_desktop_auth=_default_auth,
        on_pointer=lambda *a: pointers.append(a),
        on_document_opened=lambda _d: True,
        on_ambiguous=lambda choices, mode, root: ambiguous_events.append((choices, mode, root)),
        on_target_rebound=lambda win, ev: rebounds.append((win, ev)),
        on_status=lambda s: statuses.append(s),
        on_draft_ready=lambda text, title, st, reason: drafts.append((text, title, st, reason)),
        window_enumerator=lambda: list(windows_list),
    )

    # Wire real App methods onto a minimal headless host object (zero Tk desktop popup / real hooks)
    app = Mock()
    app.gate = gate
    app.controller = ctrl
    app.model = model
    app.uia = uia
    app.ocr = Mock(ocr=Mock())
    app.listener = Mock(is_running=True)
    app.auth_root = ""
    app.pending_choices = None
    app.pending_choice_kind = ""
    app.pending_followups = []
    app.last_request = ""
    app._active_confirm_title = ""
    app.ui = lambda tok, fn: gate.run(tok, fn)
    app.post = lambda fn, *args: fn(*args)
    app.status = lambda s: statuses.append(s)
    app._clear_choices = lambda keep_followups=False: (
        setattr(app, "pending_choices", None),
        setattr(app, "pending_choice_kind", ""),
        None if keep_followups else setattr(app, "pending_followups", []),
    )
    app._on_target_rebound = lambda win, ev: (
        rebounds.append((win, ev)),
        setattr(app, "target", App._target_from_window_info(app, win)),
    )
    ctrl.on_target_rebound = app._on_target_rebound
    app._target_from_window_info = lambda win: App._target_from_window_info(app, win)
    app._format_result_status = lambda res: App._format_result_status(app, res)
    app._handle_pointer = lambda *a: pointers.append(a)
    app._display_document = lambda _d: True
    app._on_folder_changed = lambda p: setattr(app, "auth_root", p)
    app.approve = _default_confirm

    def _on_amb(choices, mode, root):
        ambiguous_events.append((choices, mode, root))
        app.pending_choices = (choices, mode, root)
        app.pending_choice_kind = "window" if mode == "switch_window" else "explorer"

    app._on_ambiguous_cb = _on_amb
    ctrl.on_ambiguous = _on_amb

    def _make_actor(t):
        act = BackgroundWindowActions(
            t, app.ocr, gate, app.listener, _default_confirm, uia,
            auth_root=app.auth_root,
            on_pointer=app._handle_pointer,
            on_document_opened=app._display_document,
            on_ambiguous=app._on_ambiguous_cb,
            on_folder_changed=app._on_folder_changed,
        )
        act.guard_window_alive = Mock(side_effect=lambda: (
            (_ for _ in ()).throw(RuntimeError("目标窗口已关闭或被替换"))
            if not drv.is_window(t.hwnd) or drv.get_window_pid(t.hwnd) != t.pid
            else None
        ))
        return act

    app._make_actor = _make_actor
    app._run_picked_item = lambda tok, tgt, picked, mode, root, fus=None: App._run_picked_item(app, tok, tgt, picked, mode, root, fus)
    return {
        "app": app,
        "ctrl": ctrl,
        "gate": gate,
        "mon": mon,
        "drv": drv,
        "direct": direct,
        "sub": sub,
        "uia": uia,
        "model": model,
        "drafts": drafts,
        "rebounds": rebounds,
        "ambiguous": ambiguous_events,
        "statuses": statuses,
        "pointers": pointers,
        "confirms": confirm_calls,
        "auths": auth_calls,
    }


class Scenario1ChatAppAndPlannerTests(unittest.TestCase):
    def test_app_classification_chatgpt_codex_explorer_browser(self):
        self.assertEqual(classify_app("ChatGPT.exe", "ChatGPT", "Chrome_WidgetWin_1"), ("chat", "ChatGPT"))
        self.assertEqual(classify_app("Codex.exe", "Codex", "Chrome_WidgetWin_1"), ("chat", "Codex"))
        self.assertEqual(classify_app("msedge.exe", "ChatGPT - Microsoft Edge", "Chrome_WidgetWin_1"), ("chat", "ChatGPT"))
        self.assertEqual(classify_app("explorer.exe", "下载", "CabinetWClass"), ("explorer", "文件资源管理器"))
        self.assertNotEqual(classify_app("explorer.exe", "Program Manager", "Progman")[0], "explorer")
        self.assertEqual(classify_app("notepad.exe", "预算.txt - 记事本", "Notepad"), ("editor", "记事本"))

    def test_chatgpt_relay_draft_safe_uia_fill_and_no_explorer_fallback(self):
        chatgpt = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        explorer = WindowInfo(100, 44, "下载", "CabinetWClass", False, "explorer.exe", "", "explorer", "文件资源管理器")
        uia = Mock()
        uia.inspect_window.return_value = {
            "ok": True,
            "has_value_pattern": True,
            "input_candidates_count": 1,
            "unique_writable_input_name": "给 ChatGPT 发消息",
            "unique_writable_input_empty": True,
            "control_labels": ["发送", "附件"],
            "has_send_button": True,
        }
        uia.set_value.return_value = {"ok": True, "verified": True, "element_name": "给 ChatGPT 发消息", "actual_len": 56}
        uia.inspect_explorer.side_effect = AssertionError("Must NEVER inspect unrelated Explorer window!")

        h = _make_harness([chatgpt, explorer], fg=999, focus=0, uia=uia)
        try:
            # Even if stale last_explorer_target was left around, ChatGPT must NEVER fall back to it!
            h["ctrl"].last_explorer_target = Target(100, 44, "下载", "CabinetWClass", exe_name="explorer.exe")
            h["ctrl"].from_explorer_handoff = False
            tgt = Target(200, 88, "ChatGPT", "Chrome_WidgetWin_1", exe_name="chatgpt.exe", app_category="chat", display_app_name="ChatGPT")
            h["app"].target = tgt
            h["ctrl"].active_target = tgt
            h["ctrl"].binding_mode = "manual"

            tok = h["gate"].change()
            App.process(h["app"], tok, tgt, "让他帮我上传一下github。")

            self.assertIsNone(h["model"].proc)
            self.assertEqual(len(h["confirms"]), 1)
            self.assertIn("不会自动发送", h["confirms"][0])
            uia.set_value.assert_called_once()
            filled_text = uia.set_value.call_args.args[2]
            self.assertIn("GitHub", filled_text)
            self.assertIn("确认", filled_text)
            # Zero SendInput, zero Enter, zero upload, zero Explorer inspection!
            self.assertEqual(len(h["drv"].kbd_calls), 0)
            self.assertEqual(len(h["auths"]), 0)
            uia.inspect_explorer.assert_not_called()
            self.assertTrue(any(st == "filled_unsent" for _, _, st, _ in h["drafts"]))
            self.assertTrue(any("未发送" in s for s in h["statuses"]))

            # Direct open_document on ChatGPT must be blocked without touching historical Explorer!
            with self.assertRaisesRegex(ValueError, "阻止回退到历史文件夹窗口"):
                h["ctrl"].execute_step(h["app"]._make_actor(tgt), Action("open_document", "github"), h["gate"].change())
            uia.inspect_explorer.assert_not_called()
        finally:
            h["mon"].stop()

    def test_chatgpt_unsupported_nonempty_ambiguous_retain_draft_without_sendinput(self):
        chatgpt = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        tgt = Target(200, 88, "ChatGPT", "Chrome_WidgetWin_1", exe_name="chatgpt.exe", app_category="chat", display_app_name="ChatGPT")
        cases = [
            ("unsupported", {"ok": True, "has_value_pattern": False, "input_candidates_count": 0}, "未暴露唯一可安全写入"),
            ("non_empty", {"ok": True, "has_value_pattern": True, "input_candidates_count": 1, "unique_writable_input_empty": False}, "已有内容"),
            ("ambiguous", {"ok": True, "has_value_pattern": True, "input_candidates_count": 2}, "多个可写输入框"),
        ]
        for label, insp, expected_kw in cases:
            with self.subTest(case=label):
                uia = Mock()
                uia.inspect_window.return_value = insp
                h = _make_harness([chatgpt], fg=200, focus=201, uia=uia)
                try:
                    h["app"].target = tgt
                    h["ctrl"].bind_target(tgt, mode="manual")
                    App.process(h["app"], h["gate"].change(), tgt, "让他帮我上传一下github。")
                    uia.set_value.assert_not_called()
                    self.assertEqual(len(h["drv"].kbd_calls), 0)
                    self.assertEqual(len(h["auths"]), 0)
                    retained = [d for d in h["drafts"] if d[2] == "draft_retained"]
                    self.assertEqual(len(retained), 1)
                    self.assertIn("GitHub", retained[0][0])
                    self.assertIn(expected_kw, retained[0][3])
                finally:
                    h["mon"].stop()

    def test_planner_gets_app_clues_blocks_bad_plans_and_fixes_replace(self):
        m = LocalModel()
        tok = threading.Event()
        chat_ctx = AppContext(
            hwnd=200, pid=88, title="ChatGPT", cls="Chrome_WidgetWin_1",
            exe_name="chatgpt.exe", app_category="chat", display_name="ChatGPT",
            is_explorer=False, from_explorer_handoff=False,
            has_value_pattern=True, input_candidates_count=1,
            unique_writable_input_name="Message ChatGPT", unique_writable_input_empty=True,
            control_labels=("Send", "Attach"),
        )
        # "换成更礼貌的语气" / "换成周报" on ChatGPT must NOT hard-map to open_document!
        captured_prompts = []
        with patch.object(m, "ask", side_effect=lambda sys_p, usr_p, _sc, _t: (
            captured_prompts.append(sys_p),
            {"steps": [{"op": "draft_message", "value": "您好，方便的话请帮我查看一下。"}]},
        )[1]):
            req, edit = instruction("等一下，换成更礼貌的语气")
            self.assertTrue(edit)
            steps = m.plan(req, tok, "", app_context=chat_ctx)
            self.assertEqual(steps[0].op, "draft_message")
            self.assertIn("ChatGPT", captured_prompts[0])
            self.assertIn("chatgpt.exe", captured_prompts[0])
            self.assertIn("Message ChatGPT", captured_prompts[0])
            self.assertIn("严禁输出 open_document", captured_prompts[0])

        # Bad LLM plans on ChatGPT must be blocked BEFORE execution!
        bad_plans = [
            [{"op": "open_document", "value": "github"}],
            [{"op": "open_selected", "value": ""}],
            [{"op": "open_folder", "value": "repo"}],
            [{"op": "draft_message", "value": "hi"}, {"op": "key", "value": "回车"}],
            [{"op": "draft_message", "value": "hi"}, {"op": "click", "value": "发送"}],
        ]
        for bad in bad_plans:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_plan_for_target(validate_plan({"steps": bad}), chat_ctx, raw_text="让他帮我上传一下github。")

        # Explorer context replacement still works cleanly!
        exp_ctx = AppContext(hwnd=100, pid=44, title="下载", cls="CabinetWClass", exe_name="explorer.exe", app_category="explorer", display_name="文件资源管理器", is_explorer=True)
        self.assertEqual(m.plan("换成周报", tok, "explorer:C:\\Temp", app_context=exp_ctx), [Action("open_document", "周报")])


class Scenario2CrossAppSwitchingTests(unittest.TestCase):
    def test_single_sentence_cross_app_end_to_end(self):
        notepad = WindowInfo(301, 77, "预算.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        chatgpt = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        uia = Mock()
        uia.find_text.return_value = {"ok": True, "bbox_client": [20, 40, 220, 70], "bbox_screen": [120, 140, 320, 170], "snippet": "预算已确认 100万"}
        uia.inspect_window.return_value = {
            "ok": True, "has_value_pattern": True, "input_candidates_count": 1,
            "unique_writable_input_name": "消息输入框", "unique_writable_input_empty": True,
        }
        uia.set_value.return_value = {"ok": True, "verified": True, "element_name": "消息输入框"}

        # Start on an unrelated browser window in background; zero SetForegroundWindow needed!
        start_win = Target(400, 99, "文档 - Edge", "Chrome_WidgetWin_1", exe_name="msedge.exe", app_category="browser", display_app_name="Edge")
        h = _make_harness([start_win, notepad, chatgpt], fg=400, focus=0, uia=uia)
        try:
            h["app"].target = start_win
            h["ctrl"].bind_target(start_win, mode="manual")
            App.process(h["app"], h["gate"].change(), start_win, "切到记事本，查找预算，然后切到 ChatGPT，输入：预算已确认")

            uia.find_text.assert_called_once_with(301, 77, "预算")
            uia.set_value.assert_called_once_with(200, 88, "预算已确认")
            self.assertEqual([w.hwnd for w, _ in h["rebounds"]], [301, 200])
            self.assertEqual(h["app"].target.hwnd, 200)
            self.assertEqual(len(h["drv"].kbd_calls), 0)
            self.assertTrue(any("未发送" in s for s in h["statuses"]))
        finally:
            h["mon"].stop()

    def test_cross_app_preserves_literal_payload_and_named_relay(self):
        m = LocalModel()
        tok = threading.Event()
        steps = m.plan("切到记事本，输入：预算已确认，然后发周报", tok)
        self.assertEqual(steps, [Action("switch_window", "记事本"), Action("type", "预算已确认，然后发周报")])
        relay_steps = m.plan("让 ChatGPT 帮我上传一下github", tok)
        self.assertEqual(relay_steps[0], Action("switch_window", "ChatGPT"))
        self.assertEqual(relay_steps[1].op, "draft_message")
        self.assertIn("GitHub", relay_steps[1].value)

    def test_manual_pin_vs_foreground_follow_and_exclude_pilot_popups(self):
        np_w = WindowInfo(301, 77, "笔记 - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        cg_w = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        pilot_w = WindowInfo(900, os.getpid(), "Live Pilot", "TkTopLevel", False, "python.exe", "", "other", "Live Pilot")
        popup_w = WindowInfo(901, 55, "PopupHost", "Xaml_WindowedPopupClass", False, "explorer.exe", "", "other", "PopupHost")

        self.assertEqual(resolve_open_window("Pilot", [pilot_w, cg_w]).status, "blocked")
        res = resolve_open_window("ChatGPT", [pilot_w, popup_w, cg_w])
        self.assertEqual(res.status, "matched")
        self.assertEqual(res.window.hwnd, 200)

        # Follow mode follows latest valid work window naturally
        uia = Mock()
        uia.inspect_window.return_value = {"ok": True, "has_value_pattern": True, "input_candidates_count": 1, "unique_writable_input_empty": True}
        uia.set_value.return_value = {"ok": True, "verified": True}
        h = _make_harness([np_w, cg_w], fg=200, uia=uia)
        try:
            start_np = App._target_from_window_info(h["app"], np_w)
            h["app"].target = start_np
            h["ctrl"].bind_target(start_np, mode="follow")
            h["ctrl"].resolve_initial_work_window = Mock(return_value=cg_w)
            App.process(h["app"], h["gate"].change(), start_np, "让他帮我上传一下github。")
            self.assertEqual(h["app"].target.hwnd, 200)
            uia.set_value.assert_called_once_with(200, 88, unittest.mock.ANY)

            # Manual mode stays pinned to Notepad even when ChatGPT becomes foreground!
            uia.set_value.reset_mock()
            h["ctrl"].bind_target(start_np, mode="manual")
            h["app"].target = start_np
            h["ctrl"].resolve_initial_work_window = Mock(return_value=cg_w)
            App.process(h["app"], h["gate"].change(), start_np, "输入：留在记事本")
            uia.set_value.assert_called_once_with(301, 77, "留在记事本")
        finally:
            h["mon"].stop()

    def test_duplicate_windows_disambiguate_and_continue_followups(self):
        np1 = WindowInfo(301, 71, "预算.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        np2 = WindowInfo(302, 72, "周报.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        cg = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        uia = Mock()
        uia.find_text.return_value = {"ok": True, "bbox_client": [10, 10, 100, 30]}
        uia.inspect_window.return_value = {"ok": True, "has_value_pattern": True, "input_candidates_count": 1, "unique_writable_input_empty": True}
        uia.set_value.return_value = {"ok": True, "verified": True}

        h = _make_harness([np1, np2, cg], fg=999, uia=uia)
        try:
            h["app"].target = App._target_from_window_info(h["app"], cg)
            h["ctrl"].bind_target(h["app"].target, mode="manual")
            App.process(h["app"], h["gate"].change(), h["app"].target, "切到记事本，查找预算，然后切到 ChatGPT，输入：预算已确认")
            self.assertEqual(len(h["ambiguous"]), 1)
            self.assertEqual(len(h["ambiguous"][0][0]), 2)
            self.assertEqual(len(h["app"].pending_followups), 3)
            uia.find_text.assert_not_called()
            uia.set_value.assert_not_called()

            # Simulate user picking whichever choice corresponds to "预算.txt - 记事本"
            choices = h["ambiguous"][0][0]
            self.assertEqual({c.hwnd for c in choices}, {301, 302})
            budget_idx = next(i for i, c in enumerate(choices, start=1) if "预算" in c.title)
            App.process(h["app"], h["gate"].change(), h["app"].target, f"选{budget_idx}")
            uia.find_text.assert_called_once_with(301, 71, "预算")
            uia.set_value.assert_called_once_with(200, 88, "预算已确认")
        finally:
            h["mon"].stop()

    def test_cancel_stale_target_and_missing_window_never_hit_wrong_window(self):
        np_w = WindowInfo(301, 77, "记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        cg_w = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        uia = Mock()
        h = _make_harness([np_w, cg_w], fg=999, uia=uia)
        try:
            start_t = App._target_from_window_info(h["app"], cg_w)
            h["app"].target = start_t
            # 1. Missing target stops before find_text / type!
            App.process(h["app"], h["gate"].change(), start_t, "切到不存在的应用，查找预算，然后输入：不能执行")
            uia.find_text.assert_not_called()
            uia.set_value.assert_not_called()

            # 2. Stale PID before switch stops cleanly!
            h["drv"].pids[301] = 99999
            App.process(h["app"], h["gate"].change(), start_t, "切到记事本，查找预算")
            uia.find_text.assert_not_called()

            # 3. Cancelled token during confirm dialog never calls set_value!
            h["drv"].pids[301] = 77
            tok = h["gate"].change()
            def _cancel_in_confirm(_t, _d, _p):
                h["gate"].change()
                raise Cancelled
            h2 = _make_harness([np_w, cg_w], fg=999, uia=Mock(inspect_window=Mock(return_value={"ok": True, "has_value_pattern": True, "input_candidates_count": 1, "unique_writable_input_empty": True})), ask_confirm=_cancel_in_confirm)
            try:
                tok2 = h2["gate"].change()
                App.process(h2["app"], tok2, start_t, "输入：不能写入")
                h2["uia"].set_value.assert_not_called()
            finally:
                h2["mon"].stop()
        finally:
            h["mon"].stop()


class Scenario3DecoupledUiaAndSafetyTests(unittest.TestCase):
    def test_unrelated_fg_or_pilot_popup_does_not_block_targeted_click_or_scroll(self):
        cg_w = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        h = _make_harness([cg_w], fg=999, focus=0, ask_desktop_auth=lambda *a: True)
        try:
            ctrl = h["ctrl"]
            actor = Mock(t=Target(200, 88, "ChatGPT", "Chrome_WidgetWin_1"))
            actor.perform.side_effect = ControlActionError("miss", {"error": "uia_control_not_found"})
            ctrl._locate_visual_target = Mock(return_value=((150, 160), (110, 140, 190, 180), _make_frame(fg=999, focus=0, fp="b1"), "winrt_ocr"))
            ctrl.capture_observed_frame = Mock(return_value=_make_frame(fg=777, focus=0, fp="b2"))

            _, r_click = ctrl.execute_step(actor, Action("click", "自绘按钮"), h["gate"].change())
            self.assertEqual(r_click["status"], "clicked_independent")
            self.assertTrue(r_click["verified"])
            self.assertEqual(len(h["direct"].clicks), 1)
            self.assertEqual(len(h["drv"].kbd_calls), 0)

            actor.perform.side_effect = ControlActionError("no scroll", {"error": "uia_scroll_unsupported"})
            ctrl.capture_observed_frame = Mock(side_effect=[
                _make_frame(fg=777, focus=0, fp="s1"),
                _make_frame(fg=555, focus=0, fp="s1"),
                _make_frame(fg=444, focus=0, fp="s2"),
            ])
            _, r_scr = ctrl.execute_step(actor, Action("scroll", "下"), h["gate"].change())
            self.assertEqual(r_scr["status"], "scrolled_independent")
            self.assertEqual(len(h["direct"].wheels), 1)
            self.assertEqual(len(h["drv"].kbd_calls), 0)
        finally:
            h["mon"].stop()

    def test_keyboard_fallback_blocked_in_background_or_unknown_focus(self):
        cg_w = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        for fg, focus, expect_kbd in ((999, 201, False), (200, 0, False), (200, 201, True)):
            with self.subTest(fg=fg, focus=focus):
                uia = Mock()
                uia.inspect_window.return_value = {"ok": True, "has_value_pattern": False, "input_candidates_count": 0}
                h = _make_harness([cg_w], fg=fg, focus=focus, uia=uia, ask_desktop_auth=lambda *a: True)
                try:
                    actor = h["app"]._make_actor(App._target_from_window_info(h["app"], cg_w))
                    _, res = h["ctrl"].execute_step(actor, Action("type", "预算已确认"), h["gate"].change())
                    if expect_kbd:
                        self.assertEqual(res["status"], "typed_sendinput")
                        self.assertGreater(len(h["drv"].kbd_calls), 0)
                        self.assertEqual(len(h["auths"]), 1)
                    else:
                        self.assertEqual(res["status"], "draft_retained")
                        self.assertFalse(res["filled"])
                        self.assertEqual(len(h["drv"].kbd_calls), 0)
                        self.assertEqual(len(h["auths"]), 0)
                finally:
                    h["mon"].stop()

    def test_unknown_uia_set_value_stops_with_zero_retry_and_zero_sendinput(self):
        cg_w = WindowInfo(200, 88, "ChatGPT", "Chrome_WidgetWin_1", False, "chatgpt.exe", "", "chat", "ChatGPT")
        uia = Mock()
        uia.inspect_window.return_value = {"ok": True, "has_value_pattern": True, "input_candidates_count": 1, "unique_writable_input_empty": True}
        uia.set_value.return_value = {"ok": False, "error": "uia_set_value_unknown", "outcome_unknown": True}
        h = _make_harness([cg_w], fg=200, focus=201, uia=uia, ask_desktop_auth=lambda *a: True)
        try:
            h["app"].target = App._target_from_window_info(h["app"], cg_w)
            App.process(h["app"], h["gate"].change(), h["app"].target, "输入：预算已确认")
            self.assertEqual(uia.set_value.call_count, 1)
            self.assertEqual(len(h["drv"].kbd_calls), 0)
            self.assertEqual(len(h["auths"]), 0)
            self.assertTrue(any(st == "unknown_no_retry" for _, _, st, _ in h["drafts"]))
        finally:
            h["mon"].stop()

    def test_explorer_uia_worker_never_retries_mutating_commands(self):
        worker = ExplorerUiaWorker()
        calls = []

        def _make_fake_proc():
            proc = Mock()
            proc.poll.return_value = None
            proc.stdin = io.StringIO()
            proc.stdout = Mock()
            proc.stdout.readline.return_value = ""  # Simulate EOF/crash after write!
            proc.stderr = io.StringIO()
            calls.append(proc)
            return proc

        def _start():
            worker._proc = _make_fake_proc()

        with patch.object(worker, "_ensure_started_locked", side_effect=_start), patch.object(worker, "_close_locked"):
            res = worker.call({"cmd": "uia_set_value", "hwnd": 1, "pid": 2, "value": "hi"})
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("outcome_unknown"))
        self.assertEqual(len(calls), 1)  # ZERO silent retry!

        calls.clear()
        with patch.object(worker, "_ensure_started_locked", side_effect=_start), patch.object(worker, "_close_locked"):
            with self.assertRaises(RuntimeError):
                worker.call({"cmd": "uia_inspect_window", "hwnd": 1, "pid": 2})
        self.assertEqual(len(calls), 2)  # Read-only may retry once!

    def test_tk_draft_tab_and_show_choices_preserves_followups(self):
        import tkinter as tk
        from tkinter import ttk
        root = tk.Tk()
        root.withdraw()
        try:
            app = App.__new__(App)
            app.root = root
            app.choice_bar = tk.Frame(root)
            app.history = tk.Text(root)
            app.history.pack()
            app.tabs = ttk.Notebook(root)
            p1, p2, p3 = tk.Frame(app.tabs), tk.Frame(app.tabs), tk.Frame(app.tabs)
            app.tabs.add(p1, text="临时便笺")
            app.tabs.add(p2, text="文档查看器")
            app.tabs.add(p3, text="消息草稿")
            pad = tk.Text(p1)
            pad.insert("1.0", "用户原有便笺内容")
            app.draft_target_label = tk.Label(p3)
            app.draft_status_label = tk.Label(p3)
            app.draft_preview_text = tk.Text(p3, state="disabled")
            app.preview_panel = Mock()
            app.post = lambda fn, *args: fn(*args)
            app.pending_choices = None
            app.pending_choice_kind = ""
            app.pending_followups = [Action("find_text", "预算"), Action("type", "ok")]

            # _show_choices must NOT wipe pending_followups!
            c1 = WindowInfo(301, 71, "预算.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
            c2 = WindowInfo(302, 72, "周报.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
            App._show_choices(app, (c1, c2), "switch_window", "")
            self.assertEqual(len(app.pending_followups), 2)
            self.assertEqual(app.pending_choice_kind, "window")

            # _display_draft must preserve user's scratchpad text!
            App._display_draft(app, "请帮我把这个项目上传到 GitHub。", "ChatGPT", "draft_retained", "未暴露唯一输入框")
            self.assertEqual(pad.get("1.0", "end-1c"), "用户原有便笺内容")
            self.assertIn("GitHub", app.draft_preview_text.get("1.0", "end-1c"))
            self.assertEqual(app.tabs.index("current"), 2)
        finally:
            root.destroy()

    def test_cross_app_from_scratchpad_without_manual_dropdown(self):
        np_w = WindowInfo(301, 77, "预算.txt - 记事本", "Notepad", False, "notepad.exe", "", "editor", "记事本")
        uia = Mock()
        uia.find_text.return_value = {"ok": True, "bbox_client": [10, 10, 100, 30]}
        h = _make_harness([np_w], fg=999, uia=uia)
        try:
            h["app"].target = None
            App.process(h["app"], h["gate"].change(), None, "切到记事本，查找预算")
            uia.find_text.assert_called_once_with(301, 77, "预算")
            self.assertEqual(h["app"].target.hwnd, 301)
        finally:
            h["mon"].stop()

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_ps1_syntax_and_hidden_window_binding_check(self):
        ps_path = REPO_ROOT / "live_pilot/explorer_uia_worker.ps1"
        cmd = (
            "$errs=$null;$toks=$null;"
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{ps_path}',[ref]$toks,[ref]$errs);"
            "if($errs -and $errs.Count -gt 0){$errs | ForEach-Object {Write-Error $_.Message}; exit 1};"
            "Write-Output 'PS1_OK'"
        )
        proc = subprocess.run(["powershell.exe", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertIn("PS1_OK", proc.stdout)

        # Verify ExplorerUiaWorker checks class+exe on a self-created hidden HWND_MESSAGE window
        # pumping its own message loop (so cross-process UIA WM_GETOBJECT never blocks).
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        ready = threading.Event()
        holder = {}

        def _pump():
            holder["tid"] = int(kernel32.GetCurrentThreadId())
            hwnd = int(user32.CreateWindowExW(0, "STATIC", "lp_hidden_check", 0, 0, 0, 120, 40, ctypes.wintypes.HWND(-3), None, None, None))
            holder["hwnd"] = hwnd
            ready.set()
            msg = ctypes.wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if hwnd:
                user32.DestroyWindow(ctypes.wintypes.HWND(hwnd))

        t = threading.Thread(target=_pump, daemon=True)
        t.start()
        self.assertTrue(ready.wait(2.0))
        hwnd = holder["hwnd"]
        self.assertTrue(bool(hwnd))
        worker = ExplorerUiaWorker()
        try:
            bad_cls = worker.inspect_window(hwnd, os.getpid(), expected_class="WrongClass")
            self.assertFalse(bad_cls.get("ok"))
            self.assertEqual(bad_cls.get("error"), "window_binding_invalid")
            bad_exe = worker.inspect_window(hwnd, os.getpid(), expected_exe="wrong.exe")
            self.assertFalse(bad_exe.get("ok"))
            self.assertEqual(bad_exe.get("error"), "window_binding_invalid")
            my_exe, _ = get_process_image_info(os.getpid())
            ok_cls = worker.inspect_window(hwnd, os.getpid(), expected_class="Static", expected_exe=my_exe)
            self.assertTrue(ok_cls.get("ok"), ok_cls)
            self.assertEqual(ok_cls.get("input_candidates_count"), 0)
            self.assertIn("control_labels", ok_cls)
        finally:
            worker.close()
            user32.PostThreadMessageW(holder["tid"], 0x0012, 0, 0)
            t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
