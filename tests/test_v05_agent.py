"""Comprehensive unit & architecture tests for Live Pilot v0.5 (AppIndex, ToolRegistry, AgentBrain, ASR)."""

from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from live_pilot.agent_brain import AgentBrain, OllamaBrainClient
from live_pilot.app_handoff import WindowInfo
from live_pilot.app_index import AppIndex, InstalledAppEntry
from live_pilot.asr_engine import available_asr_backends
from live_pilot.assistant_local import Cancelled, Gate
from live_pilot.tool_registry import ToolRegistry, ToolResult, ToolSpec, build_default_tool_registry

GEN_DATA = json.loads((Path(__file__).parent / "data" / "generalization_cases.json").read_text(encoding="utf-8"))


class AppIndexTests(unittest.TestCase):
    def test_phonetic_confusable_10_without_hardcoded_rules(self):
        passed = 0
        for case in GEN_DATA["phonetic_confusable_10"]:
            ents = [InstalledAppEntry(name=nm, app_id=nm, source="start_apps") for nm in case["catalog"]]
            idx = AppIndex(cache_path=None, scanner=lambda e=ents: e, window_enumerator=lambda: [])
            hits = idx.search_apps(case["asr"], limit=3)
            with self.subTest(case=case["id"], asr=case["asr"], top=hits[0].name if hits else None):
                self.assertTrue(hits, f"no match for {case['asr']} in {case['catalog']}")
                self.assertEqual(hits[0].name, case["expected"])
                passed += 1
        self.assertEqual(passed, 10)

    def test_synthetic_unknown_apps_and_dynamic_hotwords(self):
        ents = [
            InstalledAppEntry(name=nm, app_id=f"id.{i}", source="desktop_lnk", exe_name=f"{nm.lower().replace(' ','')}.exe")
            for i, nm in enumerate(GEN_DATA["apps_20"])
        ]
        wins = [WindowInfo(901, 4444, "QuillForge - Doc", "CustomFrame", False, "quillforge.exe", "", "other", "QuillForge")]
        idx = AppIndex(cache_path=None, scanner=lambda: ents, window_enumerator=lambda: wins)
        hits = idx.search_apps("QuillForge")
        self.assertTrue(hits and hits[0].running and hits[0].hwnds == (901,))
        idx.record_mention("AmberMail")
        hw = idx.dynamic_hotwords(limit=30)
        self.assertIn("AmberMail", hw)
        self.assertIn("QuillForge", hw)
        cands = idx.phonetic_candidates_for_utterance("打开 anti gravity")
        self.assertTrue(any(c.name == "Antigravity" for c in cands))

    def test_launch_rejects_arbitrary_non_indexed_paths(self):
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda: [])
        ok, reason = idx.launch_app("powershell.exe -Command whoami")
        self.assertFalse(ok)
        self.assertIn("拒绝", reason)


class ToolRegistryAndBrainTests(unittest.TestCase):
    def _make_brain(self, llm_replies, *, custom_tools=None, strict_guards=True):
        ents = [InstalledAppEntry(name="ZorbaNote", app_id="z.1", source="start_apps", exe_name="zorbanote.exe", launch_target="shell:AppsFolder\\z.1")]
        idx = AppIndex(cache_path=None, scanner=lambda: ents, window_enumerator=lambda: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        if custom_tools:
            for spec in custom_tools:
                reg.register(spec)
        llm = Mock()
        llm.model = "mock-brain"
        llm.chat_with_tools.side_effect = llm_replies
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, base_max_calls=6, hard_max_calls=8, strict_guards=strict_guards)
        return brain, reg, llm

    def test_registry_covers_all_five_domains_and_validates_args(self):
        brain, reg, _ = self._make_brain([])
        names = set(reg.names())
        for required in (
            "observe_screen", "capture_region", "get_active_window", "list_windows", "inspect_window",
            "list_ui_elements", "read_screen_text", "locate_element", "locate_icon", "get_recent_actions",
            "wait_for_change", "search_apps", "search_running_apps", "launch_application", "activate_window",
            "restore_window", "minimize_window", "close_window", "switch_window", "move_pointer", "click", "double_click",
            "right_click", "scroll", "drag", "hover", "invoke_control", "select_item", "find_input_element",
            "inspect_text_field", "type_text", "press_key", "hotkey", "find_text", "search_files",
            "list_directory", "read_document", "open_file", "open_folder", "search_document_text", "reply_user",
        ):
            self.assertIn(required, names)
        res = reg.execute("capture_region", {"x0": "notanint"}, threading.Event())
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "invalid_args")
        res_u = reg.execute("nonexistent_tool", {}, threading.Event())
        self.assertEqual(res_u.status, "unknown_tool")
        # Drag clearly reports unsupported rather than injecting OS mouse
        res_d = reg.execute("drag", {"x0": 0, "y0": 0, "x1": 100, "y1": 100}, threading.Event())
        self.assertFalse(res_d.ok)
        self.assertEqual(res_d.status, "unsupported")

    def test_multi_step_tool_loop_completes_via_reply_user(self):
        replies = [
            ([{"function": {"name": "search_apps", "arguments": {"query": "ZorbaNote"}}}], "", {"wall_ms": 110}),
            ([{"function": {"name": "reply_user", "arguments": {"message": "找到了 ZorbaNote"}}}], "", {"wall_ms": 95}),
        ]
        brain, _, llm = self._make_brain(replies)
        trace = brain.run_turn("帮我查一下有没有 ZorbaNote", threading.Event())
        self.assertEqual(trace.status, "completed")
        self.assertEqual(trace.final_message, "找到了 ZorbaNote")
        self.assertEqual([s["tool"] for s in trace.steps], ["search_apps", "reply_user"])
        self.assertEqual(llm.chat_with_tools.call_count, 2)

    def test_guards_duplicate_side_effect_cycle_unknown_and_noop(self):
        click_calls = [0]
        def _fake_click(_a, _t):
            click_calls[0] += 1
            return ToolResult(True, "clicked", verified=True, side_effect=True)

        # Duplicate side-effect blocked immediately (called only once!)
        brain, _, _ = self._make_brain(
            [
                ([{"function": {"name": "click", "arguments": {"target": "保存"}}}], "", {}),
                ([{"function": {"name": "click", "arguments": {"target": "保存"}}}], "", {}),
            ],
            custom_tools=[ToolSpec("click", "mock", {"type": "object", "properties": {"target": {"type": "string"}}}, _fake_click, side_effect=True)],
        )
        tr = brain.run_turn("点保存", threading.Event())
        self.assertEqual(tr.termination_reason, "duplicate_tool_call")
        self.assertEqual(click_calls[0], 1)

        # A -> B -> A -> B cycle blocked
        noop_a = ToolSpec("noop_a", "a", {"type": "object", "properties": {}}, lambda _a, _t: ToolResult(True, "ok", verified=True))
        noop_b = ToolSpec("noop_b", "b", {"type": "object", "properties": {}}, lambda _a, _t: ToolResult(True, "ok", verified=True))
        brain_c, _, _ = self._make_brain(
            [
                ([{"function": {"name": "noop_a", "arguments": {}}}], "", {}),
                ([{"function": {"name": "noop_b", "arguments": {}}}], "", {}),
                ([{"function": {"name": "noop_a", "arguments": {}}}], "", {}),
                ([{"function": {"name": "noop_b", "arguments": {}}}], "", {}),
            ],
            custom_tools=[noop_a, noop_b],
        )
        tr_c = brain_c.run_turn("循环", threading.Event())
        self.assertEqual(tr_c.termination_reason, "action_cycle")

        # outcome_unknown stops immediately with ZERO retry
        unk = ToolSpec("mut", "m", {"type": "object", "properties": {}}, lambda _a, _t: ToolResult(False, "unverified", side_effect=True, outcome_unknown=True, error="未知"), side_effect=True)
        brain_u, _, _ = self._make_brain(
            [([{"function": {"name": "mut", "arguments": {}}}], "", {})],
            custom_tools=[unk],
        )
        tr_u = brain_u.run_turn("写入", threading.Event())
        self.assertEqual(tr_u.termination_reason, "outcome_unknown")
        self.assertEqual(tr_u.status, "stopped")

        # Cancelled token aborts before LLM call
        tok = threading.Event()
        tok.set()
        brain_x, _, llm_x = self._make_brain([])
        tr_x = brain_x.run_turn("取消", tok)
        self.assertEqual(tr_x.status, "cancelled")
        llm_x.chat_with_tools.assert_not_called()

    def test_memory_compression_bounds_turns(self):
        brain, _, _ = self._make_brain([])
        for i in range(12):
            brain._turns.append({"role": "user", "content": f"msg-{i}"})
        brain._compress_memory()
        self.assertLessEqual(len(brain._turns), 6)
        self.assertIn("msg-", brain._summary)

    def test_asr_backend_discovery_has_sensevoice_baseline(self):
        avail = available_asr_backends()
        self.assertIn("sensevoice", avail)

    def test_running_windows_requests_minimized_and_scroll_uses_notches(self):
        captured = {}
        def _enum(**kw):
            captured.update(kw)
            return [WindowInfo(555, 888, "DemoMinApp", "Custom", True, "demo.exe", "", "other", "DemoMinApp")]
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=_enum)
        wins = idx.running_windows()
        self.assertTrue(captured.get("include_minimized"))
        self.assertEqual(wins[0].hwnd, 555)

        sa = Mock()
        sa.active_target = None
        sa.run_command.return_value = Mock(status="scrolled", verified=True, delivery="post_message", message="ok")
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        res = reg.execute("scroll", {"direction": "down", "notches": 3}, threading.Event())
        self.assertTrue(res.ok)
        self.assertEqual(sa.run_command.call_args.args[0].notches, 3)

    def test_close_window_blocks_self_and_animates_pilot_pointer(self):
        from unittest.mock import patch
        win = WindowInfo(777, 9999, "TempCloseApp", "TkTopLevel", False, "temp.exe", "", "other", "TempCloseApp")
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [win])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(
            app_index=idx,
            screen_agent=sa,
            uia=Mock(),
            grounder=Mock(),
            recent_actions_getter=lambda: [],
            exclude_hwnds_getter=lambda: {777},
        )
        blocked = reg.execute("close_window", {"hwnd": 777}, threading.Event())
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.status, "blocked_self")

        reg2 = build_default_tool_registry(
            app_index=idx,
            screen_agent=sa,
            uia=Mock(),
            grounder=Mock(),
            recent_actions_getter=lambda: [],
        )
        with patch("live_pilot.tool_registry.get_window_rect", return_value=(100, 100, 500, 400)), \
             patch("live_pilot.tool_registry.close_window_hwnd", return_value=(True, "closed")):
            ok_res = reg2.execute("close_window", {"query": "TempCloseApp"}, threading.Event())
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.status, "closed")
        self.assertEqual(ok_res.data["delivery"], "wm_close")
        self.assertFalse(ok_res.data["system_mouse_injected"])
        sa.on_point.assert_called_once()
        self.assertEqual(sa.on_point.call_args.args[0], 478)
        self.assertEqual(sa.on_point.call_args.args[1], 118)

    def test_v052_dedup_dictation_truncation_duplicate_launch_and_steering(self):
        from unittest.mock import patch
        from live_pilot.tool_registry import CORE_TOOL_NAMES

        # 1. Multi-source dedup merges same product while keeping distinct editions/versions & alt targets
        ents = [
            InstalledAppEntry(name="Antigravity", app_id="a1", source="start_apps", launch_target="shell:AppsFolder\\a1"),
            InstalledAppEntry(name="Antigravity", app_id="a1.lnk", source="start_menu_lnk", exe_name="antigravity.exe", launch_target="C:\\a.lnk"),
            InstalledAppEntry(name="Antigravity IDE", app_id="a2", source="start_apps", exe_name="antigravity ide.exe", launch_target="shell:AppsFolder\\a2"),
            InstalledAppEntry(name="微信开发者工具", app_id="wx1", source="start_apps", exe_name="微信开发者工具.exe", launch_target="shell:AppsFolder\\wx1"),
        ]
        # 2. >16 windows triggers windows_truncated=True while list_windows still finds window #18!
        wins = [
            WindowInfo(200 + i, 2000 + i, f"Win{i:02d}" if i != 17 else "DeepWindow18", "Custom", i % 2 == 0, f"w{i}.exe", "", "other", f"App{i:02d}" if i != 17 else "DeepWindow18")
            for i in range(18)
        ]
        wins[0] = WindowInfo(200, 2000, "Antigravity Workspace", "Custom", False, "antigravity.exe", "", "ide", "Antigravity")
        idx = AppIndex(cache_path=None, scanner=lambda: ents, window_enumerator=lambda **kw: wins)

        hits_ag = idx.search_apps("Antigravity", limit=5)
        names_ag = [h.name for h in hits_ag]
        self.assertEqual(names_ag.count("Antigravity"), 1)
        self.assertIn("Antigravity IDE", names_ag)
        self.assertTrue(hits_ag[0].alt_launch_targets)
        # Running app hides launch_target in compact dict so model prefers activate_window
        self.assertNotIn("launch_target", hits_ag[0].to_compact_dict())

        # Chinese verb+app concatenation recalls cleanly
        zh_cands = idx.phonetic_candidates_for_utterance("关掉微信开发者工具")
        self.assertTrue(zh_cands and zh_cands[0].name == "微信开发者工具")

        # Literal dictation NEVER surfaces app phonetic candidates
        self.assertEqual(idx.phonetic_candidates_for_utterance("输入：Antigravity"), [])

        # Duplicate-launch guard reuses existing open window instead of spawning a second instance
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        self.assertIn("clear_annotations", reg.names())
        self.assertEqual(len(reg.to_ollama_tools(CORE_TOOL_NAMES)), len(CORE_TOOL_NAMES))

        with patch("live_pilot.tool_registry.activate_window_hwnd", return_value=True) as m_act, \
             patch.object(idx, "launch_app") as m_launch:
            res_reuse = reg.execute("launch_application", {"launch_target": "shell:AppsFolder\\a1", "name": "Antigravity"}, threading.Event())
        self.assertTrue(res_reuse.ok)
        self.assertEqual(res_reuse.status, "reused_existing_window")
        m_act.assert_called_once()
        m_launch.assert_not_called()

        # >16 windows context sets windows_truncated=True and list_windows finds window #18
        llm = Mock()
        llm.model = "mock-brain"
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, tool_subset=CORE_TOOL_NAMES)
        _env, diag = brain._build_env_context("把 DeepWindow18 切到前台")
        self.assertTrue(diag["windows_truncated"])
        self.assertEqual(diag["total_open_windows"], 18)
        lw = reg.execute("list_windows", {"query": "DeepWindow18"}, threading.Event())
        self.assertTrue(lw.ok and lw.data["count"] == 1 and lw.data["windows"][0]["hwnd"] == 217)

        # Superseded steering_revision discards delayed LLM response without executing tool!
        called = [0]
        reg.register(ToolSpec("probe_act", "p", {"type": "object", "properties": {}}, lambda _a, _t: (called.__setitem__(0, called[0] + 1) or ToolResult(True, "ok", verified=True))))
        def _slow_llm(*_a, **_kw):
            brain._steering_revision += 1  # Simulate newer user utterance arriving mid-inference!
            return ([{"function": {"name": "probe_act", "arguments": {}}}], "", {"wall_ms": 50})
        llm.chat_with_tools.side_effect = _slow_llm
        tr_sup = brain.run_turn("旧指令", threading.Event())
        self.assertEqual(tr_sup.status, "cancelled")
        self.assertEqual(called[0], 0)

    def test_win64_sendinput_struct_size_and_no_hallucinated_done(self):
        import ctypes, sys
        from live_pilot.task_controller import _INPUT
        if sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(_INPUT), 40)

        # Anti-hallucination: failed side-effect + LLM claiming "已完成" must return failed!
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        llm = Mock()
        llm.model = "mock-brain"
        llm.chat_with_tools.side_effect = [
            ([{"function": {"name": "activate_window", "arguments": {"query": "NonExistentApp"}}}], "", {"wall_ms": 10}),
            ([], "我已在 NonExistentApp 中完成了操作。", {"wall_ms": 10}),
            ([], "我已在 NonExistentApp 中完成了操作。", {"wall_ms": 10}),
        ]
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm)
        tr = brain.run_turn("打开 NonExistentApp", threading.Event())
        self.assertEqual(tr.status, "failed")
        self.assertEqual(tr.termination_reason, "tool_failed_no_hallucinated_done")
        self.assertIn("未能完成", tr.final_message)


class RouteBVisualMouseTests(unittest.TestCase):
    def test_mouse_input_struct_size_and_extrainfo_tag(self):
        import ctypes, sys
        from live_pilot.input_monitor import PILOT_INPUT_EXTRA_INFO, PhysicalInputMonitor
        from live_pilot.visual_mouse import (
            MOUSEEVENTF_ABSOLUTE,
            MOUSEEVENTF_MOVE,
            MOUSEEVENTF_MOVE_NOCOALESCE,
            MOUSEEVENTF_VIRTUALDESK,
            _MOUSE_INPUT_STRUCT,
            _make_mouse_input,
        )

        if sys.platform == "win32" and ctypes.sizeof(ctypes.c_void_p) == 8:
            self.assertEqual(ctypes.sizeof(_MOUSE_INPUT_STRUCT), 40)

        ev = _make_mouse_input(1000, 2000, MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_ABSOLUTE)
        self.assertEqual(ev.type, 0)
        self.assertEqual(int(ev.u.mi.dwExtraInfo) & 0xFFFFFFFF, PILOT_INPUT_EXTRA_INFO)

        # Tagged Pilot events are ignored as user activity; untagged physical events trigger user count!
        mon = PhysicalInputMonitor(install_hooks=False)
        mon.start()
        self.assertFalse(mon.inject_test_event(kind="mouse", category="move", injected=True, extra_info=PILOT_INPUT_EXTRA_INFO, pt_xy=(100, 100)))
        self.assertEqual(mon.snapshot().total_user_events, 0)
        self.assertEqual(mon.snapshot().total_pilot_events, 1)
        self.assertTrue(mon.inject_test_event(kind="mouse", category="move", injected=False, extra_info=0, pt_xy=(140, 140)))
        self.assertEqual(mon.snapshot().total_user_events, 1)

    def test_yield_on_physical_mouse_and_drag_leftup_cleanup(self):
        from unittest.mock import patch
        from live_pilot.input_monitor import PhysicalInputMonitor
        from live_pilot.visual_mouse import MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, SkydiveVisualMouseDriver

        mon = PhysicalInputMonitor(install_hooks=False, idle_threshold_ms=0.0)
        mon.start()
        sent_flags = []

        def _fake_send(inputs):
            for inp in inputs:
                f = int(inp.u.mi.dwFlags)
                sent_flags.append(f)
                # Simulate user physically moving mouse right after LEFTDOWN during drag!
                if f == MOUSEEVENTF_LEFTDOWN:
                    mon.inject_test_event(kind="mouse", category="move", injected=False, extra_info=0, pt_xy=(500, 500))
            return (len(inputs), 0)

        drv = SkydiveVisualMouseDriver(input_monitor=mon, idle_wait_s=0.05)
        with patch.object(drv, "_send", side_effect=_fake_send), \
             patch("live_pilot.visual_mouse._target_root_at", return_value=(0, 0)), \
             patch("live_pilot.visual_mouse.get_cursor_pos", return_value=(100, 100)):
            res = drv.drag(100, 100, 400, 400, token=threading.Event(), steps=6)

        self.assertFalse(res.ok)
        self.assertEqual(res.status, "yielded")
        self.assertTrue(res.yielded)
        self.assertIn(MOUSEEVENTF_LEFTDOWN, sent_flags)
        self.assertEqual(sent_flags[-1], MOUSEEVENTF_LEFTUP)

    def test_extract_ocr_elements_winrt_word_rects_and_scaling(self):
        from live_pilot.visual_mouse import extract_ocr_elements_with_xy

        winrt_ocr = {
            "ok": True,
            "width": 1280,
            "height": 800,
            "lines": [
                {"text": "Bottom Button", "words": [{"text": "Bottom", "x": 100, "y": 700, "w": 80, "h": 20}, {"text": "Button", "x": 190, "y": 700, "w": 70, "h": 20}]},
                {"text": "Search bar", "words": [{"text": "Search", "x": 200, "y": 50, "w": 100, "h": 24}, {"text": "bar", "x": 310, "y": 50, "w": 40, "h": 24}]},
                {"text": "LegacyBBox", "bbox": [10, 20, 90, 40]},
            ],
        }
        elems = extract_ocr_elements_with_xy(winrt_ocr, origin_x=10, origin_y=20, frame_width=2560, frame_height=1600)
        self.assertEqual(len(elems), 3)
        # Sorted top-to-bottom: LegacyBBox (y=60->80), Search bar (y=62->144), Bottom Button
        self.assertEqual(elems[0]["text"], "LegacyBBox")
        self.assertEqual(elems[0]["xy"], [10 + 100, 20 + 60])
        self.assertEqual(elems[1]["text"], "Search bar")
        self.assertEqual(elems[1]["xy"], [10 + 550, 20 + 124])
        self.assertEqual(elems[2]["text"], "Bottom Button")

    def test_observe_screen_and_atomic_type_text_in_visual_mode(self):
        from unittest.mock import patch
        from live_pilot.screen_agent import ScreenFrame, WindowTargetSnapshot
        from live_pilot.tool_registry import CORE_TOOL_NAMES
        from PIL import Image

        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.gate = Gate()
        sa.is_user_idle = lambda: True
        sa.authorize_keyboard_fn = lambda _t, _s, _sc: True
        sa.capture_fn.return_value = ScreenFrame(
            image=Image.new("RGB", (800, 600)),
            jpeg_bytes=b"fake",
            width=800,
            height=600,
            origin_x=0,
            origin_y=0,
        )
        snap = WindowTargetSnapshot(hwnd=123, pid=456, title="Test", cls="Test", exe_name="test.exe", app_category="other", display_app_name="Test", client_rect_screen=(0, 0, 800, 600), window_rect=(0, 0, 800, 600), dpi=96)
        sa._current_target_snapshot = Mock(return_value=snap)
        sa.executor.type_text.return_value = Mock(ok=True, delivery="keyboard_sendinput", reason="")

        grounder = Mock()
        grounder.ocr.recognize.return_value = {
            "ok": True, "width": 800, "height": 600,
            "lines": [{"text": "Address", "words": [{"text": "Address", "x": 100, "y": 40, "w": 80, "h": 20}]}],
        }
        vm = Mock()
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], visual_mouse=vm)

        self.assertEqual(len(CORE_TOOL_NAMES), 25)
        self.assertEqual(len(reg.to_ollama_tools(CORE_TOOL_NAMES)), 25)
        # type_text schema has no submit_enter bundling!
        tt_props = reg.get("type_text").parameters["properties"]
        self.assertNotIn("submit_enter", tt_props)

        obs = reg.execute("observe_screen", {"include_ocr": True}, threading.Event())
        self.assertTrue(obs.ok)
        self.assertEqual(obs.data["elements"], [{"text": "Address", "xy": [140, 50], "bbox": [100, 40, 180, 60]}])

        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 123, "focus_hwnd": 123}):
            tr = reg.execute("type_text", {"text": "Google Earth"}, threading.Event())
        self.assertTrue(tr.ok)
        self.assertEqual(tr.status, "typed")
        sa.executor.type_text.assert_called_once()
        self.assertTrue(sa.executor.type_text.call_args.kwargs["allow_overwrite_selected"])

        # as_draft=True in visual mode also types atomically into focused input (never auto-sends Enter!)
        sa.executor.type_text.reset_mock()
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 123, "focus_hwnd": 123}):
            td = reg.execute("type_text", {"text": "已解决", "as_draft": True}, threading.Event())
        self.assertTrue(td.ok)
        self.assertEqual(td.status, "draft_typed")
        self.assertTrue(td.data["as_draft"])
        sa.executor.type_text.assert_called_once()

    def test_anchor_restore_and_overlay_only_move(self):
        from unittest.mock import patch
        from live_pilot.input_monitor import PhysicalInputMonitor
        from live_pilot.visual_mouse import (
            MOUSEEVENTF_LEFTDOWN,
            MOUSEEVENTF_LEFTUP,
            SkydiveVisualMouseDriver,
        )

        mon = PhysicalInputMonitor(install_hooks=False, idle_threshold_ms=0.0)
        mon.start()
        points = []
        sent_batches = []
        drv = SkydiveVisualMouseDriver(
            input_monitor=mon,
            idle_wait_s=0.05,
            on_point=lambda x, y, st, lbl, _bb: points.append((x, y, st)),
        )
        self.assertTrue(drv.restore_anchor)
        with patch.object(drv, "_send", side_effect=lambda ins: (sent_batches.append([int(i.u.mi.dwFlags) for i in ins]) or (len(ins), 0))), \
             patch("live_pilot.visual_mouse._target_root_at", return_value=(0, 0)), \
             patch("live_pilot.visual_mouse.get_cursor_pos", return_value=(1200, 300)):
            # move_abs moves ONLY overlay pointer, ZERO SendInput calls!
            rm = drv.move_abs(400, 500, token=threading.Event())
            self.assertTrue(rm.ok)
            self.assertEqual(len(sent_batches), 0)
            self.assertTrue(points and points[-1][:2] == (400, 500))

            # click_at atomically sends [move(target), down, up, move(anchor)] restoring OS cursor!
            rc = drv.click_at(600, 700, token=threading.Event())
            self.assertTrue(rc.ok)
            self.assertTrue(rc.restored)
            self.assertEqual(len(sent_batches), 1)
            flags = sent_batches[0]
            self.assertEqual(len(flags), 4)
            self.assertEqual(flags[1], MOUSEEVENTF_LEFTDOWN)
            self.assertEqual(flags[2], MOUSEEVENTF_LEFTUP)
            self.assertEqual(flags[0], flags[3])  # Both are abs virtual-desktop move (target -> anchor)


class CloudBrainAndSettingsTests(unittest.TestCase):
    def test_settings_roundtrip_and_openai_message_conversion(self):
        import tempfile
        from live_pilot.cloud_brain import (
            BrainSettings,
            OpenAICompatBrainClient,
            _to_openai_messages,
            load_settings,
            save_settings,
        )

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "settings.json"
            s = BrainSettings(
                provider="cloud",
                api_base="https://api.deepseek.com/v1",
                api_key="sk-secret-test-key-123456",
                cloud_model="deepseek-chat",
                vision_enabled=False,
                restore_anchor=True,
            )
            save_settings(s, p)
            loaded = load_settings(p)
            self.assertEqual(loaded.provider, "cloud")
            self.assertEqual(loaded.cloud_model, "deepseek-chat")
            self.assertEqual(loaded.api_key, "sk-secret-test-key-123456")
            self.assertNotIn("sk-secret", json.dumps(loaded.redacted_summary()))

        cli = OpenAICompatBrainClient(api_base="https://api.deepseek.com/v1", api_key="sk-secret-123456", model="deepseek-chat")
        self.assertNotIn("sk-secret-123456", cli._sanitize_error("bad key sk-secret-123456 rejected"))

        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "search_apps", "arguments": {"query": "Edge"}}}]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'},
            {"role": "user", "content": [{"type": "text", "text": "看屏"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}}]},
        ]
        # Pure text (DeepSeek) strips image_url parts cleanly!
        oai_txt = _to_openai_messages(msgs, supports_vision=False)
        self.assertEqual(oai_txt[0]["tool_calls"][0]["id"], "c1")
        self.assertEqual(oai_txt[0]["tool_calls"][0]["function"]["arguments"], '{"query": "Edge"}')
        self.assertEqual(oai_txt[1]["tool_call_id"], "c1")
        self.assertEqual(oai_txt[2]["content"], "看屏")
        # Vision mode keeps image_url parts intact!
        oai_vis = _to_openai_messages(msgs, supports_vision=True)
        self.assertIsInstance(oai_vis[2]["content"], list)

    def test_recovery_nudge_lets_model_retry_once_after_not_found(self):
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        reg.register(ToolSpec("fake_win_key", "press win", {"type": "object", "properties": {}}, lambda _a, _t: ToolResult(True, "hotkey", verified=True, side_effect=True), side_effect=True))

        llm = Mock()
        llm.model = "mock-cloud"
        llm.supports_vision = False
        llm.chat_with_tools.side_effect = [
            ([{"id": "c1", "function": {"name": "activate_window", "arguments": {"query": "StartMenu"}}}], "", {"wall_ms": 20}),
            ([], "找不到 StartMenu。", {"wall_ms": 20}),  # Triggers 1-time recovery nudge!
            ([{"id": "c2", "function": {"name": "fake_win_key", "arguments": {}}}], "", {"wall_ms": 20}),
            ([], "已按 Win 键打开开始菜单。", {"wall_ms": 20}),
        ]
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm)
        tr = brain.run_turn("打开开始菜单", threading.Event())
        self.assertEqual(tr.status, "completed")
        self.assertEqual([s["tool"] for s in tr.steps], ["activate_window", "fake_win_key"])

    def test_agent_brain_calls_openai_compat_client_signature(self):
        from unittest.mock import patch
        from live_pilot.cloud_brain import OpenAICompatBrainClient

        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        cli = OpenAICompatBrainClient(api_base="https://api.deepseek.com/v1", api_key="sk-test", model="deepseek-chat")
        fake_http = {
            "choices": [{"message": {"content": "好的，已就绪。", "tool_calls": []}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        with patch.object(cli, "_post_json", return_value=fake_http) as m_post:
            brain = AgentBrain(registry=reg, app_index=idx, llm_client=cli)
            tr = brain.run_turn("你好", threading.Event())
        self.assertEqual(tr.status, "completed")
        self.assertEqual(tr.final_message, "好的，已就绪。")
        m_post.assert_called_once()

    def test_all_operations_warn_after_30_instead_of_stopping(self):
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        calls = {"obs": 0, "key": 0}
        reg.register(ToolSpec("observe_screen", "mock obs", {"type": "object", "properties": {"include_ocr": {"type": "boolean"}}}, lambda _a, _t: (calls.__setitem__("obs", calls["obs"] + 1) or ToolResult(True, "observed", verified=True))))
        reg.register(ToolSpec("press_key", "mock key", {"type": "object", "properties": {"key": {"type": "string"}}}, lambda _a, _t: (calls.__setitem__("key", calls["key"] + 1) or ToolResult(True, "hotkey", verified=True, side_effect=True)), side_effect=True))

        warns = []
        llm = Mock()
        llm.model = "mock-cloud"
        llm.chat_with_tools.side_effect = (
            [([{"id": f"k{i}", "function": {"name": "press_key", "arguments": {"key": "enter"}}}], "", {"wall_ms": 1}) for i in range(32)]
            + [([], "全部完成。", {"wall_ms": 1})]
        )
        brain = AgentBrain(
            registry=reg,
            app_index=idx,
            llm_client=llm,
            on_warning=warns.append,
            base_max_calls=40,
            hard_max_calls=50,
            max_repeat_warn=30,
        )
        tr = brain.run_turn("连续按回车", threading.Event())
        self.assertEqual(calls["key"], 32)  # NOT stopped at 1 or 30!
        self.assertEqual(tr.status, "completed")
        self.assertEqual(len(warns), 2)     # Warned on calls #31 and #32!
        self.assertIn("31 次", warns[0])
        self.assertIn("32 次", warns[1])

        # Strict opt-in mode still blocks at 30 consecutive observe calls
        llm2 = Mock()
        llm2.model = "mock-cloud"
        llm2.chat_with_tools.side_effect = [
            ([{"id": f"c{i}", "function": {"name": "observe_screen", "arguments": {"include_ocr": True}}}], "", {"wall_ms": 1})
            for i in range(32)
        ]
        brain2 = AgentBrain(registry=reg, app_index=idx, llm_client=llm2, base_max_calls=35, hard_max_calls=40, max_consecutive_observe=30, strict_guards=True)
        tr2 = brain2.run_turn("严格模式观察", threading.Event())
        self.assertEqual(calls["obs"], 30)
        self.assertEqual(tr2.termination_reason, "duplicate_tool_call")

    def test_session_logger_captures_full_turn_and_redacts_secrets(self):
        import tempfile
        from live_pilot.session_logger import SessionLogger

        with tempfile.TemporaryDirectory() as td:
            log_dir = Path(td)
            logger = SessionLogger(log_dir=log_dir, max_file_bytes=1024 * 1024)
            logger.log("settings_change", {"api_key": "sk-1234567890abcdef", "note": "Bearer abcdefghijklmnop"})

            idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
            sa = Mock()
            sa.active_target = None
            reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
            llm = Mock()
            llm.model = "deepseek-chat"
            llm.chat_with_tools.side_effect = [
                ([{"id": "c1", "function": {"name": "search_apps", "arguments": {"query": "Edge"}}}], "", {"wall_ms": 120, "prompt_tokens": 50, "completion_tokens": 12}),
                ([], "找到了 Edge。", {"wall_ms": 80, "prompt_tokens": 60, "completion_tokens": 8}),
            ]
            brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, event_logger=logger)
            tr = brain.run_turn("帮我查一下 Edge", threading.Event(), asr_meta={"backend": "whisper", "elapsed_ms": 420.0})
            self.assertEqual(tr.status, "completed")

            events = logger.read_recent_events(limit=50)
            kinds = [e["event"] for e in events]
            for expected in ("settings_change", "user_input", "model_call", "tool_call", "turn_end"):
                self.assertIn(expected, kinds)

            raw_text = (logger.current_log_path()).read_text(encoding="utf-8")
            self.assertNotIn("sk-1234567890abcdef", raw_text)
            self.assertNotIn("abcdefghijklmnop", raw_text)
            ui_ev = next(e for e in events if e["event"] == "user_input")
            self.assertEqual(ui_ev["data"]["utterance"], "帮我查一下 Edge")
            self.assertEqual(ui_ev["data"]["source"], "voice")
            self.assertEqual(ui_ev["data"]["asr_meta"]["backend"], "whisper")
            # All turn events share one turn_id
            tids = {e["turn_id"] for e in events if e["event"] != "settings_change"}
            self.assertEqual(len(tids), 1)

    def test_empty_model_reply_never_reports_done_and_cloud_max_tokens_floor(self):
        from unittest.mock import patch
        from live_pilot.cloud_brain import OpenAICompatBrainClient

        cli = OpenAICompatBrainClient(api_base="https://api.deepseek.com", api_key="sk-test", model="deepseek-flash")
        captured = {}
        def _fake_post(body, timeout_s):
            captured.update(body)
            return {"choices": [{"finish_reason": "length", "message": {"content": "", "reasoning_content": "thinking..."}}], "usage": {"prompt_tokens": 10, "completion_tokens": 2048}}
        with patch.object(cli, "_post_json", side_effect=_fake_post):
            tcs, txt, meta = cli.chat_with_tools([{"role": "user", "content": "hi"}], [], threading.Event(), max_tokens=240)
        self.assertGreaterEqual(captured["max_tokens"], 1024)
        self.assertEqual(meta["finish_reason"], "length")
        self.assertEqual(meta["reasoning_chars"], len("thinking..."))
        self.assertEqual(tcs, [])
        self.assertEqual(txt, "")

        # AgentBrain must NEVER fabricate "已完成。" on empty response!
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        llm = Mock()
        llm.model = "deepseek-flash"
        llm.chat_with_tools.side_effect = [
            ([], "", {"wall_ms": 100, "finish_reason": "length"}),
            ([], "", {"wall_ms": 100, "finish_reason": "length"}),
        ]
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm)
        tr = brain.run_turn("帮我搜东西", threading.Event())
        self.assertEqual(tr.status, "failed")
        self.assertEqual(tr.termination_reason, "empty_model_response")
        self.assertNotEqual(tr.final_message, "已完成。")

    def test_parallel_tool_calls_keep_vision_msg_after_all_tool_responses(self):
        from live_pilot.cloud_brain import _to_openai_messages
        from live_pilot.screen_agent import ScreenFrame
        from PIL import Image

        # Direct sanitizer check: interleaved user image between tool_1 and tool_2 gets deferred!
        raw_msgs = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "function": {"name": "observe_screen", "arguments": {}}},
                {"id": "c2", "function": {"name": "launch_application", "arguments": {"name": "Edge"}}},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'},
            {"role": "user", "content": [{"type": "text", "text": "screenshot"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}}]},
            {"role": "tool", "tool_call_id": "c2", "content": '{"ok":true}'},
        ]
        fixed = _to_openai_messages(raw_msgs, supports_vision=True)
        self.assertEqual([m["role"] for m in fixed], ["assistant", "tool", "tool", "user"])
        self.assertEqual([m["tool_call_id"] for m in fixed[1:3]], ["c1", "c2"])

        # End-to-end AgentBrain check with parallel observe_screen + second tool and supports_vision=True
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [])
        reg.register(ToolSpec("observe_screen", "obs", {"type": "object", "properties": {}}, lambda _a, _t: ToolResult(True, "observed", verified=True)))
        reg.register(ToolSpec("step_two", "s2", {"type": "object", "properties": {}}, lambda _a, _t: ToolResult(True, "done", verified=True)))
        seen_msgs = []
        llm = Mock()
        llm.model = "deepseek-flash"
        llm.supports_vision = True
        def _llm(msgs, *_a, **_kw):
            seen_msgs.append(list(msgs))
            if len(seen_msgs) == 1:
                return ([
                    {"id": "a1", "function": {"name": "observe_screen", "arguments": {}}},
                    {"id": "a2", "function": {"name": "step_two", "arguments": {}}},
                ], "", {"wall_ms": 10})
            return ([], "全部完成。", {"wall_ms": 10})
        llm.chat_with_tools.side_effect = _llm
        fake_fr = ScreenFrame(image=Image.new("RGB", (64, 64)), jpeg_bytes=b"x", vlm_jpeg_bytes=b"y", width=64, height=64)
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, capture_fn=lambda: fake_fr)
        tr = brain.run_turn("并行测试", threading.Event())
        self.assertEqual(tr.status, "completed")
        roles_after_assistant = [m["role"] for m in seen_msgs[1][2:]]
        # After [system, user("并行测试")]: assistant, tool(a1), tool(a2), user(image)
        self.assertEqual(roles_after_assistant, ["assistant", "tool", "tool", "user"])

    def test_thinking_mode_params_for_deepseek_and_fallback(self):
        from unittest.mock import patch
        from live_pilot.cloud_brain import OpenAICompatBrainClient

        seen = []
        def _cap(body, timeout_s):
            seen.append(dict(body))
            return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}], "usage": {}}

        cli_dis = OpenAICompatBrainClient(api_base="https://api.deepseek.com", api_key="k", model="deepseek-flash", thinking_mode="disabled")
        with patch.object(cli_dis, "_post_json", side_effect=_cap):
            cli_dis.chat_with_tools([{"role": "user", "content": "hi"}], [], threading.Event())
        self.assertEqual(seen[-1]["thinking"], {"type": "disabled"})

        cli_low = OpenAICompatBrainClient(api_base="https://api.deepseek.com", api_key="k", model="deepseek-flash", thinking_mode="low")
        with patch.object(cli_low, "_post_json", side_effect=_cap):
            cli_low.chat_with_tools([{"role": "user", "content": "hi"}], [], threading.Event())
        self.assertEqual(seen[-1]["thinking"], {"type": "enabled"})
        self.assertEqual(seen[-1]["reasoning_effort"], "low")

        # Fallback strips thinking/reasoning_effort if gateway returns HTTP 400 unrecognized parameter
        calls = [0]
        def _reject_once(body, timeout_s):
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError("HTTP 400: unknown parameter 'reasoning_effort'")
            self.assertNotIn("reasoning_effort", body)
            self.assertNotIn("thinking", body)
            return {"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}], "usage": {}}
        with patch.object(cli_low, "_post_json", side_effect=_reject_once):
            cli_low.chat_with_tools([{"role": "user", "content": "hi"}], [], threading.Event())
        self.assertEqual(calls[0], 2)

    def test_draw_annotation_hand_drawn_ellipse_and_7s_ttl(self):
        from live_pilot.drawing_annotations import DEFAULT_ANNOTATION_COLOR, DEFAULT_ANNOTATION_TTL_S

        drawn = []
        cleared = [0]
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        reg = build_default_tool_registry(
            app_index=idx,
            screen_agent=sa,
            uia=Mock(),
            grounder=Mock(),
            recent_actions_getter=lambda: [],
            on_draw=drawn.append,
            on_clear_annotations=lambda: cleared.__setitem__(0, cleared[0] + 1),
        )
        res = reg.execute("draw_annotation", {"kind": "ellipse", "x0": 100, "y0": 200, "x1": 420, "y1": 280, "label": "地址"}, threading.Event())
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "drawn")
        self.assertEqual(len(drawn), 1)
        spec = drawn[0]
        self.assertEqual(spec["color"], DEFAULT_ANNOTATION_COLOR)
        self.assertEqual(spec["ttl_s"], DEFAULT_ANNOTATION_TTL_S)  # 7.0s default!
        self.assertGreater(len(spec["points"]), 30)

        # clear_annotations invokes overlay callback
        rc = reg.execute("clear_annotations", {}, threading.Event())
        self.assertTrue(rc.ok)
        self.assertEqual(cleared[0], 1)

    def test_locate_icon_prefers_cloud_vlm_and_falls_back_local(self):
        from unittest.mock import patch
        from live_pilot.cloud_brain import OpenAICompatBrainClient
        from live_pilot.screen_agent import ScreenFrame
        from PIL import Image

        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.capture_fn.return_value = ScreenFrame(image=Image.new("RGB", (1000, 1000)), jpeg_bytes=b"x", vlm_jpeg_bytes=b"y", width=1000, height=1000)
        sa.model.icon.return_value = (120, 340)

        cli = OpenAICompatBrainClient(api_base="https://api.deepseek.com", api_key="sk-test", model="deepseek-flash", vision_enabled=True)
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [], cloud_vision_getter=lambda: cli)

        # 1. Cloud VLM succeeds -> local qwen3-vl is NOT called!
        with patch.object(cli, "_post_json", return_value={"choices": [{"message": {"content": '{"found":true,"x":500,"y":200}'}}]}):
            res_c = reg.execute("locate_icon", {"description": "新建标签页加号"}, threading.Event())
        self.assertTrue(res_c.ok)
        self.assertEqual(res_c.data["source"], "cloud_vlm")
        self.assertEqual(res_c.data["xy"], [500, 200])
        sa.model.icon.assert_not_called()

        # 2. Cloud VLM fails -> seamlessly falls back to local qwen3-vl!
        with patch.object(cli, "_post_json", side_effect=RuntimeError("timeout")):
            res_l = reg.execute("locate_icon", {"description": "新建标签页加号"}, threading.Event())
        self.assertTrue(res_l.ok)
        self.assertEqual(res_l.data["source"], "local_vlm")
        self.assertEqual(res_l.data["xy"], [120, 340])


if __name__ == "__main__":
    unittest.main()
