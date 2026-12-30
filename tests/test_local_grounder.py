"""Tests for LocalFastGrounder (Tier 1 WinRT OCR + OpenAI-compatible loopback server)."""

from __future__ import annotations

import base64
import json
import unittest
import urllib.request
from pathlib import Path

from live_pilot.paths import WORK_DIR
from live_pilot.grounding import (
    LocalFastGrounder,
    LocalGroundingServer,
    extract_query_from_openai_messages,
    match_query_to_ocr_lines,
)

DRAFT_FRAME = WORK_DIR / "data/g1_default_250ms/runs/live-live_1-1797767457662/frames/f_1.jpg"
CANVAS_FRAME = WORK_DIR / "data/g1_default_250ms/runs/live-live_1-1797767569110/frames/f_1.jpg"


def _build_sidecar_openai_request(query: str, image_bytes: bytes, w: int = 924, h: int = 707) -> dict:
    prompt = (
        f'Locate the UI target from this voice instruction: {json.dumps(query, ensure_ascii=False)}.\n'
        f'The screenshot shows the full active window and is {w}x{h} pixels.\n'
        'Use normalized coordinates on a 0..1000 grid relative to the screenshot.'
    )
    return {
        "model": "local-fast-grounder",
        "temperature": 0,
        "max_tokens": 160,
        "messages": [
            {"role": "system", "content": "You are a precise GUI grounding model. Return strict JSON only."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")},
                    },
                ],
            },
        ],
    }


class TestLocalGrounder(unittest.TestCase):
    def test_extract_query_and_status_bar_deprioritization_unit(self) -> None:
        raw = b"\xff\xd8\xff\xd9"
        req = _build_sidecar_openai_request("保存副本按钮", raw)
        q, img = extract_query_from_openai_messages(req["messages"])
        self.assertEqual(q, "保存副本按钮")
        self.assertEqual(img, raw)

        # Synthetic OCR lines: exact button at y=460 vs status bar echoing the text at y=675
        lines = [
            {
                "text": "保 存 副 本",
                "words": [
                    {"text": "保", "x": 235, "y": 459, "w": 28, "h": 29},
                    {"text": "存", "x": 265, "y": 459, "w": 28, "h": 29},
                    {"text": "副", "x": 295, "y": 459, "w": 28, "h": 29},
                    {"text": "本", "x": 325, "y": 459, "w": 30, "h": 29},
                ],
            },
            {
                "text": "纯 画 布 模 式 | 最 近 命 中 ： 保 存 副 本",
                "words": [
                    {"text": "纯画布模式|最近命中：", "x": 34, "y": 668, "w": 240, "h": 26},
                    {"text": "保存副本", "x": 276, "y": 668, "w": 106, "h": 26},
                ],
            },
        ]
        res = match_query_to_ocr_lines("保存副本", lines, img_w=924, img_h=707)
        self.assertTrue(res["found"])
        # Must pick the dedicated button (~y=669/1000), NOT the bottom status bar (~y=963/1000)!
        self.assertLess(res["point"]["y"], 750)
        self.assertGreater(res["point"]["y"], 600)

    def test_real_winrt_ocr_server_draft_list_and_pure_canvas_speed_and_accuracy(self) -> None:
        if not DRAFT_FRAME.exists() or not CANVAS_FRAME.exists():
            self.skipTest("Sample Phase 0A-1 frames not present")

        srv = LocalGroundingServer(grounder=LocalFastGrounder())
        base_url = srv.start(warmup=True)
        try:
            draft_bytes = DRAFT_FRAME.read_bytes()
            canvas_bytes = CANVAS_FRAME.read_bytes()

            def _call(query: str, img: bytes) -> dict:
                body = _build_sidecar_openai_request(query, img)
                req = urllib.request.Request(
                    f"{base_url}/chat/completions",
                    data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    wire = json.loads(resp.read().decode("utf-8"))
                return json.loads(wire["choices"][0]["message"]["content"])

            # 1. Draft list: 刷新列表, 草稿 B, 打开预览
            r_ref = _call("刷新列表", draft_bytes)
            self.assertTrue(r_ref["found"], r_ref)
            # Pixel box [67..171, 150..176] on 924x707 -> norm x~129, y~231
            self.assertAlmostEqual(r_ref["point"]["x"], 129, delta=35)
            self.assertAlmostEqual(r_ref["point"]["y"], 231, delta=35)

            r_b = _call("草稿 B", draft_bytes)
            self.assertTrue(r_b["found"], r_b)
            # Pixel box [59..182, 550..578] on 924x707 -> norm x~145, y~798
            self.assertAlmostEqual(r_b["point"]["y"], 798, delta=40)

            r_prev = _call("打开预览", draft_bytes)
            self.assertTrue(r_prev["found"], r_prev)
            # Pixel box [251..355, 150..176] -> norm x~328, y~231
            self.assertAlmostEqual(r_prev["point"]["x"], 328, delta=35)
            self.assertAlmostEqual(r_prev["point"]["y"], 231, delta=35)

            # 2. Pure Canvas (no Win32 child button controls!): 保存副本 & 导出草稿
            r_save = _call("保存副本", canvas_bytes)
            self.assertTrue(r_save["found"], r_save)
            # Button box [235..355, 459..488] -> norm x~319, y~670 (NOT status bar at y~963!)
            self.assertAlmostEqual(r_save["point"]["x"], 319, delta=40)
            self.assertAlmostEqual(r_save["point"]["y"], 670, delta=40)

            r_exp = _call("导出草稿", canvas_bytes)
            self.assertTrue(r_exp["found"], r_exp)
            # Button box [565..684, 458..487] -> norm x~676, y~668
            self.assertAlmostEqual(r_exp["point"]["x"], 676, delta=40)
            self.assertAlmostEqual(r_exp["point"]["y"], 668, delta=40)

            # 3. Non-existent target MUST fail closed (found=False)
            r_miss = _call("不存在的支付按钮", draft_bytes)
            self.assertFalse(r_miss["found"], r_miss)

            # 4. Warm median latency MUST be vastly faster than 6,000ms cloud grounder (< 250 ms)
            st = srv.grounder.stats()
            self.assertEqual(st["tier1_ocr_hits"], 5)
            self.assertEqual(st["misses"], 1)
            self.assertIsNotNone(st["p50_ms"])
            self.assertLess(st["p50_ms"], 250.0, f"Local grounder too slow: {st}")
        finally:
            srv.stop()

    def test_vlm_markdown_json_parser_handles_fenced_output(self) -> None:
        raw = '```json\n{"found":true,"point":{"x":830,"y":80},"confidence":0.92,"label":"red close"}\n```'
        parsed = LocalFastGrounder._parse_json_object(raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["found"])
        self.assertEqual(parsed["point"], {"x": 830, "y": 80})


if __name__ == "__main__":
    unittest.main()
