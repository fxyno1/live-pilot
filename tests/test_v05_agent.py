"""Comprehensive unit & architecture tests for Live Pilot v0.5 (AppIndex, ToolRegistry, AgentBrain, ASR)."""

from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from live_pilot.paths import ROOT as REPO_ROOT, WORK_DIR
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

        self.assertEqual(len(CORE_TOOL_NAMES), 28)
        self.assertEqual(len(reg.to_ollama_tools(CORE_TOOL_NAMES)), 28)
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
        calls = {"obs": 0, "query": 0}
        reg.register(ToolSpec("observe_screen", "mock obs", {"type": "object", "properties": {"include_ocr": {"type": "boolean"}}}, lambda _a, _t: (calls.__setitem__("obs", calls["obs"] + 1) or ToolResult(True, "observed", verified=True))))
        reg.register(ToolSpec("list_windows", "mock read-only query", {"type": "object", "properties": {"query": {"type": "string"}}}, lambda _a, _t: (calls.__setitem__("query", calls["query"] + 1) or ToolResult(True, "listed", verified=True, side_effect=False)), side_effect=False))

        warns = []
        llm = Mock()
        llm.model = "mock-cloud"
        llm.chat_with_tools.side_effect = (
            [([{"id": f"q{i}", "function": {"name": "list_windows", "arguments": {"query": "doc"}}}], "", {"wall_ms": 1}) for i in range(32)]
            + [([], "全部查询完成。", {"wall_ms": 1})]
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
        tr = brain.run_turn("持续查看窗口列表", threading.Event())
        self.assertEqual(calls["query"], 32)  # Read-only queries warn after 30 instead of stopping!
        self.assertEqual(tr.status, "completed")
        self.assertEqual(len(warns), 2)       # Warned on calls #31 and #32!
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


class P0SpeedAndStateProtocolTests(unittest.TestCase):
    def test_tiled_ocr_cache_hits_on_static_and_invalidates_on_small_local_change(self):
        from PIL import Image, ImageDraw
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        tracker = DesktopStateTracker(ocr_cache_ttl_s=5.0)
        ocr_calls = [0]
        def _fake_ocr(_jpg):
            ocr_calls[0] += 1
            return {"ok": True, "width": 640, "height": 400, "lines": [{"text": f"call-{ocr_calls[0]}", "words": [{"text": f"call-{ocr_calls[0]}", "x": 20, "y": 20, "w": 60, "h": 16}]}]}
        from live_pilot.visual_mouse import extract_ocr_elements_with_xy

        img1 = Image.new("RGB", (640, 400), (240, 240, 240))
        fr1 = ScreenFrame(image=img1, jpeg_bytes=b"a", vlm_jpeg_bytes=b"v1", width=640, height=400)
        rec1, m1 = tracker.observe_and_cache(fr1, fg_hwnd=100, focus_hwnd=100, fg_title="Edge", include_ocr=True, ocr_fn=_fake_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertFalse(m1["ocr_cache_hit"])
        self.assertEqual(ocr_calls[0], 1)

        # Identical frame -> OCR cache HIT (zero extra OCR call!)
        fr2 = ScreenFrame(image=img1.copy(), jpeg_bytes=b"a", vlm_jpeg_bytes=b"v2", width=640, height=400)
        rec2, m2 = tracker.observe_and_cache(fr2, fg_hwnd=100, focus_hwnd=100, fg_title="Edge", include_ocr=True, ocr_fn=_fake_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertTrue(m2["ocr_cache_hit"])
        self.assertEqual(ocr_calls[0], 1)
        self.assertGreater(rec2.frame_id, rec1.frame_id)

        # Tiny local change (< 0.35% of full screen, simulating a 1-line dropdown / small popup!)
        # MUST invalidate cache because local tile diff exceeds 0.008!
        img3 = img1.copy()
        ImageDraw.Draw(img3).rectangle([40, 40, 96, 54], fill=(20, 20, 20))  # 56*14 / (640*400) = 0.30% global!
        fr3 = ScreenFrame(image=img3, jpeg_bytes=b"b", vlm_jpeg_bytes=b"v3", width=640, height=400)
        _rec3, m3 = tracker.observe_and_cache(fr3, fg_hwnd=100, focus_hwnd=100, fg_title="Edge", include_ocr=True, ocr_fn=_fake_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertFalse(m3["ocr_cache_hit"])
        self.assertLess(m3["global_diff"], 0.005)
        self.assertGreaterEqual(m3["max_tile_diff"], 0.008)
        self.assertEqual(ocr_calls[0], 2)

        # include_ocr=False skips OCR completely
        _rec4, m4 = tracker.observe_and_cache(fr3, fg_hwnd=100, focus_hwnd=100, fg_title="Edge", include_ocr=False, ocr_fn=_fake_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertTrue(m4["ocr_skipped"])
        self.assertEqual(ocr_calls[0], 2)

        # State revision bump invalidates cache even on identical image
        tracker.bump_state_revision("click_at")
        _rec5, m5 = tracker.observe_and_cache(fr3, fg_hwnd=100, focus_hwnd=100, fg_title="Edge", include_ocr=True, ocr_fn=_fake_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertFalse(m5["ocr_cache_hit"])
        self.assertEqual(ocr_calls[0], 3)
        tracker.close()

    def test_single_capture_same_frame_reuse_and_history_image_pruning(self):
        from PIL import Image
        from live_pilot.agent_brain import prune_history_images
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        # 1. History pruning keeps strictly the latest 2 screenshots
        msgs = [{"role": "system", "content": "sys"}]
        for i in range(4):
            msgs.append({
                "role": "user",
                "content": [
                    {"type": "text", "text": f"frame {i}"},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,IMG{i}"}},
                ],
            })
        pruned = prune_history_images(msgs, max_images=2)
        kept_imgs = [
            p["image_url"]["url"]
            for m in pruned
            if isinstance(m.get("content"), list)
            for p in m["content"]
            if p.get("type") == "image_url"
        ]
        self.assertEqual(kept_imgs, ["data:image/jpeg;base64,IMG2", "data:image/jpeg;base64,IMG3"])
        self.assertIn("历史截图已省略", pruned[1]["content"])

        # 2. Single capture feeds BOTH observe_screen OCR and vision attachment (capture_fn called ONCE!)
        cap_count = [0]
        def _cap():
            cap_count[0] += 1
            return ScreenFrame(image=Image.new("RGB", (320, 200)), jpeg_bytes=b"jpg", vlm_jpeg_bytes=b"vlm_bytes", width=320, height=200)

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.capture_fn.side_effect = _cap
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 320, "height": 200, "lines": []}
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], state_tracker=tracker)

        llm = Mock()
        llm.model = "deepseek-flash"
        llm.supports_vision = True
        llm.chat_with_tools.side_effect = [
            ([{"id": "c1", "function": {"name": "observe_screen", "arguments": {"include_ocr": True}}}], "", {"wall_ms": 20}),
            ([], "看到了。", {"wall_ms": 20}),
        ]
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, capture_fn=_cap, state_tracker=tracker, attach_initial_frame=False)
        tr = brain.run_turn("看屏幕", threading.Event())
        self.assertEqual(tr.status, "completed")
        self.assertEqual(cap_count[0], 1)  # Strictly ONE capture for both OCR + VLM!
        tracker.close()

    def test_stale_coordinate_rejected_with_input_nack_and_batch_auto_observe(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        cap_calls = [0]
        def _cap():
            cap_calls[0] += 1
            col = (20 * cap_calls[0] % 255, 100, 180)
            return ScreenFrame(image=Image.new("RGB", (1000, 800), col), jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=1000, height=800)
        sa.capture_fn.side_effect = _cap
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 1000, "height": 800, "lines": []}
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(300, 300), target_hwnd=1001, yielded=False, error="")

        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker)

        # Observe when foreground is HWND=1001
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            obs = reg.execute("observe_screen", {"include_ocr": False}, threading.Event())
        self.assertTrue(obs.ok)
        fid1 = obs.data["frame_id"]

        # Foreground switches to HWND=2002 before click_at -> MUST reject with input_nack and NEVER click!
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 2002, "focus_hwnd": 2002, "fg_pid": 2}):
            nack = reg.execute("click_at", {"x": 300, "y": 300}, threading.Event())
        self.assertFalse(nack.ok)
        self.assertEqual(nack.status, "input_nack")
        self.assertEqual(nack.data["reason"], "stale_input_context")
        vm.click_at.assert_not_called()

        # Clicking y=780 on 800px screen when hit-test is NOT a taskbar MUST be rejected!
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 2002, "focus_hwnd": 2002, "fg_pid": 2}), \
             patch("live_pilot.desktop_state.default_hit_test_window_class", return_value="Chrome_WidgetWin_1"):
            btn_nack = reg.execute("click_at", {"x": 50, "y": 780}, threading.Event())
        self.assertFalse(btn_nack.ok)
        self.assertEqual(btn_nack.status, "input_nack")
        vm.click_at.assert_not_called()

        # Genuine taskbar hit-test (`Shell_TrayWnd`) IS allowed even if foreground changed
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 2002, "focus_hwnd": 2002, "fg_pid": 2}), \
             patch("live_pilot.desktop_state.default_hit_test_window_class", return_value="Shell_TrayWnd"):
            tb_ok = reg.execute("click_at", {"x": 50, "y": 780}, threading.Event())
        self.assertTrue(tb_ok.ok)
        vm.click_at.assert_called_once()

        # Explicit stale expected_frame_id is rejected
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            tracker.record_post_action_frame(_cap(), fg_hwnd=1001, focus_hwnd=1001, fg_title="T")
            nack_fid = reg.execute("click_at", {"x": 300, "y": 300, "expected_frame_id": fid1}, threading.Event())
        self.assertFalse(nack_fid.ok)
        self.assertEqual(nack_fid.status, "input_nack")
        self.assertEqual(nack_fid.data["reason"], "stale_frame_id")

        # Batched actions [click_at, press_key] trigger ONLY ONE post-action auto_observe at end of batch!
        reg.register(ToolSpec("press_key", "k", {"type": "object", "properties": {"key": {"type": "string"}}}, lambda _a, _t: ToolResult(True, "hotkey", verified=True, side_effect=True), side_effect=True))
        before_caps = cap_calls[0]
        seen_msgs = []
        llm = Mock()
        llm.model = "deepseek-flash"
        llm.supports_vision = True
        def _llm(m, *_a, **_kw):
            seen_msgs.append(m)
            if len(seen_msgs) == 1:
                return ([
                    {"id": "b1", "function": {"name": "click_at", "arguments": {"x": 300, "y": 300}}},
                    {"id": "b2", "function": {"name": "press_key", "arguments": {"key": "enter"}}},
                ], "", {"wall_ms": 15})
            return ([], "完成。", {"wall_ms": 15})
        llm.chat_with_tools.side_effect = _llm
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, capture_fn=_cap, state_tracker=tracker, auto_observe_after_action=True, attach_initial_frame=False)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            tr = brain.run_turn("点击并回车", threading.Event())
        self.assertEqual(tr.status, "completed")
        self.assertEqual(cap_calls[0] - before_caps, 1)  # Strictly ONE auto_observe capture after entire batch!
        self.assertEqual(seen_msgs[1][-1]["role"], "user")
        self.assertIn("动作后自动回传新画面", seen_msgs[1][-1]["content"][0]["text"])
        tracker.close()

    def test_p4_analyze_logs_summarizes_new_p0_metrics(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("analyze_logs", str(REPO_ROOT / "tools/analyze_logs.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        events = [
            {"ts": "2026-12-27T10:00:00.000", "turn_id": "t1", "event": "user_input", "data": {"utterance": "搜东西", "source": "text"}},
            {"ts": "2026-12-27T10:00:01.000", "turn_id": "t1", "event": "model_call", "data": {"step": 1, "llm_ms": 800, "prompt_tokens": 3000, "tool_names": ["observe_screen"]}},
            {"ts": "2026-12-27T10:00:01.200", "turn_id": "t1", "event": "tool_call", "data": {"step": 1, "tool": "observe_screen", "ok": True, "exec_ms": 200, "ocr_cache_hit": True}},
            {"ts": "2026-12-27T10:00:02.000", "turn_id": "t1", "event": "tool_call", "data": {"step": 2, "tool": "click_at", "ok": False, "status": "input_nack", "exec_ms": 2}},
            {"ts": "2026-12-27T10:00:02.200", "turn_id": "t1", "event": "auto_observe", "data": {"step": 2, "elapsed_ms": 55.0, "screen_changed": True}},
            {"ts": "2026-12-27T10:00:03.000", "turn_id": "t1", "event": "turn_end", "data": {"status": "completed", "steps_count": 2, "elapsed_ms": 3000, "termination_reason": "reply_user"}},
        ]
        s = mod.summarize_events(events)
        self.assertEqual(s["observe_calls"], 1)
        self.assertEqual(s["ocr_cache_hits"], 1)
        self.assertEqual(s["ocr_cache_hit_pct"], 100.0)
        self.assertEqual(s["auto_observe_count"], 1)
        self.assertEqual(s["input_nack_count"], 1)
        self.assertEqual(s["obs_llm_ms"], 800.0)


class P05RegressionTests(unittest.TestCase):
    """Exact reproduction tests required by Codex P0 review (§2.1, §2.2, §2.3)."""

    def test_21_batch_aborts_on_input_nack_and_skips_enter(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        cap_calls = [0]

        def _cap():
            cap_calls[0] += 1
            return ScreenFrame(
                image=Image.new("RGB", (1000, 800), (30 * cap_calls[0] % 255, 100, 180)),
                jpeg_bytes=b"j",
                vlm_jpeg_bytes=b"v",
                width=1000,
                height=800,
            )

        sa.capture_fn.side_effect = _cap
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(300, 300), target_hwnd=1001, yielded=False, error="")
        press_mock = Mock(return_value=ToolResult(True, "hotkey", verified=True, side_effect=True))
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 1000, "height": 800, "lines": []}
        reg = build_default_tool_registry(
            app_index=idx,
            screen_agent=sa,
            uia=Mock(),
            grounder=grounder,
            recent_actions_getter=lambda: [],
            visual_mouse=vm,
            state_tracker=tracker,
        )
        reg.register(ToolSpec(
            "press_key",
            "mock enter",
            {"type": "object", "required": ["key"], "properties": {"key": {"type": "string"}}},
            press_mock,
            side_effect=True,
        ))

        # Baseline observation on HWND 1001
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            obs = reg.execute("observe_screen", {"include_ocr": False}, threading.Event())
        self.assertTrue(obs.ok)

        seen_msgs = []
        llm = Mock()
        llm.model = "mock-cloud"
        llm.supports_vision = True

        def _llm(msgs, *_a, **_kw):
            seen_msgs.append(list(msgs))
            if len(seen_msgs) == 1:
                return ([
                    {"id": "c_click", "function": {"name": "click_at", "arguments": {"x": 300, "y": 300}}},
                    {"id": "c_enter", "function": {"name": "press_key", "arguments": {"key": "enter"}}},
                ], "", {"wall_ms": 10})
            return ([], "已发现切窗，未执行回车。", {"wall_ms": 10})

        llm.chat_with_tools.side_effect = _llm
        brain = AgentBrain(
            registry=reg,
            app_index=idx,
            llm_client=llm,
            capture_fn=_cap,
            state_tracker=tracker,
            auto_observe_after_action=True,
            attach_initial_frame=False,
        )
        # Switch foreground to HWND 2002 before batch executes!
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 2002, "focus_hwnd": 2002, "fg_pid": 2}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 2002, "focus_hwnd": 2002, "fg_pid": 2}):
            tr = brain.run_turn("点击并回车", threading.Event())

        self.assertEqual(vm.click_at.call_count, 0)
        self.assertEqual(press_mock.call_count, 0)
        # Both tool_call_ids MUST receive tool receipts strictly before any user vision message
        tail = seen_msgs[1][2:]
        self.assertEqual([m["role"] for m in tail[:3]], ["assistant", "tool", "tool"])
        self.assertEqual([m["tool_call_id"] for m in tail[1:3]], ["c_click", "c_enter"])
        self.assertIn("skipped", tail[2]["content"])
        # Vision frame (if any) must appear AFTER all tool receipts, at most 1
        user_imgs = [m for m in tail[3:] if m["role"] == "user"]
        self.assertLessEqual(len(user_imgs), 1)
        # Next turn was NOT silently accepted as "completed" if it tried to claim done without re-observation
        self.assertNotEqual(tr.termination_reason, "direct_reply")
        tracker.close()

    def test_22_ocr_cache_does_not_renew_ttl_and_detects_small_text_change(self):
        from unittest.mock import patch
        from PIL import Image, ImageDraw
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame
        from live_pilot.visual_mouse import extract_ocr_elements_with_xy

        tracker = DesktopStateTracker(ocr_cache_ttl_s=2.5)
        current_digit = ["1"]
        ocr_calls = [0]

        def _fake_ocr(_jpg):
            ocr_calls[0] += 1
            d = current_digit[0]
            return {
                "ok": True,
                "width": 2560,
                "height": 1600,
                "lines": [{"text": d, "words": [{"text": d, "x": 300, "y": 300, "w": 16, "h": 16}]}],
            }

        def _make_digit_frame(digit: str) -> ScreenFrame:
            img = Image.new("RGB", (2560, 1600), (255, 255, 255))
            draw = ImageDraw.Draw(img)
            # Small 16px-tall dark glyph at (300, 300) varying by digit
            draw.rectangle([300, 300, 312, 316], fill=(255, 255, 255))
            if digit == "1":
                draw.line([(306, 300), (306, 316)], fill=(0, 0, 0), width=2)
            elif digit == "2":
                draw.rectangle([300, 300, 312, 306], fill=(0, 0, 0))
            elif digit == "3":
                draw.rectangle([300, 306, 312, 316], fill=(0, 0, 0))
            else:
                draw.rectangle([300, 300, 312, 316], fill=(0, 0, 0))
            return ScreenFrame(image=img, jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=2560, height=1600)

        outputs = []
        for t_sec, digit in ((0.0, "1"), (2.0, "2"), (4.0, "3"), (6.0, "4")):
            current_digit[0] = digit
            with patch("live_pilot.desktop_state.time.monotonic", return_value=100.0 + t_sec):
                rec, _meta = tracker.observe_and_cache(
                    _make_digit_frame(digit),
                    fg_hwnd=1001,
                    focus_hwnd=1001,
                    fg_title="Doc",
                    include_ocr=True,
                    ocr_fn=_fake_ocr,
                    extract_fn=extract_ocr_elements_with_xy,
                )
            outputs.append(rec.ocr_lines[0] if rec.ocr_lines else "")

        # Must NOT output ['1', '1', '1', '1']!
        self.assertEqual(outputs, ["1", "2", "3", "4"])
        self.assertEqual(ocr_calls[0], 4)
        tracker.close()

    def test_23_no_blind_bottom_84px_bypass_on_foreground_switch(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.capture_fn.return_value = ScreenFrame(
            image=Image.new("RGB", (1000, 800), (200, 200, 200)),
            jpeg_bytes=b"j",
            vlm_jpeg_bytes=b"v",
            width=1000,
            height=800,
        )
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 1000, "height": 800, "lines": []}
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(500, 780), target_hwnd=2002, yielded=False, error="")

        reg = build_default_tool_registry(
            app_index=idx,
            screen_agent=sa,
            uia=Mock(),
            grounder=grounder,
            recent_actions_getter=lambda: [],
            visual_mouse=vm,
            state_tracker=tracker,
        )

        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            reg.execute("observe_screen", {"include_ocr": False}, threading.Event())

        # Foreground switched to 2002, clicking a button at y=780 (NOT a real taskbar!) MUST be rejected!
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 2002, "focus_hwnd": 2002, "fg_pid": 2}), \
             patch("live_pilot.desktop_state.default_hit_test_window_class", return_value="Button"):
            nack = reg.execute("click_at", {"x": 500, "y": 780}, threading.Event())
        self.assertFalse(nack.ok)
        self.assertEqual(nack.status, "input_nack")
        vm.click_at.assert_not_called()
        tracker.close()

    def test_22b_ocr_cache_ttl_origin_failure_recovery_and_drift(self):
        from unittest.mock import patch
        from PIL import Image, ImageDraw
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame
        from live_pilot.visual_mouse import extract_ocr_elements_with_xy

        tracker = DesktopStateTracker(ocr_cache_ttl_s=2.5)
        calls = [0]
        fail_next = [False]

        def _ocr(_jpg):
            calls[0] += 1
            if fail_next[0]:
                fail_next[0] = False
                return {"ok": False}
            return {"ok": True, "width": 640, "height": 400, "lines": [{"text": f"v{calls[0]}", "words": [{"text": f"v{calls[0]}", "x": 50, "y": 50, "w": 40, "h": 14}]}]}

        base_img = Image.new("RGB", (640, 400), (255, 255, 255))
        # t=0.0 -> miss (no_cache), calls=1
        with patch("live_pilot.desktop_state.time.monotonic", return_value=10.0):
            _, m0 = tracker.observe_and_cache(ScreenFrame(image=base_img.copy(), jpeg_bytes=b"1", vlm_jpeg_bytes=b"", width=640, height=400), fg_hwnd=1, focus_hwnd=1, fg_title="T", include_ocr=True, ocr_fn=_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertEqual(m0["ocr_miss_reason"], "no_cache")
        src_fid = m0["ocr_source_frame_id"]

        # t=1.5 -> hit (age=1500ms, still measured from t=0.0!), calls=1
        with patch("live_pilot.desktop_state.time.monotonic", return_value=11.5):
            _, m1 = tracker.observe_and_cache(ScreenFrame(image=base_img.copy(), jpeg_bytes=b"1", vlm_jpeg_bytes=b"", width=640, height=400), fg_hwnd=1, focus_hwnd=1, fg_title="T", include_ocr=True, ocr_fn=_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertTrue(m1["ocr_cache_hit"])
        self.assertEqual(m1["ocr_source_frame_id"], src_fid)
        self.assertAlmostEqual(m1["ocr_age_ms"], 1500.0, delta=5.0)
        self.assertEqual(calls[0], 1)

        # t=2.6 -> TTL expired against ORIGINAL t=0.0 (even though t=1.5 hit!), calls=2
        with patch("live_pilot.desktop_state.time.monotonic", return_value=12.6):
            _, m2 = tracker.observe_and_cache(ScreenFrame(image=base_img.copy(), jpeg_bytes=b"1", vlm_jpeg_bytes=b"", width=640, height=400), fg_hwnd=1, focus_hwnd=1, fg_title="T", include_ocr=True, ocr_fn=_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertFalse(m2["ocr_cache_hit"])
        self.assertEqual(m2["ocr_miss_reason"], "ttl_expired")
        self.assertEqual(calls[0], 2)

        # OCR failure must NOT be cached and must recover cleanly on next call
        fail_next[0] = True
        with patch("live_pilot.desktop_state.time.monotonic", return_value=16.0):
            rec_f, mf = tracker.observe_and_cache(ScreenFrame(image=base_img.copy(), jpeg_bytes=b"1", vlm_jpeg_bytes=b"", width=640, height=400), fg_hwnd=1, focus_hwnd=1, fg_title="T", include_ocr=True, ocr_fn=_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertFalse(mf["ocr_ok"])
        self.assertEqual(mf["ocr_miss_reason"], "ocr_failed")
        self.assertIsNone(rec_f.ocr_elements)
        self.assertIsNone(tracker.ocr_source)

        with patch("live_pilot.desktop_state.time.monotonic", return_value=16.5):
            rec_ok, mok = tracker.observe_and_cache(ScreenFrame(image=base_img.copy(), jpeg_bytes=b"1", vlm_jpeg_bytes=b"", width=640, height=400), fg_hwnd=1, focus_hwnd=1, fg_title="T", include_ocr=True, ocr_fn=_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertTrue(mok["ocr_ok"])
        self.assertFalse(mok["ocr_cache_hit"])
        self.assertEqual(rec_ok.ocr_lines, ["v4"])

        # Negative origin shift (secondary monitor) invalidates cache
        with patch("live_pilot.desktop_state.time.monotonic", return_value=16.8):
            _, mg = tracker.observe_and_cache(ScreenFrame(image=base_img.copy(), jpeg_bytes=b"1", vlm_jpeg_bytes=b"", width=640, height=400, origin_x=-1920, origin_y=0), fg_hwnd=1, focus_hwnd=1, fg_title="T", include_ocr=True, ocr_fn=_ocr, extract_fn=extract_ocr_elements_with_xy)
        self.assertFalse(mg["ocr_cache_hit"])
        self.assertEqual(mg["ocr_miss_reason"], "geometry_changed")

        # Separate hwnd_changed / title_changed / focus_changed flags
        _, info = tracker.record_post_action_frame(
            ScreenFrame(image=base_img.copy(), jpeg_bytes=b"1", vlm_jpeg_bytes=b"", width=640, height=400, origin_x=-1920, origin_y=0),
            fg_hwnd=1,
            focus_hwnd=1,
            fg_title="New Tab Title",
        )
        self.assertFalse(info["hwnd_changed"])
        self.assertFalse(info["fg_changed"])
        self.assertTrue(info["title_changed"])
        self.assertTrue(info["context_changed"])
        tracker.close()

    def test_composite_click_and_type_safety_and_draft_guard(self):
        from unittest.mock import patch
        from live_pilot.screen_agent import WindowTargetSnapshot
        from live_pilot.desktop_state import DesktopStateTracker

        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.authorize_keyboard_fn = None
        snap = WindowTargetSnapshot(hwnd=123, pid=456, title="Search", cls="Chrome", exe_name="chrome.exe", app_category="browser", display_app_name="Chrome", client_rect_screen=(0, 0, 1200, 800), window_rect=(0, 0, 1200, 800), dpi=96)
        sa._current_target_snapshot = Mock(return_value=snap)
        sa.executor.type_text.return_value = Mock(ok=True, delivery="keyboard_sendinput", reason="")
        sa.run_command.return_value = Mock(status="hotkey", verified=True, delivery="keyboard_sendinput", message="")
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(300, 200), target_hwnd=123, yielded=False, error="")
        tracker = DesktopStateTracker()
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker)

        # 1. as_draft=True FORBIDS submit even if submit=True is passed!
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 123, "focus_hwnd": 123}):
            rd = reg.execute("click_and_type", {"x": 300, "y": 200, "text": "草稿", "as_draft": True, "submit": True}, threading.Event())
        self.assertTrue(rd.ok)
        self.assertFalse(rd.data["submitted"])
        self.assertEqual(rd.data["atomic_actions_count"], 2)
        sa.run_command.assert_not_called()

        # 2. Mid-action window switch AFTER click aborts BEFORE typing or Enter!
        vm.click_at.reset_mock()
        sa.executor.type_text.reset_mock()
        with patch("live_pilot.tool_registry.get_foreground_focus_info", side_effect=[
            {"fg_hwnd": 123, "focus_hwnd": 123},
            {"fg_hwnd": 999, "focus_hwnd": 999},
        ]):
            ra = reg.execute("click_and_type", {"x": 300, "y": 200, "text": "危险", "submit": True}, threading.Event())
        self.assertFalse(ra.ok)
        self.assertEqual(ra.status, "focus_changed")
        sa.executor.type_text.assert_not_called()
        sa.run_command.assert_not_called()

        # 3. Normal explicit submit=True records 3 atomic actions (click_at + type_text + press_key)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 123, "focus_hwnd": 123}):
            rs = reg.execute("click_and_type", {"x": 300, "y": 200, "text": "查询", "submit": True}, threading.Event())
        self.assertTrue(rs.ok)
        self.assertTrue(rs.data["submitted"])
        self.assertEqual(rs.data["atomic_actions_count"], 3)
        tracker.close()

    def test_wait_for_change_ignores_cursor_blink_and_initial_frame_skips_chat(self):
        from unittest.mock import patch
        from PIL import Image, ImageDraw
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        img_a = Image.new("RGB", (640, 400), (240, 240, 240))
        img_b = img_a.copy()
        ImageDraw.Draw(img_b).rectangle([0, 0, 640, 200], fill=(30, 80, 180))  # major change
        seq = [img_a, img_a, img_b]
        pos = [0]

        def _cap():
            i = min(pos[0], len(seq) - 1)
            pos[0] += 1
            return ScreenFrame(image=seq[i].copy(), jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)

        sa.capture_fn.side_effect = _cap
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 640, "height": 400, "lines": [{"text": "Loaded!", "words": [{"text": "Loaded!", "x": 20, "y": 20, "w": 80, "h": 20}]}]}
        tracker = DesktopStateTracker()
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], state_tracker=tracker)

        res = reg.execute("wait_for_change", {"timeout_ms": 1500, "poll_ms": 100, "expected_text": "Loaded!"}, threading.Event())
        self.assertTrue(res.ok)
        self.assertEqual(res.status, "text_appeared")
        # OCR ran only for check + final cache (NOT on unchanged tick!)
        self.assertLessEqual(grounder.ocr.recognize.call_count, 2)

        # Pure chat utterance skips Turn 0 initial frame capture!
        chat_caps = [0]
        llm = Mock()
        llm.model = "deepseek-flash"
        llm.supports_vision = True
        llm.chat_with_tools.return_value = ([], "你好！有什么我可以帮你的？", {"wall_ms": 10})
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, capture_fn=lambda: (chat_caps.__setitem__(0, chat_caps[0] + 1) or _cap()), state_tracker=tracker, attach_initial_frame=True)
        tr_chat = brain.run_turn("你好", threading.Event())
        self.assertEqual(tr_chat.status, "completed")
        self.assertEqual(chat_caps[0], 0)

        # Visual task DOES attach Turn 0 initial frame!
        tr_vis = brain.run_turn("帮我打开浏览器搜索天气", threading.Event())
        self.assertEqual(tr_vis.status, "completed")
        self.assertEqual(chat_caps[0], 1)
        tracker.close()


class P06RegressionTests(unittest.TestCase):
    """Exact reproduction tests required by Codex P0.5 review (§1, §2a, §2b)."""

    def test_1_same_window_focus_drift_during_type_blocks_enter(self):
        from unittest.mock import patch
        from live_pilot.screen_agent import WindowTargetSnapshot
        from live_pilot.desktop_state import DesktopStateTracker

        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.authorize_keyboard_fn = None
        snap = WindowTargetSnapshot(hwnd=123, pid=456, title="Chat", cls="Chrome", exe_name="chrome.exe", app_category="browser", display_app_name="Chrome", client_rect_screen=(0, 0, 1200, 800), window_rect=(0, 0, 1200, 800), dpi=96)
        sa._current_target_snapshot = Mock(return_value=snap)
        focus_state = {"fg_hwnd": 123, "focus_hwnd": 111, "caret_hwnd": 111}

        def _type_and_drift(*_a, **_kw):
            # Simulate focus moving to a DIFFERENT input control inside the SAME top-level HWND 123!
            focus_state["focus_hwnd"] = 222
            focus_state["caret_hwnd"] = 222
            return Mock(ok=True, delivery="keyboard_sendinput", reason="")

        sa.executor.type_text.side_effect = _type_and_drift
        enter_mock = Mock(return_value=Mock(status="hotkey", verified=True, delivery="keyboard_sendinput", message=""))
        sa.run_command.side_effect = enter_mock
        vm = Mock()
        tracker = DesktopStateTracker()
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker)

        with patch("live_pilot.tool_registry.get_foreground_focus_info", side_effect=lambda: dict(focus_state)):
            res = reg.execute("type_and_enter", {"text": "mock", "submit": True}, threading.Event())

        self.assertFalse(res.ok)
        self.assertNotEqual(res.status, "typed_and_submitted")
        self.assertEqual(enter_mock.call_count, 0)
        self.assertFalse(res.data.get("submitted", False))
        tracker.close()

    def test_2a_warm_dis_2_replay_intercepts_3rd_blind_click(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        log_path = WORK_DIR / "results/p05_20261227_r2/warm_dis_2/live-pilot-2026-12-27.jsonl"
        if not log_path.is_file():
            self.skipTest("External warm_dis_2 replay log not installed")
        evs = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        # Extract the exact (300, 125) click streak from warm_dis_2
        streak = [
            (e["data"]["args"]["x"], e["data"]["args"]["y"])
            for e in evs
            if e.get("event") == "tool_call"
            and e["data"].get("tool") == "click_at"
            and (e["data"]["args"].get("x"), e["data"]["args"].get("y")) == (300, 125)
        ]
        self.assertEqual(len(streak), 37)

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        # Simulate rotating globe background (2 tiny changing tiles, NO major change / NO title change!)
        tick = [0]
        def _cap():
            tick[0] += 1
            img = Image.new("RGB", (640, 400), (240, 240, 240))
            if tick[0] % 2 == 0:
                from PIL import ImageDraw
                ImageDraw.Draw(img).rectangle([500, 300, 520, 320], fill=(40, 120, 200))
            return ScreenFrame(image=img, jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)

        sa.capture_fn.side_effect = _cap
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 640, "height": 400, "lines": []}
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(300, 125), target_hwnd=1001, yielded=False, error="")
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker)

        # Replay first 8 identical (300, 125) clicks (model keeps retrying same coord even with warnings)
        responses = [
            ([{"id": f"r{i}", "function": {"name": "click_at", "arguments": {"x": 300, "y": 125}}}], "", {"wall_ms": 5})
            for i in range(8)
        ] + [([], "已停止盲点并说明阻塞点。", {"wall_ms": 5})]
        llm = Mock()
        llm.model = "mock"
        llm.supports_vision = True
        llm.chat_with_tools.side_effect = responses

        brain = AgentBrain(
            registry=reg,
            app_index=idx,
            llm_client=llm,
            capture_fn=_cap,
            state_tracker=tracker,
            auto_observe_after_action=True,
            attach_initial_frame=False,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Google Earth"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Google Earth"):
            brain.run_turn("点击搜索框", threading.Event())

        # The 3rd unsubstantiated blind click MUST NOT execute!
        self.assertLessEqual(vm.click_at.call_count, 2)
        tracker.close()

    def test_2b_decision_frame_binding_on_second_tool_and_spoofed_version(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        fr = ScreenFrame(image=Image.new("RGB", (640, 400), (240, 240, 240)), jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)
        sa.capture_fn.return_value = fr
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 640, "height": 400, "lines": []}
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(200, 200), target_hwnd=1001, yielded=False, error="")
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker)
        reg.register(ToolSpec("fake_switch", "switch fg", {"type": "object", "properties": {}}, lambda _a, _t: ToolResult(True, "activated", verified=True, side_effect=True), side_effect=True))

        # Seed observation at frame_id=1 on HWND 1001
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            obs = reg.execute("observe_screen", {"include_ocr": False}, threading.Event())
        fid1 = obs.data["frame_id"]

        # Advance frame_id to 2 while model tries to spoof expected_frame_id=999
        tracker.record_post_action_frame(fr, fg_hwnd=1001, focus_hwnd=1001, fg_title="T")
        llm = Mock()
        llm.model = "mock"
        llm.supports_vision = True
        llm.chat_with_tools.side_effect = [
            # Step 1: fake_switch followed by click_at (tc_idx=1!) with spoofed expected_frame_id=999
            ([
                {"id": "s1", "function": {"name": "fake_switch", "arguments": {}}},
                {"id": "s2", "function": {"name": "click_at", "arguments": {"x": 200, "y": 200, "expected_frame_id": 999}}},
            ], "", {"wall_ms": 5}),
            ([], "已中止。", {"wall_ms": 5}),
        ]
        brain = AgentBrain(
            registry=reg,
            app_index=idx,
            llm_client=llm,
            capture_fn=lambda: fr,
            state_tracker=tracker,
            attach_initial_frame=False,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            brain.run_turn("切窗后点击旧坐标", threading.Event())

        self.assertGreater(tracker.frame_id, fid1)
        # click_at after fake_switch in the SAME batch MUST be rejected!
        self.assertEqual(vm.click_at.call_count, 0)
        tracker.close()

    def test_p06_edge_cases_wait_drift_adjacent_buttons_double_click_stepper(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame, WindowTargetSnapshot

        # 1. Focus drift during the 40ms post-type wait blocks Enter and returns typed_not_submitted!
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.authorize_keyboard_fn = None
        snap = WindowTargetSnapshot(hwnd=123, pid=456, title="Dual", cls="Chrome", exe_name="chrome.exe", app_category="browser", display_app_name="Chrome", client_rect_screen=(0, 0, 1200, 800), window_rect=(0, 0, 1200, 800), dpi=96)
        sa._current_target_snapshot = Mock(return_value=snap)
        sa.executor.type_text.return_value = Mock(ok=True, delivery="keyboard_sendinput", reason="")
        enter_mock = Mock(return_value=Mock(status="hotkey", verified=True, delivery="keyboard_sendinput", message=""))
        sa.run_command.side_effect = enter_mock
        focus_seq = [
            {"fg_hwnd": 123, "focus_hwnd": 111, "caret_hwnd": 111},  # expected_rec
            {"fg_hwnd": 123, "focus_hwnd": 111, "caret_hwnd": 111},  # before type
            {"fg_hwnd": 123, "focus_hwnd": 111, "caret_hwnd": 111},  # after type
            {"fg_hwnd": 123, "focus_hwnd": 111, "caret_hwnd": 111},  # before wait
            {"fg_hwnd": 123, "focus_hwnd": 222, "caret_hwnd": 222},  # AFTER 40ms wait!
        ]
        tracker = DesktopStateTracker()
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=Mock(), state_tracker=tracker)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", side_effect=focus_seq):
            res = reg.execute("type_and_enter", {"text": "draft_ok", "submit": True}, threading.Event())
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "typed_not_submitted")
        self.assertTrue(res.data["typed"])
        self.assertFalse(res.data["submitted"])
        self.assertEqual(enter_mock.call_count, 0)

        # 2. Adjacent buttons (50px apart) and intentional double-clicks are NOT conflated or blocked!
        fr = ScreenFrame(image=Image.new("RGB", (640, 400), (240, 240, 240)), jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)
        sa.capture_fn.return_value = fr
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(100, 100), target_hwnd=1001, yielded=False, error="")
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 640, "height": 400, "lines": []}
        reg2 = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker)
        llm = Mock()
        llm.model = "mock"
        llm.supports_vision = True
        llm.chat_with_tools.side_effect = [
            ([{"id": "a1", "function": {"name": "click_at", "arguments": {"x": 100, "y": 100}}}], "", {"wall_ms": 1}),
            ([{"id": "a2", "function": {"name": "click_at", "arguments": {"x": 150, "y": 100}}}], "", {"wall_ms": 1}),
            ([{"id": "a3", "function": {"name": "click_at", "arguments": {"x": 100, "y": 100}}}], "", {"wall_ms": 1}),
            ([{"id": "a4", "function": {"name": "click_at", "arguments": {"x": 100, "y": 100, "double": True}}}], "", {"wall_ms": 1}),
            ([{"id": "a5", "function": {"name": "click_at", "arguments": {"x": 100, "y": 100, "double": True}}}], "", {"wall_ms": 1}),
            ([], "完成。", {"wall_ms": 1}),
        ]
        brain = AgentBrain(registry=reg2, app_index=idx, llm_client=llm, capture_fn=lambda: fr, state_tracker=tracker, attach_initial_frame=False)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="T"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="T"):
            tr = brain.run_turn("点相邻按钮并双击", threading.Event())
        self.assertEqual(tr.status, "completed")
        self.assertEqual(vm.click_at.call_count, 5)
        tracker.close()

    def test_p06_ui_element_change_same_hwnd_blocks_enter(self):
        from unittest.mock import patch
        from live_pilot.screen_agent import WindowTargetSnapshot
        from live_pilot.desktop_state import DesktopStateTracker

        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa.authorize_keyboard_fn = None
        snap = WindowTargetSnapshot(hwnd=123, pid=456, title="Dual", cls="Chrome", exe_name="chrome.exe", app_category="browser", display_app_name="Chrome", client_rect_screen=(0, 0, 1200, 800), window_rect=(0, 0, 1200, 800), dpi=96)
        sa._current_target_snapshot = Mock(return_value=snap)
        sa.executor.type_text.return_value = Mock(ok=True, delivery="keyboard_sendinput", reason="")
        enter_mock = Mock()
        sa.run_command.side_effect = enter_mock
        uia = Mock()
        uia.focused_element_identity.side_effect = ["input_A", "input_A", "input_B"]
        tracker = DesktopStateTracker()
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=uia, grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=Mock(), state_tracker=tracker)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 123, "focus_hwnd": 111, "caret_hwnd": 111}):
            res = reg.execute("type_and_enter", {"text": "hello", "submit": True}, threading.Event())
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "focus_changed")
        self.assertEqual(enter_mock.call_count, 0)
        tracker.close()


class MasterP07ToP4Tests(unittest.TestCase):
    """Comprehensive tests covering P0.7 bounded recovery, real UIA identity, P3 self-check, P1 VAD, P2 AA, and P4 dedup."""

    def test_p07_bounded_recovery_terminates_without_hitting_max_steps(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        fr = ScreenFrame(image=Image.new("RGB", (640, 400), (240, 240, 240)), jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)
        sa.capture_fn.return_value = fr
        grounder = Mock()
        grounder.ocr.recognize.return_value = {"ok": True, "width": 640, "height": 400, "lines": []}
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(300, 125), target_hwnd=1001, yielded=False, error="")
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=grounder, recent_actions_getter=lambda: [], visual_mouse=vm, state_tracker=tracker)

        # Replay a stubborn model attempting 20 identical blind clicks at (300, 125)
        llm = Mock()
        llm.model = "mock"
        llm.supports_vision = True
        llm.chat_with_tools.side_effect = [
            ([{"id": f"k{i}", "function": {"name": "click_at", "arguments": {"x": 300, "y": 125}}}], "", {"wall_ms": 2})
            for i in range(20)
        ]
        brain = AgentBrain(
            registry=reg,
            app_index=idx,
            llm_client=llm,
            capture_fn=lambda: fr,
            state_tracker=tracker,
            base_max_calls=28,
            hard_max_calls=35,
            attach_initial_frame=False,
        )
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.desktop_state.get_window_title_fast", return_value="Earth"), \
             patch("live_pilot.agent_brain.get_window_title_fast", return_value="Earth"):
            tr = brain.run_turn("点击卡死位置", threading.Event())

        self.assertEqual(tr.status, "stopped")
        self.assertEqual(tr.termination_reason, "blocked_target_no_progress")
        self.assertLess(len(tr.steps), 10)  # Stopped cleanly well before max_tool_calls=28!
        self.assertEqual(vm.click_at.call_count, 2)  # Only 2 real clicks executed!
        tracker.close()

    def test_p3_loopback_self_check_and_uipi_diag(self):
        from live_pilot.input_monitor import diagnose_uipi_error, run_loopback_self_check
        rep = run_loopback_self_check()
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["negative_origin_roundtrip_ok"])
        self.assertFalse(rep["self_test_moved_cursor"])
        diag = diagnose_uipi_error(0, 0)
        self.assertFalse(diag["blocked"])

    def test_p2_aa_render_cursor_and_annotation_rgba(self):
        from live_pilot.aa_overlay import render_aa_annotation_rgba, render_aa_cursor_rgba
        from live_pilot.drawing_annotations import build_hand_drawn_ellipse_points

        img, hot = render_aa_cursor_rgba(angle_rad=0.2, scale=1.2, click_ring_prog=0.5, ss=4)
        self.assertEqual(img.mode, "RGBA")
        self.assertGreater(hot[0], 0)
        pts = build_hand_drawn_ellipse_points(20, 20, 120, 70)
        ann, orig = render_aa_annotation_rgba(pts, color_hex="#F0543E", width=4.0, ss=2)
        self.assertIsNotNone(ann)
        self.assertEqual(ann.mode, "RGBA")
        self.assertIsInstance(orig[0], int)

    def test_p4_deduplicates_model_calls_by_request_id(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("analyze_logs", str(REPO_ROOT / "tools/analyze_logs.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        events = [
            {"ts": "2026-12-27T20:00:00", "turn_id": "t1", "event": "user_input", "data": {"utterance": "x"}},
            {"ts": "2026-12-27T20:00:01", "turn_id": "t1", "event": "model_call", "data": {"request_id": "1:1", "step": 1, "llm_ms": 500, "prompt_tokens": 1000, "tool_calls_count": 1, "tool_names": ["wait_for_change"], "reused_conn": True}},
            {"ts": "2026-12-27T20:00:01", "turn_id": "t1", "event": "model_call", "data": {"request_id": "1:1", "step": 1, "llm_ms": 500, "prompt_tokens": 1000, "tool_calls_count": 1, "tool_names": ["wait_for_change"], "reused_conn": True}},
            {"ts": "2026-12-27T20:00:02", "turn_id": "t1", "event": "tool_call", "data": {"step": 1, "tool": "wait_for_change", "ok": True, "exec_ms": 800}},
            {"ts": "2026-12-27T20:00:02", "turn_id": "t1", "event": "tool_skipped", "data": {"step": 1, "tool": "press_key"}},
            {"ts": "2026-12-27T20:00:03", "turn_id": "t1", "event": "turn_end", "data": {"status": "completed", "steps_count": 1, "elapsed_ms": 3000}},
        ]
        s = mod.summarize_events(events)
        self.assertEqual(s["total_model_calls"], 1)  # Deduplicated!
        self.assertEqual(s["total_llm_ms"], 500.0)
        self.assertEqual(s["wfc_count"], 1)
        self.assertEqual(s["wfc_llm_ms"], 500.0)
        self.assertEqual(s["skipped_events"], 1)
        self.assertEqual(s["keep_alive_reused"], 1)


class P08ReviewFixRegressionTests(unittest.TestCase):
    """Regressions for Codex review findings A, B, C, D."""

    def test_p4_cross_turn_same_request_id_not_collapsed(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("analyze_logs", str(REPO_ROOT / "tools/analyze_logs.py"))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        # Deliberately reversed order + duplicate in t1 + same request_id "1:1" in t2 + legacy missing request_id in t3
        events = [
            {"ts": "2026-12-27T21:00:05", "session_id": "s1", "turn_id": "t2", "event": "turn_end", "data": {"status": "completed", "verified_success": True, "elapsed_ms": 2000}},
            {"ts": "2026-12-27T21:00:04", "session_id": "s1", "turn_id": "t2", "event": "model_call", "data": {"request_id": "1:1", "step": 1, "llm_ms": 400, "prompt_tokens": 900, "tool_names": ["reply_user"], "reused_conn": True}},
            {"ts": "2026-12-27T21:00:03", "session_id": "s1", "turn_id": "t2", "event": "user_input", "data": {"utterance": "b"}},
            {"ts": "2026-12-27T21:00:02", "session_id": "s1", "turn_id": "t1", "event": "turn_end", "data": {"status": "completed", "verified_success": False, "elapsed_ms": 3000}},
            {"ts": "2026-12-27T21:00:01", "session_id": "s1", "turn_id": "t1", "event": "model_call", "data": {"request_id": "1:1", "step": 1, "llm_ms": 500, "prompt_tokens": 1000, "tool_names": ["wait_for_change"], "reused_conn": False}},
            {"ts": "2026-12-27T21:00:01", "session_id": "s1", "turn_id": "t1", "event": "model_call", "data": {"request_id": "1:1", "step": 1, "llm_ms": 500, "prompt_tokens": 1000, "tool_names": ["wait_for_change"], "reused_conn": False}},
            {"ts": "2026-12-27T21:00:00", "session_id": "s1", "turn_id": "t1", "event": "user_input", "data": {"utterance": "a"}},
            # Legacy log missing request_id
            {"ts": "2026-12-27T21:00:10", "session_id": "s1", "turn_id": "t3", "event": "model_call", "data": {"step": 1, "llm_ms": 300, "prompt_tokens": 500, "tool_names": ["observe_screen"]}},
            {"ts": "2026-12-27T21:00:11", "session_id": "s1", "turn_id": "t3", "event": "turn_end", "data": {"status": "completed", "elapsed_ms": 1000}},
        ]
        s = mod.summarize_events(events)
        self.assertEqual(s["total_model_calls"], 3)
        self.assertEqual(s["total_llm_ms"], 1200.0)
        self.assertEqual(s["total_prompt_tokens"], 2400)
        self.assertEqual(s["keep_alive_reused"], 1)
        self.assertEqual(s["completed_turns"], 3)
        self.assertEqual(s["verified_passed_turns"], 1)
        self.assertEqual(s["unverified_completed_turns"], 2)
        self.assertEqual(sum(pt["llm_ms"] for pt in s["per_turn"].values()), s["total_llm_ms"])

    def test_a_uia_focused_write_blocks_wrong_target_chars_and_enter(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa._current_target_snapshot.return_value = SimpleNamespace(hwnd=1001, pid=10, cls="Chrome_WidgetWin_1", exe_name="chrome.exe")
        sa.authorize_keyboard_fn = lambda *_a: True
        sa.gate = Mock(frozen=False)
        sa.executor = Mock()
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(200, 200), target_hwnd=1001, yielded=False, error="")

        # Simulate JS switching focus A -> B DURING SetValue (A gets full text, B gets 0 chars, Enter blocked!)
        id_a = {"ok": True, "pid": 10, "hwnd": 0, "runtime_id": "42.99.4.1.7", "control_type": "ControlType.Edit", "automation_id": "inA", "is_password": False, "editable": True, "has_value_pattern": True, "identity": "pid:10|hwnd:0|rt:42.99.4.1.7|ct:ControlType.Edit|aid:inA"}
        id_b = {"ok": True, "pid": 10, "hwnd": 0, "runtime_id": "42.99.4.1.12", "control_type": "ControlType.Edit", "automation_id": "inB", "is_password": False, "editable": True, "has_value_pattern": True, "identity": "pid:10|hwnd:0|rt:42.99.4.1.12|ct:ControlType.Edit|aid:inB"}
        uia = Mock()
        seq = [id_a, id_a, id_b, id_b]
        uia.focused_element_info.side_effect = lambda: seq.pop(0) if seq else id_b
        uia.set_focused_value.return_value = {"ok": False, "status": "focus_changed", "method": "UIA.FocusedValuePattern", "verified": True, "focus_changed": True, "after_identity": id_b["identity"]}
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=uia, grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=vm)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "caret_hwnd": 0}):
            res = reg.execute("click_and_type", {"x": 200, "y": 200, "text": "HELLO_WORLD", "submit": True}, threading.Event())
        self.assertFalse(res.ok)
        self.assertFalse(res.data.get("submitted"))
        self.assertEqual(res.data.get("wrong_target_chars"), 0)
        # MUST NOT fall back to global SendInput!
        sa.executor.type_text.assert_not_called()
        sa.run_command.assert_not_called()

    def test_a_runtime_id_rebuild_same_aid_still_rejected(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa._current_target_snapshot.return_value = SimpleNamespace(hwnd=1001, pid=10, cls="Chrome_WidgetWin_1", exe_name="chrome.exe")
        sa.executor = Mock()
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(200, 200), target_hwnd=1001, yielded=False, error="")
        id_1 = {"ok": True, "pid": 10, "hwnd": 0, "runtime_id": "42.99.4.1.7", "control_type": "ControlType.Edit", "automation_id": "searchBox", "is_password": False, "editable": True, "has_value_pattern": True, "identity": "pid:10|hwnd:0|rt:42.99.4.1.7|ct:ControlType.Edit|aid:searchBox"}
        id_2 = {"ok": True, "pid": 10, "hwnd": 0, "runtime_id": "42.99.4.1.99", "control_type": "ControlType.Edit", "automation_id": "searchBox", "is_password": False, "editable": True, "has_value_pattern": True, "identity": "pid:10|hwnd:0|rt:42.99.4.1.99|ct:ControlType.Edit|aid:searchBox"}
        uia = Mock()
        seq = [id_1, id_2, id_2]
        uia.focused_element_info.side_effect = lambda: seq.pop(0) if seq else id_2
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=uia, grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=vm)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "caret_hwnd": 0}):
            res = reg.execute("click_and_type", {"x": 200, "y": 200, "text": "ABC", "submit": True}, threading.Event())
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "focus_changed")
        self.assertFalse(res.data.get("submitted"))
        uia.set_focused_value.assert_not_called()

    def test_a_completion_guard_blocks_loading_for_reply_user_and_direct_reply(self):
        from unittest.mock import patch
        from PIL import Image
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        tracker = DesktopStateTracker()
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock(); sa.active_target = None
        fr = ScreenFrame(image=Image.new("RGB", (640, 400), (240, 240, 240)), jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)
        tracker.observe_and_cache(
            fr, fg_hwnd=1001, focus_hwnd=1001, fg_title="Earth", include_ocr=True,
            ocr_fn=lambda _b: {"ok": True, "width": 640, "height": 400, "lines": [{"text": "正在加载...", "bbox": [10, 10, 100, 30]}]},
            extract_fn=lambda _o, **_kw: [{"text": "正在加载...", "xy": [50, 20], "bbox": [10, 10, 100, 30]}],
            prepare_vlm_jpeg=False, source="test",
        )
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [], state_tracker=tracker)

        # 1. reply_user while OCR shows "正在加载..."
        llm1 = Mock(); llm1.model = "mock"; llm1.supports_vision = True
        llm1.chat_with_tools.side_effect = [
            ([{"id": "1", "function": {"name": "press_key", "arguments": {"key": "Enter"}}}], "", {"wall_ms": 1}),
            ([{"id": "2", "function": {"name": "reply_user", "arguments": {"message": "已完成定位。"}}}], "", {"wall_ms": 1}),
            ([{"id": "3", "function": {"name": "reply_user", "arguments": {"message": "已完成定位。"}}}], "", {"wall_ms": 1}),
        ]
        sa.run_command.return_value = Mock(status="hotkey", verified=True, delivery="kbd", message="", target_hwnd=1001, target_pid=1, termination_reason="")
        b1 = AgentBrain(registry=reg, app_index=idx, llm_client=llm1, capture_fn=lambda: fr, state_tracker=tracker, attach_initial_frame=False, auto_observe_after_action=False)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            tr1 = b1.run_turn("search", threading.Event())
        self.assertEqual(tr1.status, "unverified")
        self.assertFalse(tr1.verification.get("verified_success"))
        self.assertIn("screen_still_loading", tr1.verification.get("uncertain_reasons", []))

        # 2. direct_reply while OCR shows "正在加载..."
        llm2 = Mock(); llm2.model = "mock"; llm2.supports_vision = True
        llm2.chat_with_tools.side_effect = [
            ([{"id": "1", "function": {"name": "press_key", "arguments": {"key": "Enter"}}}], "", {"wall_ms": 1}),
            ([], "已完成搜索。", {"wall_ms": 1}),
            ([], "已完成搜索。", {"wall_ms": 1}),
        ]
        b2 = AgentBrain(registry=reg, app_index=idx, llm_client=llm2, capture_fn=lambda: fr, state_tracker=tracker, attach_initial_frame=False, auto_observe_after_action=False)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}), \
             patch("live_pilot.agent_brain.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "fg_pid": 1}):
            tr2 = b2.run_turn("search2", threading.Event())
        self.assertEqual(tr2.status, "unverified")
        self.assertFalse(tr2.verification.get("verified_success"))
        tracker.close()

    def test_p1_auto_prefers_sensevoice_and_vad_adapts_threshold(self):
        import numpy as np
        from live_pilot.asr_engine import LocalASREngine, available_asr_backends
        from live_pilot.assistant_local import MicVad
        avail = available_asr_backends()
        if "sensevoice" in avail:
            eng = LocalASREngine(backend="auto")
            self.assertEqual(eng.backend, "sensevoice")
        vad = MicVad(hangover_ms=640, start_ms=64)
        vad.reset()
        vad.feed(np.zeros(16000, dtype="<i2").tobytes())
        d_sil = vad.last_vad_stats["effective_speech_dbfs"]
        rng = np.random.default_rng(1)
        vad.feed(rng.normal(0.0, 900.0, size=16000).clip(-32768, 32767).astype("<i2").tobytes())
        d_loud = vad.last_vad_stats["effective_speech_dbfs"]
        self.assertGreater(d_loud, d_sil)

    def test_p3_loopback_self_check_honest_branches(self):
        from live_pilot.input_monitor import PhysicalInputMonitor, diagnose_uipi_error, run_loopback_self_check
        mon = PhysicalInputMonitor(install_hooks=False)
        mon.start()
        try:
            r_un = run_loopback_self_check(mon)
            self.assertTrue(r_un["geometry_ok"])
            self.assertEqual(r_un["real_loopback_status"], "unmeasured")
            r_ok = run_loopback_self_check(mon, loopback_probe_fn=lambda tag: {"echoed_extra_info": tag, "receipt_ok": True})
            self.assertEqual(r_ok["real_loopback_status"], "verified")
            r_mm = run_loopback_self_check(mon, loopback_probe_fn=lambda tag: {"echoed_extra_info": tag ^ 1, "receipt_ok": True})
            self.assertEqual(r_mm["real_loopback_status"], "tag_mismatch")
            self.assertFalse(r_mm["ok"])
            r_to = run_loopback_self_check(mon, loopback_probe_fn=lambda _t: {"timed_out": True})
            self.assertEqual(r_to["real_loopback_status"], "timeout")
            self.assertFalse(r_to["ok"])
            r_ex = run_loopback_self_check(mon, loopback_probe_fn=lambda _t: (_ for _ in ()).throw(RuntimeError("x")))
            self.assertEqual(r_ex["real_loopback_status"], "failed")
            self.assertFalse(r_ex["ok"])
            self.assertIn("blocked", diagnose_uipi_error(0, 0))
        finally:
            mon.stop()

    def test_cloud_only_none_local_model_never_crashes_icon_lookup(self):
        from PIL import Image
        from live_pilot.screen_agent import ScreenAgent, ScreenFrame
        g = Mock()
        g.ocr.recognize.return_value = {"ok": True, "width": 640, "height": 400, "lines": []}
        fr = ScreenFrame(image=Image.new("RGB", (640, 400), (255, 255, 255)), jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)
        sa = ScreenAgent(grounder=g, model=None, executor=Mock(), uia=Mock(), gate=Mock(frozen=False), capture_fn=lambda: fr)
        self.assertEqual(sa._locate_target("不存在的文字", fr, threading.Event(), allow_vlm=True), [])


class P09FinalReviewRegressionTests(unittest.TestCase):
    """Regressions for Codex P0.8 final review items (canvas spatial binding, no-UIA block, settled-wait completion)."""

    def test_canvas_unrelated_edit_outside_click_bounds_blocked(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa._current_target_snapshot.return_value = SimpleNamespace(hwnd=1001, pid=10, cls="Chrome_WidgetWin_1", exe_name="chrome.exe")
        sa.authorize_keyboard_fn = lambda *_a: True
        sa.gate = Mock(frozen=False)
        sa.executor = Mock()
        def _fake_type(text, **kw):
            # Trigger per-chunk check after char 1 when unrelated input steals focus!
            fn = kw.get("recipient_check_fn")
            if callable(fn):
                ok_r, why_r = fn()
                if not ok_r:
                    return SimpleNamespace(ok=False, delivery="keyboard_sendinput", reason=why_r, partial=True, chars_sent=1)
            return SimpleNamespace(ok=True, delivery="keyboard_sendinput", reason="", partial=False, chars_sent=len(text))
        sa.executor.type_text.side_effect = _fake_type
        vm = Mock()
        vm.click_at.return_value = Mock(ok=True, status="clicked", xy=(320, 460), target_hwnd=1001, yielded=False, error="")

        canvas_info = {"ok": True, "pid": 10, "hwnd": 0, "runtime_id": "42.99.4.1.1", "control_type": "ControlType.Group", "automation_id": "", "is_password": False, "editable": False, "has_value_pattern": False, "bounds": [60, 300, 900, 600], "identity": "pid:10|hwnd:0|rt:42.99.4.1.1|ct:ControlType.Group|aid:"}
        unrelated_edit = {"ok": True, "pid": 10, "hwnd": 0, "runtime_id": "42.99.4.1.99", "control_type": "ControlType.Edit", "automation_id": "otherInput", "is_password": False, "editable": True, "has_value_pattern": True, "bounds": [1350, 800, 1890, 860], "identity": "pid:10|hwnd:0|rt:42.99.4.1.99|ct:ControlType.Edit|aid:otherInput"}
        uia = Mock()
        seq = [canvas_info, canvas_info, unrelated_edit, unrelated_edit]
        uia.focused_element_info.side_effect = lambda: seq.pop(0) if seq else unrelated_edit
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=uia, grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=vm)
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "caret_hwnd": 0}):
            res = reg.execute("click_and_type", {"x": 320, "y": 460, "text": "TEST", "submit": True}, threading.Event())
        self.assertFalse(res.ok)
        self.assertFalse(res.data.get("submitted"))

    def test_no_uia_identity_refuses_blind_sendinput(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        idx = AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: [])
        sa = Mock()
        sa.active_target = None
        sa._current_target_snapshot.return_value = SimpleNamespace(hwnd=1001, pid=10, cls="Chrome_WidgetWin_1", exe_name="chrome.exe")
        sa.executor = Mock()
        uia = Mock()
        uia.focused_element_info.return_value = {"ok": False, "error": "no_focused_element"}
        reg = build_default_tool_registry(app_index=idx, screen_agent=sa, uia=uia, grounder=Mock(), recent_actions_getter=lambda: [], visual_mouse=Mock())
        with patch("live_pilot.tool_registry.get_foreground_focus_info", return_value={"fg_hwnd": 1001, "focus_hwnd": 1001, "caret_hwnd": 0}):
            res = reg.execute("type_text", {"text": "SECRET", "as_draft": False}, threading.Event())
        self.assertFalse(res.ok)
        self.assertEqual(res.status, "recipient_unverifiable")
        sa.executor.type_text.assert_not_called()

    def test_settled_trailing_no_change_vs_moving_spinner(self):
        from PIL import Image
        from live_pilot.agent_brain import AgentTurnTrace
        from live_pilot.desktop_state import DesktopStateTracker
        from live_pilot.screen_agent import ScreenFrame

        # Case 1: Settled card (post-submit changed, >=12 OCR items, no loading, static recheck) -> PASS!
        tracker = DesktopStateTracker()
        img0 = Image.new("RGB", (640, 400), (240, 240, 240))
        fr0 = ScreenFrame(image=img0, jpeg_bytes=b"j", vlm_jpeg_bytes=b"v", width=640, height=400)
        lines = [{"text": f"card_item_{i}", "bbox": [10, 10 + i * 10, 120, 20 + i * 10]} for i in range(16)]
        tracker.observe_and_cache(
            fr0, fg_hwnd=1001, focus_hwnd=1001, fg_title="Earth", include_ocr=True,
            ocr_fn=lambda _b: {"ok": True, "width": 640, "height": 400, "lines": lines},
            extract_fn=lambda o, **_kw: [{"text": x["text"], "xy": [50, 20], "bbox": x["bbox"]} for x in o["lines"]],
            prepare_vlm_jpeg=False, source="test",
        )
        reg = build_default_tool_registry(app_index=AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: []), screen_agent=Mock(), uia=Mock(), grounder=Mock(), recent_actions_getter=lambda: [], state_tracker=tracker)
        b_ok = AgentBrain(registry=reg, app_index=AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: []), llm_client=Mock(model="m"), capture_fn=lambda: fr0, state_tracker=tracker)
        tr = AgentTurnTrace(utterance="q", model="m")
        tr.steps = [
            {"tool": "click_and_type", "ok": True, "verified": True, "args": {"submit": True}},
            {"tool": "wait_for_change", "ok": True, "verified": False, "status": "no_change"},
        ]
        tr.stage_diag = {"post_submit_auto_changed": True}
        v_ok = b_ok._evaluate_completion_claim(tr, "已完成定位。", requires_reobserve_after_abort=False, last_frame_stable=True)
        self.assertTrue(v_ok["verified_success"])
        self.assertEqual(v_ok["verification_reason"], "settled_after_post_submit_change")

        # Case 2: Re-check sees moving spinner (frame changed!) -> STILL REJECTED!
        img_move = Image.new("RGB", (640, 400), (20, 40, 120))
        fr_move = ScreenFrame(image=img_move, jpeg_bytes=b"j2", vlm_jpeg_bytes=b"v2", width=640, height=400)
        b_mv = AgentBrain(registry=reg, app_index=AppIndex(cache_path=None, scanner=lambda: [], window_enumerator=lambda **kw: []), llm_client=Mock(model="m"), capture_fn=lambda: fr_move, state_tracker=tracker)
        v_mv = b_mv._evaluate_completion_claim(tr, "已完成定位。", requires_reobserve_after_abort=False, last_frame_stable=True)
        self.assertFalse(v_mv["verified_success"])
        tracker.close()


if __name__ == "__main__":
    unittest.main()
