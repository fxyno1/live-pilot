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
    def _make_brain(self, llm_replies, *, custom_tools=None):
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
        brain = AgentBrain(registry=reg, app_index=idx, llm_client=llm, base_max_calls=6, hard_max_calls=8)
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


if __name__ == "__main__":
    unittest.main()
