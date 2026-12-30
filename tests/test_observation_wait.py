"""
Phase 1A Offline Tests: Observation Wait, Refresh Freshness Gate & Real WinRT OCR Counterexamples.

Covers:
1. Seed 202 replay: list updates 31 ms after click, waiter starts 462 ms later -> immediate READY (<< 50 ms).
2. Seed 201 replay: refresh -> draft C relocated to position 4.
3. Codex residual "已刷新" counterexample: previous ABCD with "已刷新" MUST NOT pass!
4. Loading overlay with WinRT inter-char spaces ("加 载 中 ，") -> MUST wait, NOT click!
5. Order unchanged (ABCD -> ABCD): bare new frame/timestamp times out; loading->ready or content_version bump succeeds!
6. Cursor blink / unrelated animation / timestamp-equal correlated frame (request_id).
7. Duplicate targets ("草稿 C" twice in CCAD) -> AMBIGUOUS fail-closed.
8. Focus loss, window swap, stale revision, and emergency stop -> immediate abort wakeup.
9. Real WinRT OCR integration on synthetic 960x540 JPEGs (previous_done, loading, current_done, duplicate CCAD).
"""

from __future__ import annotations

import io
import os
import threading
import time
import unittest
from typing import Any, Dict, List, Sequence

from PIL import Image, ImageDraw, ImageFont

from live_pilot.grounding import LocalFastGrounder
from live_pilot.observation_wait import (
    ObservationHub,
    WaitStatus,
    extract_ocr_signals,
    locate_unique_target,
    normalize_ocr_text,
)


def _line(text: str, x: float, y: float, w: float = 120.0, h: float = 30.0) -> Dict[str, Any]:
    chars = [ch for ch in text if not ch.isspace()]
    cw = w / max(1, len(chars))
    words = [
        {"text": ch, "x": round(x + i * cw, 1), "y": y, "w": round(cw, 1), "h": h}
        for i, ch in enumerate(chars)
    ]
    return {"text": text, "words": words}


def _make_list_ocr(order: Sequence[str], *, refreshed: bool = False, loading: bool = False) -> List[Dict[str, Any]]:
    lines = [_line("草 稿 列 表", 64, 50, 140, 30), _line("刷 新", 760, 50, 80, 30)]
    if refreshed:
        lines.append(_line("已 刷 新", 220, 50, 90, 30))
    for i, name in enumerate(order):
        lines.append(_line(f"草 稿 {name}", 420, 155 + i * 96, 120, 30))
    if loading:
        lines.append(_line("加 载 中 ，", 420, 255, 120, 30))
    return lines


def _render_synthetic_jpeg(
    order: str,
    *,
    refreshed: bool = False,
    loading: bool = False,
) -> bytes:
    w, h = 960, 540
    font = ImageFont.truetype(os.path.join(os.environ["WINDIR"], "Fonts", "msyh.ttc"), 26)
    im = Image.new("RGB", (w, h), "#edf2f9")
    d = ImageDraw.Draw(im)
    d.text((64, 65), "草稿列表" + ("   已刷新" if refreshed else ""), font=font, fill="#193155", anchor="lm")
    d.rectangle((722, 32, 892, 98), fill="#1257bd", outline="#cad7ed")
    d.text((807, 65), "刷新", font=font, fill="white", anchor="mm")
    for i, c in enumerate(order):
        box = (80, 136 + 96 * i, 880, 210 + 96 * i)
        d.rectangle(box, fill="white", outline="#cad7ed")
        d.text(((box[0] + box[2]) / 2, (box[1] + box[3]) / 2), "草稿 " + c, font=font, fill="#14284b", anchor="mm")
    if loading:
        ov = Image.new("RGBA", (w, h), (15, 23, 42, 195))
        im_rgba = Image.alpha_composite(im.convert("RGBA"), ov)
        d2 = ImageDraw.Draw(im_rgba)
        d2.rounded_rectangle([280, 210, 680, 330], radius=16, fill=(255, 255, 255, 255))
        d2.text((480, 270), "加载中...", font=font, fill="#193155", anchor="mm")
        im = im_rgba.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=65)
    return buf.getvalue()


class TestObservationWaitUnit(unittest.TestCase):
    def test_winrt_spaced_chinese_markers_normalized(self) -> None:
        self.assertEqual(normalize_ocr_text("加 载 中 ，"), "加载中")
        self.assertEqual(normalize_ocr_text("已 刷 新"), "已刷新")
        sig = extract_ocr_signals(_make_list_ocr(["A", "B", "C", "D"], refreshed=True, loading=True))
        self.assertTrue(sig.is_loading)
        self.assertTrue(sig.has_refreshed_marker)
        self.assertEqual(sig.draft_order, ("A", "B", "C", "D"))

    def test_seed_202_early_change_returns_immediately_without_3s_wait(self) -> None:
        """
        Replay of g5_local_grounder_250ms_t04_dynamic_reshuffle_select_s202:
        - UI refreshed & rendered 31 ms after click
        - Caller starts waiting 462 ms later (previously wasted 3013 ms in wait_for_change!)
        """
        hub = ObservationHub()
        hub.set_active_context("live_1", 1, "hwnd_pilot")
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="live_1",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["C", "A", "B", "E", "D"]),
        )
        baseline = hub.capture_refresh_baseline(init_obs, action_id="refresh_s202")
        # UI updates 31 ms later BEFORE wait_for_refresh_ready is even called
        hub.publish(
            window_id="hwnd_pilot",
            task_id="live_1",
            revision=1,
            frame_id="f_1",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["A", "E", "C", "B", "D"], refreshed=True),
        )
        res = hub.wait_for_refresh_ready(baseline, target_query="草稿 E", timeout_ms=3000.0)
        self.assertTrue(res.ok, res)
        self.assertEqual(res.evidence_kind, "list_order_changed")
        self.assertLess(res.wait_ms, 50.0)
        self.assertLess(res.extra_wait_after_ready_ms or 0.0, 50.0)
        assert res.target_match is not None
        # Draft E moved to row index 1 (y ~ 155 + 96 + 15 = 266 / 540 * 1000 ~ 493)
        self.assertAlmostEqual(res.target_match["point"]["y"], 493, delta=25)

    def test_seed_201_relocates_draft_c_to_row_4(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("live_1", 1, "hwnd_pilot")
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="live_1",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["D", "E", "B", "C", "A"]),
        )
        baseline = hub.capture_refresh_baseline(init_obs, action_id="refresh_s201")

        def _push_later() -> None:
            time.sleep(0.025)
            hub.publish(
                window_id="hwnd_pilot",
                task_id="live_1",
                revision=1,
                frame_id="f_1",
                img_w=960,
                img_h=540,
                ocr_lines=_make_list_ocr(["A", "B", "E", "C", "D"], refreshed=True),
            )

        th = threading.Thread(target=_push_later)
        th.start()
        res = hub.wait_for_refresh_ready(baseline, target_query="草稿 C", timeout_ms=1000.0)
        th.join(timeout=2.0)
        self.assertTrue(res.ok, res)
        assert res.target_match is not None
        # Row index 3 (4th row): y ~ 155 + 3*96 + 15 = 458 / 540 * 1000 ~ 848
        self.assertAlmostEqual(res.target_match["point"]["y"], 848, delta=25)

    def test_codex_residual_refreshed_marker_counterexample_blocked(self) -> None:
        """
        Codex review critical bug:
        Previous list ABCD still carries "已刷新" banner. Waiter MUST reject it (must NOT click C at row 3
        where D will appear after refresh!) and wait for the real BCDA frame (C at row 2).
        """
        hub = ObservationHub()
        hub.set_active_context("t1", 1, "hwnd_pilot")
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["A", "B", "C", "D"], refreshed=True),
        )
        baseline = hub.capture_refresh_baseline(init_obs)

        def _feed() -> None:
            time.sleep(0.015)
            # Stale ABCD with residual "已刷新" and a new frame_id!
            hub.publish(
                window_id="hwnd_pilot",
                task_id="t1",
                revision=1,
                frame_id="f_1_stale",
                img_w=960,
                img_h=540,
                ocr_lines=_make_list_ocr(["A", "B", "C", "D"], refreshed=True),
            )
            time.sleep(0.015)
            # Loading overlay with WinRT spaced Chinese "加 载 中 ，"
            hub.publish(
                window_id="hwnd_pilot",
                task_id="t1",
                revision=1,
                frame_id="f_2_loading",
                img_w=960,
                img_h=540,
                ocr_lines=_make_list_ocr(["A", "B", "C", "D"], refreshed=True, loading=True),
            )
            time.sleep(0.015)
            # Actual refreshed BCDA
            hub.publish(
                window_id="hwnd_pilot",
                task_id="t1",
                revision=1,
                frame_id="f_3_fresh",
                img_w=960,
                img_h=540,
                ocr_lines=_make_list_ocr(["B", "C", "D", "A"], refreshed=True),
            )

        th = threading.Thread(target=_feed)
        th.start()
        res = hub.wait_for_refresh_ready(baseline, target_query="草稿 C", timeout_ms=1000.0)
        th.join(timeout=2.0)
        self.assertTrue(res.ok, res)
        assert res.observation is not None and res.target_match is not None
        self.assertEqual(res.observation.frame_id, "f_3_fresh")
        self.assertTrue(res.loading_seen)
        # C is now Row 2 (y ~ 155 + 96 + 15 = 266 -> norm ~493), NOT Row 3 (norm ~670)!
        self.assertAlmostEqual(res.target_match["point"]["y"], 493, delta=25)

    def test_unchanged_order_requires_completion_evidence_not_bare_timestamp(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("t1", 1, "hwnd_pilot")
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ts_ms=1000.0,
            ocr_lines=_make_list_ocr(["A", "B", "C", "D"], refreshed=True),
            content_version=1,
            frame_fingerprint="fp_old",
        )
        baseline = hub.capture_refresh_baseline(init_obs)

        # Bare newer timestamp & same order (cursor blink) -> MUST timeout!
        hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_1_blink",
            img_w=960,
            img_h=540,
            ts_ms=1500.0,
            ocr_lines=_make_list_ocr(["A", "B", "C", "D"], refreshed=True),
            content_version=1,
            frame_fingerprint="fp_old",
        )
        r_to = hub.wait_for_refresh_ready(baseline, target_query="草稿 B", timeout_ms=40.0)
        self.assertEqual(r_to.status, WaitStatus.TIMEOUT)
        self.assertIn("residual_refreshed_marker", r_to.reason)

        # Now real completion via loading -> ready OR content_version bump -> READY!
        hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_2_ver",
            img_w=960,
            img_h=540,
            ts_ms=1500.0,  # Equal timestamp still accepted when content_version + frame_id prove freshness!
            ocr_lines=_make_list_ocr(["A", "B", "C", "D"], refreshed=True),
            content_version=2,
            frame_fingerprint="fp_new",
        )
        r_ok = hub.wait_for_refresh_ready(baseline, target_query="草稿 B", timeout_ms=200.0)
        self.assertTrue(r_ok.ok, r_ok)
        self.assertEqual(r_ok.evidence_kind, "content_version_bumped")

    def test_equal_timestamp_correlated_by_request_id(self) -> None:
        """Solves the fresh.py equal-timestamp flake using request_id correlation."""
        hub = ObservationHub()
        hub.set_active_context("t1", 1, "hwnd_pilot")
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_0",
            ts_ms=5000.0,
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["A", "B", "C", "D"]),
        )
        baseline = hub.capture_refresh_baseline(init_obs, request_id="cap_req_42")
        # Same timestamp, wrong request_id -> ignored
        hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_wrong",
            ts_ms=5000.0,
            request_id="cap_req_41",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["B", "C", "D", "A"], refreshed=True),
        )
        # Same timestamp, matching request_id -> ACCEPTED immediately!
        hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_0",  # even if frame_id label collides, request_id correlates this exact capture
            ts_ms=5000.0,
            request_id="cap_req_42",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["B", "C", "D", "A"], refreshed=True),
        )
        res = hub.wait_for_refresh_ready(baseline, target_query="草稿 C", timeout_ms=200.0)
        self.assertTrue(res.ok, res)
        assert res.observation is not None
        self.assertEqual(res.observation.request_id, "cap_req_42")

    def test_duplicate_target_fails_closed_as_ambiguous(self) -> None:
        hub = ObservationHub()
        hub.set_active_context("t1", 1, "hwnd_pilot")
        init_obs = hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_0",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["A", "B", "C", "D"]),
        )
        baseline = hub.capture_refresh_baseline(init_obs)
        hub.publish(
            window_id="hwnd_pilot",
            task_id="t1",
            revision=1,
            frame_id="f_1",
            img_w=960,
            img_h=540,
            ocr_lines=_make_list_ocr(["C", "C", "A", "D"], refreshed=True),
        )
        res = hub.wait_for_refresh_ready(baseline, target_query="草稿 C", timeout_ms=200.0)
        self.assertEqual(res.status, WaitStatus.AMBIGUOUS)
        self.assertIn("duplicate_target", res.reason)

    def test_exact_button_beats_refreshed_banner_but_duplicate_exact_fails_closed(self) -> None:
        lines = _make_list_ocr(["A", "B", "C", "D"], refreshed=True)
        status, payload = locate_unique_target("刷新", lines, 960, 540)
        self.assertEqual(status, "unique", payload)
        self.assertEqual(normalize_ocr_text(payload["label"]), "刷新")
        # Must point to the button on the right (x ~ 800 / 960 -> 833), NOT the "已刷新" banner (x ~ 265 / 960 -> 276)
        self.assertGreater(payload["point"]["x"], 700)

        dup_buttons = list(lines) + [_line("刷 新", 760, 460, 80, 30)]
        dup_status, dup_payload = locate_unique_target("刷新", dup_buttons, 960, 540)
        self.assertEqual(dup_status, "ambiguous", dup_payload)
        self.assertEqual(dup_payload.get("match_kind"), "exact")
        self.assertIn("duplicate_target_lines:2", dup_payload.get("reason", ""))

    def test_focus_loss_window_swap_stale_revision_and_estop_abort(self) -> None:
        for case in ("focus", "window", "revision", "estop"):
            hub = ObservationHub()
            hub.set_active_context("t1", 1, "hwnd_a")
            base_obs = hub.publish(
                window_id="hwnd_a",
                task_id="t1",
                revision=1,
                frame_id="f_0",
                img_w=960,
                img_h=540,
                ocr_lines=_make_list_ocr(["A", "B", "C", "D"]),
            )
            baseline = hub.capture_refresh_baseline(base_obs)

            if case == "focus":
                hub.publish(window_id="hwnd_a", task_id="t1", revision=1, frame_id="f_1", is_foreground=False)
                expected = WaitStatus.FOCUS_LOST
            elif case == "window":
                hub.publish(window_id="hwnd_b", task_id="t1", revision=1, frame_id="f_1", is_foreground=True)
                expected = WaitStatus.WINDOW_CHANGED
            elif case == "revision":
                hub.set_active_context("t1", 2, "hwnd_a")
                expected = WaitStatus.STALE_REVISION
            else:
                hub.trigger_emergency_stop("double_esc")
                expected = WaitStatus.EMERGENCY_STOP

            res = hub.wait_for_refresh_ready(baseline, target_query="草稿 C", timeout_ms=500.0)
            self.assertEqual(res.status, expected, f"case={case}: {res}")
            self.assertLess(res.wait_ms, 50.0)

    def test_real_winrt_ocr_residual_banner_loading_fresh_and_duplicate(self) -> None:
        """End-to-end WinRT OCR test matching Codex's exact synthetic counterexample."""
        grounder = LocalFastGrounder(vlm_fallback_url="", vlm_fallback_model="")
        try:
            grounder.warmup()
            ocr_prev = grounder.ocr.recognize(_render_synthetic_jpeg("ABCD", refreshed=True))
            ocr_load = grounder.ocr.recognize(_render_synthetic_jpeg("ABCD", refreshed=True, loading=True))
            ocr_fresh = grounder.ocr.recognize(_render_synthetic_jpeg("BCDA", refreshed=True))
            ocr_dup = grounder.ocr.recognize(_render_synthetic_jpeg("CCAD", refreshed=True))

            self.assertTrue(extract_ocr_signals(ocr_load["lines"]).is_loading)
            self.assertTrue(extract_ocr_signals(ocr_prev["lines"]).has_refreshed_marker)
            self.assertEqual(extract_ocr_signals(ocr_fresh["lines"]).draft_order, ("B", "C", "D", "A"))

            hub = ObservationHub()
            hub.set_active_context("ocr_e2e", 1, "hwnd_synth")
            b_obs = hub.publish(
                window_id="hwnd_synth",
                task_id="ocr_e2e",
                revision=1,
                frame_id="f0",
                img_w=960,
                img_h=540,
                ocr_lines=ocr_prev["lines"],
            )
            baseline = hub.capture_refresh_baseline(b_obs)
            # Push previous "已刷新" ABCD + loading overlay -> must NOT release click
            hub.publish(
                window_id="hwnd_synth",
                task_id="ocr_e2e",
                revision=1,
                frame_id="f1_prev",
                img_w=960,
                img_h=540,
                ocr_lines=ocr_prev["lines"],
            )
            hub.publish(
                window_id="hwnd_synth",
                task_id="ocr_e2e",
                revision=1,
                frame_id="f2_load",
                img_w=960,
                img_h=540,
                ocr_lines=ocr_load["lines"],
            )
            r_wait = hub.wait_for_refresh_ready(baseline, target_query="草稿 C", timeout_ms=40.0)
            self.assertEqual(r_wait.status, WaitStatus.TIMEOUT)
            self.assertTrue(r_wait.loading_seen)

            # Now real BCDA arrives -> immediately selects Row 2 C!
            hub.publish(
                window_id="hwnd_synth",
                task_id="ocr_e2e",
                revision=1,
                frame_id="f3_fresh",
                img_w=960,
                img_h=540,
                ocr_lines=ocr_fresh["lines"],
            )
            r_ok = hub.wait_for_refresh_ready(baseline, target_query="草稿 C", timeout_ms=200.0)
            self.assertTrue(r_ok.ok, r_ok)
            assert r_ok.target_match is not None
            py = round(r_ok.target_match["point"]["y"] * 539 / 1000.0)
            self.assertTrue(232 <= py <= 306, f"Expected Row 2 C (232..306), got y={py}")

            # Duplicate CCAD -> AMBIGUOUS fail-closed!
            dup_status, _ = locate_unique_target("草稿 C", ocr_dup["lines"], 960, 540)
            self.assertEqual(dup_status, "ambiguous")
        finally:
            grounder.close()


if __name__ == "__main__":
    unittest.main()
