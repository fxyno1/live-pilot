"""
Comprehensive Phase 1C-2 Acceptance Test Suite (testing real shared `ControlledMouseSession`).

Covers ALL 6 sections of `00-给Antigravity-Phase1C2一次完成任务书.md`:
1. Single-point geometry binding (move, resize, DPI, focus loss, occlusion, PID/HWND/hidden/min/destroyed).
2. Synchronized double-Esc vs send ordering (during rect check, occlusion check, in-flight send, polling wait).
3. Continuous on-demand frame polling (stale -> loading -> fresh, all-stale timeout, late frame isolation, stop on finish).
4. Input result classification (0/3, 1/3, 2/3, 3/3 + wrong screen, send exception).
5. Entrypoint safety guards (listener unavailable, NamedDesktopMutex duplicate block).
6. Shared pipeline V2 real-screenshot replay with real WinRT OCR (Seed 201 -> C, Seed 202 -> E).
"""

from __future__ import annotations

import threading
import time
import types
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from live_pilot.paths import WORK_DIR
from live_pilot.grounding import LocalFastGrounder
from live_pilot.observation_wait import ObservationHub, WaitStatus
from live_pilot.observers.pure_visual_pilot import detect_pilot_selected_row_blue
from live_pilot.phase1c2_controller import ControlledMouseSession, NamedDesktopMutex
from live_pilot.protocol import ActionStage
from live_pilot.safety import DoubleEscEmergencyListener

V2_DIR = WORK_DIR / "results/phase1c1_v2_20261222"
BASE_RECT = (191, 135, 1151, 895)
MOVED_RECT = (491, 235, 1451, 995)
RESIZED_RECT = (191, 135, 1251, 955)
PID = 100
HWND = 0x260


class _FakeListener:
    def __init__(self, cb: Callable[[str], None], *, running: bool = True) -> None:
        self._inner = DoubleEscEmergencyListener(cb)
        self._running = running
        self.start_error = "" if running else "mock_hook_failed"
        self.started = False
        self.stopped = False

    @property
    def is_running(self) -> bool:
        return self._running and self.started and not self.stopped

    def start(self) -> None:
        self.started = self._running

    def stop(self) -> None:
        self.stopped = True

    def trigger_double_esc(self) -> None:
        self._inner.record_escape_press(100.0)
        self._inner.record_escape_press(200.0)


class _FakeSystem:
    def __init__(
        self,
        *,
        rect: Tuple[int, int, int, int] = BASE_RECT,
        dpi: int = 144,
        pid: int = PID,
        fg: int = HWND,
        is_win: bool = True,
        is_vis: bool = True,
        is_icon: bool = False,
        occluded: bool = False,
        on_rect: Optional[Callable[[int], Tuple[int, int, int, int]]] = None,
        on_occ: Optional[Callable[[int], Tuple[bool, str]]] = None,
        on_send: Optional[Callable[[int, int], Tuple[bool, str]]] = None,
    ) -> None:
        self.rect = rect
        self.dpi = dpi
        self.pid = pid
        self.fg = fg
        self.is_win = is_win
        self.is_vis = is_vis
        self.is_icon = is_icon
        self.occluded = occluded
        self.on_rect = on_rect
        self.on_occ = on_occ
        self.on_send = on_send
        self.rect_calls = 0
        self.occ_calls = 0
        self.sent_points: List[Tuple[int, int]] = []

    def is_window(self, hwnd: int) -> bool:
        return self.is_win

    def is_window_visible(self, hwnd: int) -> bool:
        return self.is_vis

    def is_iconic(self, hwnd: int) -> bool:
        return self.is_icon

    def get_window_pid(self, hwnd: int) -> int:
        return self.pid

    def get_foreground_hwnd(self) -> int:
        return self.fg

    def get_client_rect_screen(self, hwnd: int) -> Tuple[int, int, int, int]:
        self.rect_calls += 1
        if self.on_rect is not None:
            return self.on_rect(self.rect_calls)
        return self.rect

    def get_window_dpi(self, hwnd: int) -> int:
        return self.dpi

    def check_target_point_occlusion(
        self,
        hwnd: int,
        client_rect_screen: Tuple[int, int, int, int],
        target_px: Tuple[int, int],
        target_bounds_norm: Optional[Dict[str, float]],
        img_w: int,
        img_h: int,
    ) -> Tuple[bool, str]:
        self.occ_calls += 1
        if self.on_occ is not None:
            return self.on_occ(self.occ_calls)
        return self.occluded, ("mock_cover" if self.occluded else "")

    def send_left_click(self, screen_x: int, screen_y: int) -> Tuple[bool, str]:
        self.sent_points.append((screen_x, screen_y))
        if self.on_send is not None:
            return self.on_send(screen_x, screen_y)
        return True, ""


class _ReplayObserver:
    def __init__(self, frames: Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any], int, int]], sequences: List[List[str]]) -> None:
        self.frames = frames
        self.sequences = sequences
        self._seq_by_req: Dict[str, int] = {}
        self._req_order: List[str] = []
        self._cap_seq = 0
        self.seen_requests: List[str] = []

    def _publish_stage(self, hub: ObservationHub, task_id: str, revision: int, request_id: str, stage: str):
        self._cap_seq += 1
        lines, ev, w, h = self.frames[stage]
        obs = hub.publish(
            window_id=f"hwnd_{HWND:x}",
            task_id=task_id,
            revision=revision,
            frame_id=f"f_{self._cap_seq}_{stage}",
            img_w=w,
            img_h=h,
            pid=PID,
            hwnd=HWND,
            request_id=request_id,
            capture_seq=self._cap_seq,
            capture_ts_ms=time.perf_counter() * 1000.0,
            ocr_lines=lines,
            meta={
                "selection_evidence": ev,
                "client_rect_screen": list(BASE_RECT),
                "dpi": 144,
            },
        )
        return types.SimpleNamespace(jpeg_bytes=b""), obs, 0.0

    def capture_and_publish(self, hub: ObservationHub, *, task_id: str, revision: int, request_id: str = ""):
        self.seen_requests.append(request_id)
        if request_id not in self._seq_by_req:
            idx = len(self._req_order)
            self._req_order.append(request_id)
            self._seq_by_req[request_id] = 0
        else:
            idx = self._req_order.index(request_id)
        seq_list = self.sequences[min(idx, len(self.sequences) - 1)]
        pos = self._seq_by_req[request_id]
        stage = seq_list[min(pos, len(seq_list) - 1)]
        self._seq_by_req[request_id] = pos + 1
        return self._publish_stage(hub, task_id, revision, request_id, stage)


def _line(text: str, x: float, y: float, w: float = 200.0, h: float = 30.0) -> Dict[str, Any]:
    chars = [ch for ch in text if not ch.isspace()]
    cw = w / max(1, len(chars))
    return {
        "text": text,
        "words": [{"text": ch, "x": round(x + i * cw, 1), "y": y, "w": round(cw, 1), "h": h} for i, ch in enumerate(chars)],
    }


def _loading_frame() -> Tuple[List[Dict[str, Any]], Dict[str, Any], int, int]:
    return [_line("加 载 中 ，", 400, 350, 160, 40)], {"blue_selected_row_1based": None, "blue_ambiguous": False}, 960, 760


class TestPhase1C2Batch(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.v2_frames: Dict[int, Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any], int, int]]] = {}
        if not (V2_DIR / "init_201.jpg").exists():
            return
        g = LocalFastGrounder(vlm_fallback_url="", vlm_fallback_model="")
        try:
            g.warmup()
            for seed in (201, 202):
                d: Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any], int, int]] = {}
                for stage in ("init", "refreshed", "selected"):
                    raw = (V2_DIR / f"{stage}_{seed}.jpg").read_bytes()
                    o = g.ocr.recognize(raw)
                    assert o.get("ok")
                    lines = list(o.get("lines") or [])
                    ev = detect_pilot_selected_row_blue(raw, ocr_lines=lines)
                    d[stage] = (lines, ev, int(o["width"]), int(o["height"]))
                d["loading"] = _loading_frame()
                cls.v2_frames[seed] = d
        finally:
            g.close()

    def _make_session(self, seed: int, sequences: List[List[str]], sys_ops: _FakeSystem, *, listener_running: bool = True, poll_ms: float = 5.0):
        frames = self.v2_frames[seed]
        hub = ObservationHub()
        obs_obj = _ReplayObserver(frames, sequences)
        listener_box: List[_FakeListener] = []

        def _factory(cb):
            fl = _FakeListener(cb, running=listener_running)
            listener_box.append(fl)
            return fl

        sess = ControlledMouseSession(
            hub=hub,
            observer=obs_obj,
            system=sys_ops,
            bound_pid=PID,
            bound_hwnd=HWND,
            task_id=f"t_{seed}",
            revision=1,
            poll_interval_ms=poll_ms,
            require_listener_running=True,
            listener_factory=_factory,
        )
        _, init_obs, _ = obs_obj._publish_stage(hub, f"t_{seed}", 1, "init_req", "init")
        return sess, hub, init_obs, listener_box[0], obs_obj

    def test_geometry_binding_blocks_move_resize_dpi_focus_occ_and_window_swap(self) -> None:
        if 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")
        cases = [
            ("move", _FakeSystem(rect=MOVED_RECT), "client_rect_changed"),
            ("resize", _FakeSystem(rect=RESIZED_RECT), "client_rect_changed"),
            ("dpi", _FakeSystem(dpi=192), "dpi_changed"),
            ("focus", _FakeSystem(fg=0x999), "focus_lost"),
            ("occ", _FakeSystem(occluded=True), "target_point_occluded"),
            ("pid", _FakeSystem(pid=PID + 1), "pid_changed"),
            ("hidden", _FakeSystem(is_vis=False), "window_hidden"),
            ("minimized", _FakeSystem(is_icon=True), "window_minimized"),
            ("destroyed", _FakeSystem(is_win=False), "window_destroyed"),
        ]
        for name, sys_ops, expected in cases:
            sess, _, init_obs, _, _ = self._make_session(202, [["refreshed"], ["selected"]], sys_ops)
            res = sess.run_two_step(initial_obs=init_obs, target_draft="草稿 E", wait_timeout_ms=200.0)
            self.assertFalse(res.ok, f"{name}: {res}")
            self.assertEqual(len(sys_ops.sent_points), 0, f"{name}: leaked send! {sys_ops.sent_points}")
            self.assertEqual(sess.system_send_calls, 0, name)
            self.assertIn(expected, res.reason, f"{name}: {res.reason}")

    def test_double_esc_during_rect_or_occlusion_check_causes_zero_sends(self) -> None:
        if 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")
        for where in ("rect", "occ"):
            holder: List[_FakeListener] = []

            def _on_rect(_n):
                if where == "rect":
                    holder[0].trigger_double_esc()
                return BASE_RECT

            def _on_occ(_n):
                if where == "occ":
                    holder[0].trigger_double_esc()
                return False, ""

            sys_ops = _FakeSystem(on_rect=_on_rect, on_occ=_on_occ)
            sess, hub, init_obs, listener, _ = self._make_session(202, [["refreshed"], ["selected"]], sys_ops)
            holder.append(listener)
            res = sess.run_two_step(initial_obs=init_obs, target_draft="草稿 E", wait_timeout_ms=300.0)
            audit = sess.audit_summary()
            self.assertFalse(res.ok, f"{where}: {res}")
            self.assertEqual(len(sys_ops.sent_points), 0, f"{where}: leaked send!")
            self.assertEqual(audit["system_send_calls"], 0, where)
            self.assertEqual(audit["post_estop_send_calls"], 0, where)
            self.assertIsNotNone(audit["estop_requested_ms"], where)
            self.assertIsNotNone(audit["frozen_ms"], where)
            # Confirm NO self-resume after stop
            self.assertIsNotNone(hub.is_aborted(sess.task_id, sess.revision))

    def test_double_esc_in_flight_send_no_deadlock_and_blocks_step2(self) -> None:
        if 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")
        holder: List[_FakeListener] = []

        def _on_send(_x: int, _y: int) -> Tuple[bool, str]:
            # Fire double-Esc RIGHT INSIDE send_left_click to prove zero deadlock & honest in-flight reporting!
            holder[0].trigger_double_esc()
            return True, ""

        sys_ops = _FakeSystem(on_send=_on_send)
        sess, hub, init_obs, listener, _ = self._make_session(202, [["refreshed"], ["selected"]], sys_ops)
        holder.append(listener)
        res = sess.run_two_step(initial_obs=init_obs, target_draft="草稿 E", wait_timeout_ms=300.0)
        audit = sess.audit_summary()
        self.assertFalse(res.ok, res)
        self.assertEqual(res.status, "cancelled")
        self.assertEqual(len(sys_ops.sent_points), 1)
        self.assertTrue(audit["in_flight_at_estop"])
        self.assertEqual(audit["post_estop_send_calls"], 0)
        self.assertIsNotNone(audit["frozen_ms"])
        self.assertIsNotNone(hub.is_aborted(sess.task_id, sess.revision))

    def test_double_esc_during_polling_wait_wakes_immediately(self) -> None:
        if 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")
        sys_ops = _FakeSystem()
        sess, _, init_obs, listener, _ = self._make_session(202, [["init"], ["selected"]], sys_ops, poll_ms=10.0)

        def _esc_later():
            time.sleep(0.05)
            listener.trigger_double_esc()

        t = threading.Thread(target=_esc_later, daemon=True)
        t.start()
        t0 = time.perf_counter() * 1000.0
        res = sess.run_two_step(initial_obs=init_obs, target_draft="草稿 E", wait_timeout_ms=2000.0)
        elapsed = time.perf_counter() * 1000.0 - t0
        t.join(timeout=1.0)
        self.assertEqual(res.status, "cancelled")
        self.assertLess(elapsed, 400.0)
        self.assertEqual(len(sys_ops.sent_points), 1)

    def test_continuous_polling_stale_loading_fresh_and_all_stale_timeout(self) -> None:
        if 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")
        # 1) Old -> loading -> fresh on Step 1, old -> fresh on Step 2
        sys_ok = _FakeSystem()
        sess_ok, _, init_ok, _, obs_ok = self._make_session(
            202,
            [["init", "loading", "refreshed"], ["refreshed", "selected"]],
            sys_ok,
            poll_ms=5.0,
        )
        res_ok = sess_ok.run_two_step(initial_obs=init_ok, target_draft="草稿 E", wait_timeout_ms=500.0)
        self.assertTrue(res_ok.ok, res_ok)
        self.assertEqual(len(sys_ok.sent_points), 2)
        self.assertGreaterEqual(len(obs_ok.seen_requests), 5)

        # 2) Always stale until timeout -> multiple read-only captures, ZERO re-click!
        sys_to = _FakeSystem()
        sess_to, _, init_to, _, obs_to = self._make_session(202, [["init"]], sys_to, poll_ms=10.0)
        res_to = sess_to.run_two_step(initial_obs=init_to, target_draft="草稿 E", wait_timeout_ms=80.0)
        self.assertEqual(res_to.status, "timeout")
        self.assertEqual(len(sys_to.sent_points), 1)
        self.assertGreaterEqual(len(obs_to.seen_requests), 2)

    def test_input_results_0_1_2_3_of_3_exception_and_wrong_screen(self) -> None:
        if 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")

        # 0/3 -> ABORTED, not frozen
        s0 = _FakeSystem(on_send=lambda x, y: (False, "not_sent:sendinput_returned_0"))
        sess0, h0, o0, _, _ = self._make_session(202, [["refreshed"], ["selected"]], s0)
        r0 = sess0.run_two_step(initial_obs=o0, target_draft="草稿 E", wait_timeout_ms=150.0)
        self.assertEqual(r0.status, "aborted")
        self.assertFalse(h0.is_frozen())
        self.assertEqual(r0.side_effects[0].stage, ActionStage.ABORTED)
        self.assertFalse(r0.side_effects[0].executed)

        # 1/3, 2/3, exception -> UNKNOWN_IN_FLIGHT, frozen, no retry, only 1 call!
        for label, fn in (
            ("1/3", lambda x, y: (False, "partial_sendinput:1/3")),
            ("2/3", lambda x, y: (False, "partial_sendinput:2/3")),
            ("exc", lambda x, y: (_ for _ in ()).throw(RuntimeError("boom"))),
        ):
            sx = _FakeSystem(on_send=fn)
            sessx, hx, ox, _, _ = self._make_session(202, [["refreshed"], ["selected"]], sx)
            rx = sessx.run_two_step(initial_obs=ox, target_draft="草稿 E", wait_timeout_ms=150.0)
            self.assertEqual(rx.status, "unknown_in_flight", f"{label}: {rx}")
            self.assertTrue(hx.is_frozen(), label)
            self.assertEqual(len(sx.sent_points), 1, label)

        # 3/3 ok receipt, WRONG screen (selecting E resulted in seed 201 C selected!) -> WRONG_TARGET!
        bad_frames = dict(self.v2_frames[202])
        bad_frames["wrong_sel"] = self.v2_frames[201]["selected"]
        hub_w = ObservationHub()
        obs_w = _ReplayObserver(bad_frames, [["refreshed"], ["wrong_sel"]])
        sw = _FakeSystem()
        sessw = ControlledMouseSession(
            hub=hub_w,
            observer=obs_w,
            system=sw,
            bound_pid=PID,
            bound_hwnd=HWND,
            task_id="t_wrong",
            revision=1,
            poll_interval_ms=5.0,
            require_listener_running=True,
            listener_factory=lambda cb: _FakeListener(cb),
        )
        _, ow0, _ = obs_w._publish_stage(hub_w, "t_wrong", 1, "init_req", "init")
        rw = sessw.run_two_step(initial_obs=ow0, target_draft="草稿 E", wait_timeout_ms=200.0)
        self.assertFalse(rw.ok, rw)
        self.assertEqual(rw.status, "wrong_target", rw)

    def test_listener_unavailable_and_named_mutex_guard(self) -> None:
        if 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")
        sys_ops = _FakeSystem()
        sess, _, init_obs, _, _ = self._make_session(202, [["refreshed"], ["selected"]], sys_ops, listener_running=False)
        res = sess.run_two_step(initial_obs=init_obs, target_draft="草稿 E", wait_timeout_ms=150.0)
        self.assertFalse(res.ok)
        self.assertIn("estop_listener_unavailable", res.reason)
        self.assertEqual(len(sys_ops.sent_points), 0)

        m1 = NamedDesktopMutex("Local\\LivePilot_TestMutex_Unit")
        m2 = NamedDesktopMutex("Local\\LivePilot_TestMutex_Unit")
        ok1, _ = m1.acquire()
        self.assertTrue(ok1)
        try:
            ok2, err2 = m2.acquire()
            self.assertFalse(ok2)
            self.assertIn("another_instance_running", err2)
        finally:
            m1.release()

    def test_shared_pipeline_v2_replay_201_c_and_202_e(self) -> None:
        if 201 not in self.v2_frames or 202 not in self.v2_frames:
            self.skipTest("V2 frames missing")
        for seed, target_draft, exp_pt2, exp_ev in (
            (201, "草稿 C", [320, 651], "selection_confirmed_multi_evidence"),
            (202, "草稿 E", [318, 454], "selection_confirmed"),
        ):
            sys_ops = _FakeSystem()
            sess, _, init_obs, _, _ = self._make_session(
                seed,
                [["init", "refreshed"], ["refreshed", "selected"]],
                sys_ops,
                poll_ms=5.0,
            )
            res = sess.run_two_step(initial_obs=init_obs, target_draft=target_draft, wait_timeout_ms=400.0)
            self.assertTrue(res.ok, f"seed={seed}: {res}")
            audit = sess.audit_summary()
            self.assertEqual(audit["system_send_calls"], 2)
            self.assertEqual(audit["send_audit"][0]["checked_screen_xy"], [299, 253])
            self.assertEqual(audit["send_audit"][0]["sent_screen_xy"], [299, 253])
            self.assertEqual(audit["send_audit"][1]["checked_screen_xy"], exp_pt2)
            self.assertEqual(audit["send_audit"][1]["sent_screen_xy"], exp_pt2)
            sel_tl = [e for e in res.timeline if e.phase == "confirm_select"][0]
            self.assertEqual(sel_tl.evidence_kind, exp_ev)


if __name__ == "__main__":
    unittest.main()
