"""Offline unit tests for the redesigned Pilot pointer rendering & real-time motion engine."""

from __future__ import annotations

import math
import queue
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from live_pilot.aa_overlay import (
    _CURSOR_BGRA_CACHE,
    render_aa_cursor_bgra_cached,
    render_aa_cursor_rgba,
)
from live_pilot.pilot_cursor_engine import (
    PilotCursorMotion,
    compute_click_press_scale,
    plan_move_duration_s,
)
from live_pilot.skydive_overlay_app import SkydiveOverlayApp
from live_pilot.visual_mouse import IndependentVisualMouseDriver


class PilotCursorRenderingTests(unittest.TestCase):
    def test_no_clipping_and_stable_hotspot_across_angles_scales_and_ripples(self):
        for scale in (1.0, 1.25, 1.5):
            for angle in (-0.24, 0.0, 0.24):
                for ring in (None, 0.0, 0.25, 0.6, 1.0):
                    img, hot = render_aa_cursor_rgba(
                        angle_rad=angle,
                        scale=scale,
                        click_ring_prog=ring,
                        ss=4,
                    )
                    self.assertEqual(img.mode, "RGBA")
                    arr = np.asarray(img)
                    alpha = arr[:, :, 3]
                    # 1px outer frame must stay completely transparent (zero clipping)
                    self.assertEqual(int(alpha[0, :].max()), 0, f"top clipped: {scale},{angle},{ring}")
                    self.assertEqual(int(alpha[-1, :].max()), 0, f"bottom clipped: {scale},{angle},{ring}")
                    self.assertEqual(int(alpha[:, 0].max()), 0, f"left clipped: {scale},{angle},{ring}")
                    self.assertEqual(int(alpha[:, -1].max()), 0, f"right clipped: {scale},{angle},{ring}")
                    # Hotspot neighborhood must carry opaque tip geometry
                    hx, hy = hot
                    patch_a = alpha[hy - 1 : hy + 3, hx - 1 : hx + 3]
                    self.assertGreater(int(patch_a.max()), 180, f"hotspot empty: {scale},{angle},{ring}")

    def test_distinctive_palette_contrast_and_press_rebound_curve(self):
        img, _hot = render_aa_cursor_rgba(angle_rad=0.0, scale=1.0, click_ring_prog=None, ss=4)
        arr = np.asarray(img)
        opaque = arr[arr[:, :, 3] > 220]
        # A solid, slightly warm white wedge, no interior cutout or colored decoration.
        self.assertGreater(len(opaque), 90)
        self.assertGreater(np.mean(opaque[:, :3].min(axis=1) > 225), 0.88)
        self.assertFalse(np.any(opaque[:, 2].astype(int) - opaque[:, 0] > 20))
        x, y = _hot
        self.assertTrue(np.all(arr[y+14, x+4:x+13, 3] > 220))
        self.assertLess(arr[y+6, x+12, 3], 45)
        self.assertLess(arr[y+16, x-3, 3], 45)

        # Press-down -> gentle rebound -> clean 1.0 settle
        s_start = compute_click_press_scale(0.0)
        s_press = compute_click_press_scale(0.28)
        s_rebound = compute_click_press_scale(0.72)
        s_end = compute_click_press_scale(1.0)
        self.assertAlmostEqual(s_start, 1.0, places=3)
        self.assertLess(s_press, 0.92)
        self.assertGreater(s_rebound, 1.005)
        self.assertLess(s_rebound, 1.03)
        self.assertAlmostEqual(s_end, 1.0, places=3)

    def test_cached_bgra_interface_and_lru_hit(self):
        _CURSOR_BGRA_CACHE.clear()
        b1, sz1, hot1 = render_aa_cursor_bgra_cached(angle_rad=0.101, scale=1.0, click_ring_prog=None, ss=4)
        b2, sz2, hot2 = render_aa_cursor_bgra_cached(angle_rad=0.104, scale=1.0, click_ring_prog=None, ss=4)
        self.assertIs(b1, b2)
        self.assertEqual(sz1, sz2)
        self.assertEqual(hot1, hot2)
        self.assertEqual(len(b1), sz1[0] * sz1[1] * 4)


class PilotCursorMotionTests(unittest.TestCase):
    def test_frame_rate_independent_real_time_curve(self):
        m60 = PilotCursorMotion(10.0, 20.0)
        m30 = PilotCursorMotion(10.0, 20.0)
        m60.set_target(410.0, 320.0, now=10.0)
        m30.set_target(410.0, 320.0, now=10.0)

        # Advance both to the exact same wall-clock timestamp (t = 10.10s) at 60Hz vs 30Hz
        for i in range(1, 7):
            f60 = m60.step(10.0 + i / 60.0)
        for i in range(1, 4):
            f30 = m30.step(10.0 + i / 30.0)
        self.assertAlmostEqual(f60.x, f30.x, places=2)
        self.assertAlmostEqual(f60.y, f30.y, places=2)

    def test_click_ripple_waits_until_hotspot_arrives(self):
        m = PilotCursorMotion(0.0, 0.0)
        m.set_target(500.0, 250.0, now=1.0, click=True)
        mid = m.step(1.08)
        self.assertFalse(mid.at_target)
        self.assertIsNone(mid.click_ring_prog)  # Never fire ripple mid-flight!
        self.assertNotEqual(mid.angle_rad, 0.0)
        self.assertLessEqual(abs(mid.angle_rad), 0.24)

        dur = plan_move_duration_s(math.hypot(500.0, 250.0))
        arrived = m.step(1.0 + dur + 0.01)
        self.assertTrue(arrived.at_target)
        self.assertEqual((arrived.x, arrived.y), (500.0, 250.0))
        self.assertIsNotNone(arrived.click_ring_prog)

        # Advance past click animation and tilt settle
        t = 1.0 + dur + 0.01
        for _ in range(12):
            t += 1.0 / 60.0
            done = m.step(t)
        self.assertIsNone(done.click_ring_prog)
        self.assertEqual(done.angle_rad, 0.0)
        self.assertFalse(done.animating)

    def test_continuous_retargeting_is_smooth_and_bounded(self):
        m = PilotCursorMotion(0.0, 0.0)
        m.set_target(600.0, 0.0, now=0.0)
        prev = m.step(0.08)
        # Retarget mid-flight to an orthogonal destination
        m.set_target(250.0, 420.0, now=0.08)
        max_step = 0.0
        for i in range(1, 25):
            cur = m.step(0.08 + i / 60.0)
            step_d = math.hypot(cur.x - prev.x, cur.y - prev.y)
            max_step = max(max_step, step_d)
            # Must not wildly overshoot past bounding box
            self.assertGreaterEqual(cur.x, -40.0)
            self.assertLessEqual(cur.x, 640.0)
            self.assertGreaterEqual(cur.y, -40.0)
            self.assertLessEqual(cur.y, 460.0)
            prev = cur
        self.assertEqual((prev.x, prev.y), (250.0, 420.0))
        self.assertLess(max_step, 80.0)

    def test_streaming_waypoints_avoid_double_lag(self):
        # Simulate visual_mouse._animate_overlay_to streaming waypoints every 14ms
        m = PilotCursorMotion(0.0, 0.0)
        t = 5.0
        waypoints = [(80.0, 40.0), (190.0, 95.0), (310.0, 155.0), (410.0, 205.0), (470.0, 235.0), (500.0, 250.0)]
        for idx, (wx, wy) in enumerate(waypoints):
            is_last = idx == len(waypoints) - 1
            m.set_target(wx, wy, now=t, click=is_last)
            frame = m.step(t + 0.014)
            t += 0.014
        # Within 2 frames (~33ms) after the last waypoint, hotspot must already land & trigger click
        f_land = m.step(t + 0.032)
        self.assertTrue(f_land.at_target)
        self.assertEqual((f_land.x, f_land.y), (500.0, 250.0))
        self.assertIsNotNone(f_land.click_ring_prog)

    def test_visual_mouse_animate_overlay_to_reaches_exact_target_and_respects_yield(self):
        pts = []
        vm = IndependentVisualMouseDriver(
            gate=None,
            input_monitor=None,
            on_point=lambda x, y, st, lbl, bbox: pts.append((x, y, st)),
        )
        vm._last_overlay_xy = (10, 20)
        token = threading.Event()
        ok, why = vm._animate_overlay_to(310, 220, token=token, baseline_user_events=0, step_delay_s=0.008, state="click")
        self.assertTrue(ok, why)
        self.assertGreaterEqual(len(pts), 2)
        self.assertEqual(pts[-1], (310, 220, "click"))
        self.assertTrue(all(st == "hover" for _, _, st in pts[:-1]))

    def test_tk_fallback_and_idle_deduplication(self):
        app = object.__new__(SkydiveOverlayApp)
        app.root = Mock()
        app.canvas = Mock()
        app.canvas.create_oval.return_value = 101
        app.canvas.create_polygon.side_effect = [102, 103, 104, 105, 106, 107, 108, 109]
        app.ui_q = queue.Queue()
        app.closing = False
        app._cursor_pos = (100.0, 100.0)
        app._cursor_angle = 0.0
        app._aa_cursor_win = None
        app._aa_cursor_ok = False
        app.dpi_scale = 1.0
        app._cursor_ids, app.cursor_trail, app._box_items = [], [], []
        app._annotations, app._caption_ids = [], []
        app.ui_q.put(("point", None, (100, 100, "click", "", None)))
        with patch("live_pilot.skydive_overlay_app.time.monotonic") as clock:
            clock.return_value = 10.0
            app._ui_tick()
            self.assertGreaterEqual(len(app._cursor_ids), 2)
            app._hide_cursor()
            self.assertEqual(app._cursor_ids, [])
            self.assertFalse(app._cursor_animating(10.0))


if __name__ == "__main__":
    unittest.main()
