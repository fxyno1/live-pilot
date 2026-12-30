"""
Local Two-Tier Grounder Real Hardware Benchmark (RTX 4060 8GB + Windows WinRT OCR):
Evaluates LocalGroundingServer over real OpenAI-compatible HTTP on 3 UI categories:
  1. Real draft_list screenshot (text buttons + list items) -> Tier 1 WinRT OCR
  2. Real canvas_only screenshot (painted Canvas buttons, no Win32 controls) -> Tier 1 WinRT OCR
  3. Synthetic icon-only toolbar (ZERO text: red X, blue play triangle, green checkmark, yellow star)
     -> Tier 1 misses -> Tier 2 local Ollama qwen3-vl:4b on RTX 4060!

Outputs real measured latencies & hit accuracy to the configured results directory.
"""

from __future__ import annotations

import base64
import io
import json
import math
import statistics
import uuid
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Tuple

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from live_pilot.paths import WORK_DIR
from live_pilot.grounding import LocalFastGrounder, LocalGroundingServer

DRAFT_FRAME = WORK_DIR / "data/g1_default_250ms/runs/live-live_1-1797767457662/frames/f_1.jpg"
CANVAS_FRAME = WORK_DIR / "data/g1_default_250ms/runs/live-live_1-1797767569110/frames/f_1.jpg"
RUN_DIR = (WORK_DIR / "results") / f"local_grounder_{uuid.uuid4().hex[:10]}"
OUT_PATH = RUN_DIR / "local_grounder_bench.json"
ICON_IMG_PATH = RUN_DIR / "synthetic_icons_zero_text.jpg"


def build_zero_text_icon_image() -> Tuple[bytes, int, int, Dict[str, Tuple[int, int, int, int]]]:
    """Generate a 920x660 dark-UI image containing 4 crisp icon-only buttons with ZERO text."""
    w, h = 920, 660
    img = Image.new("RGB", (w, h), (15, 23, 42))
    draw = ImageDraw.Draw(img)

    # Toolbar panel background
    draw.rounded_rectangle([60, 180, 860, 480], radius=16, fill=(30, 41, 59), outline=(71, 85, 105), width=2)

    boxes: Dict[str, Tuple[int, int, int, int]] = {}

    # 1. Red Close X icon (top-right corner)
    rx0, ry0, rx1, ry1 = 790, 40, 870, 120
    draw.rounded_rectangle([rx0, ry0, rx1, ry1], radius=12, fill=(220, 38, 38))
    draw.line([rx0 + 22, ry0 + 22, rx1 - 22, ry1 - 22], fill=(255, 255, 255), width=8)
    draw.line([rx1 - 22, ry0 + 22, rx0 + 22, ry1 - 22], fill=(255, 255, 255), width=8)
    boxes["red_close_x"] = (rx0, ry0, rx1, ry1)

    # 2. Blue Play triangle icon (left)
    bx0, by0, bx1, by1 = 140, 270, 260, 390
    draw.rounded_rectangle([bx0, by0, bx1, by1], radius=18, fill=(37, 99, 235))
    draw.polygon([(bx0 + 40, by0 + 28), (bx0 + 40, by1 - 28), (bx1 - 30, (by0 + by1) // 2)], fill=(255, 255, 255))
    boxes["blue_play"] = (bx0, by0, bx1, by1)

    # 3. Green Checkmark icon (center)
    gx0, gy0, gx1, gy1 = 400, 270, 520, 390
    draw.rounded_rectangle([gx0, gy0, gx1, gy1], radius=18, fill=(16, 185, 129))
    draw.line([(gx0 + 28, gy0 + 64), (gx0 + 52, gy1 - 30), (gx1 - 26, gy0 + 34)], fill=(255, 255, 255), width=10)
    boxes["green_check"] = (gx0, gy0, gx1, gy1)

    # 4. Yellow Star icon (right)
    yx0, yy0, yx1, yy1 = 660, 270, 780, 390
    draw.rounded_rectangle([yx0, yy0, yx1, yy1], radius=18, fill=(234, 179, 8))
    cx, cy = (yx0 + yx1) / 2.0, (yy0 + yy1) / 2.0
    pts = []
    for i in range(10):
        ang = math.radians(-90 + i * 36)
        rad = 40.0 if i % 2 == 0 else 18.0
        pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    draw.polygon(pts, fill=(255, 255, 255))
    boxes["yellow_star"] = (yx0, yy0, yx1, yy1)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    raw = buf.getvalue()
    ICON_IMG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with ICON_IMG_PATH.open("xb") as image_file:
        image_file.write(raw)
    return raw, w, h, boxes


def call_grounder(base_url: str, query: str, image_bytes: bytes, w: int, h: int, timeout: float = 20.0) -> Dict[str, Any]:
    prompt = (
        f'Locate the UI target from this voice instruction: {json.dumps(query, ensure_ascii=False)}.\n'
        f'The screenshot shows the full active window and is {w}x{h} pixels.\n'
        'Use normalized coordinates on a 0..1000 grid relative to the screenshot: 0 is the left/top edge and 1000 is the right/bottom edge. '
        'Return strict JSON only: {"found":true,"point":{"x":500,"y":500},"bounds":{"x":450,"y":450,"width":100,"height":100},"confidence":0.9,"label":"short label"}'
    )
    body = {
        "model": "local-fast-grounder",
        "temperature": 0,
        "max_tokens": 160,
        "messages": [
            {"role": "system", "content": "You are a precise GUI grounding model. Return strict JSON only."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")}},
                ],
            },
        ],
    }
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        wire = json.loads(resp.read().decode("utf-8"))
    return json.loads(wire["choices"][0]["message"]["content"])


def check_hit(res: Dict[str, Any], box_px: Tuple[int, int, int, int], w: int, h: int, margin_px: int = 12) -> Tuple[bool, Optional[Tuple[int, int]]]:
    if not res.get("found") or not isinstance(res.get("point"), dict):
        return False, None
    pt = res["point"]
    px = int(round(float(pt["x"]) / 1000.0 * w))
    py = int(round(float(pt["y"]) / 1000.0 * h))
    x0, y0, x1, y1 = box_px
    hit = (x0 - margin_px <= px <= x1 + margin_px) and (y0 - margin_px <= py <= y1 + margin_px)
    return hit, (px, py)


def main(ollama_port: int = 11434) -> None:
    endpoint = f"http://127.0.0.1:{ollama_port}"
    vlm_model = sys.argv[1] if len(sys.argv) > 1 else "qwen3-vl:4b"
    vlm_up = False
    try:
        with urllib.request.urlopen(endpoint + "/api/tags", timeout=2.0) as response:
            vlm_up = any(m.get("name") == vlm_model for m in json.load(response)["models"])
    except Exception:
        vlm_up = False

    grounder = LocalFastGrounder(
        vlm_fallback_url=endpoint + "/api/chat" if vlm_up else "",
        vlm_fallback_model=vlm_model if vlm_up else "",
        vlm_timeout_sec=25.0,
    )
    srv = LocalGroundingServer(grounder=grounder)
    base_url = srv.start(warmup=True)

    results: Dict[str, Any] = {"vlm_enabled": vlm_up, "vlm_model": vlm_model if vlm_up else None, "cases": []}
    try:
        # 1. Text UI (draft_list real frame)
        draft_bytes = DRAFT_FRAME.read_bytes()
        draft_cases = [
            ("text_draft", "刷新列表", (67, 150, 171, 176)),
            ("text_draft", "草稿 B", (59, 550, 182, 578)),
            ("text_draft", "打开预览", (251, 150, 355, 176)),
        ]
        for cat, q, box in draft_cases:
            res = call_grounder(base_url, q, draft_bytes, 924, 707)
            hit, px = check_hit(res, box, 924, 707, margin_px=25)
            last = srv.recent_calls[-1]
            results["cases"].append({"category": cat, "query": q, "tier": last["tier"], "hit": hit, "px": px, "box": box, "elapsed_ms": last["elapsed_ms"], "conf": res.get("confidence")})

        # 2. Pure Canvas (real frame, no Win32 controls)
        canvas_bytes = CANVAS_FRAME.read_bytes()
        canvas_cases = [
            ("pure_canvas", "保存副本", (235, 459, 355, 488)),
            ("pure_canvas", "导出草稿", (565, 458, 684, 487)),
            ("pure_canvas", "确认提交", (219, 295, 338, 324)),
        ]
        for cat, q, box in canvas_cases:
            res = call_grounder(base_url, q, canvas_bytes, 924, 707)
            hit, px = check_hit(res, box, 924, 707, margin_px=25)
            last = srv.recent_calls[-1]
            results["cases"].append({"category": cat, "query": q, "tier": last["tier"], "hit": hit, "px": px, "box": box, "elapsed_ms": last["elapsed_ms"], "conf": res.get("confidence")})

        # 3. Zero-text icon-only toolbar -> triggers Tier 2 local RTX 4060 VLM!
        icon_bytes, iw, ih, icon_boxes = build_zero_text_icon_image()
        icon_cases = [
            ("icon_only", "右上角红色关闭叉号按钮", icon_boxes["red_close_x"]),
            ("icon_only", "蓝色播放三角形按钮", icon_boxes["blue_play"]),
            ("icon_only", "中间绿色对号确认按钮", icon_boxes["green_check"]),
            ("icon_only", "黄色五角星收藏图标", icon_boxes["yellow_star"]),
        ]
        for cat, q, box in icon_cases:
            res = call_grounder(base_url, q, icon_bytes, iw, ih)
            hit, px = check_hit(res, box, iw, ih, margin_px=20)
            last = srv.recent_calls[-1]
            results["cases"].append({"category": cat, "query": q, "tier": last["tier"], "hit": hit, "px": px, "box": box, "elapsed_ms": last["elapsed_ms"], "conf": res.get("confidence")})

        # Summarize per category
        summary: Dict[str, Any] = {}
        for cat in ("text_draft", "pure_canvas", "icon_only"):
            sub = [c for c in results["cases"] if c["category"] == cat]
            lats = [c["elapsed_ms"] for c in sub]
            hits = sum(1 for c in sub if c["hit"])
            summary[cat] = {
                "hit": f"{hits}/{len(sub)}",
                "p50_ms": round(statistics.median(lats), 1) if lats else None,
                "min_ms": round(min(lats), 1) if lats else None,
                "max_ms": round(max(lats), 1) if lats else None,
                "tiers": sorted({c["tier"] for c in sub}),
            }
        results["summary"] = summary
        results["server_stats"] = srv.grounder.stats()
        with OUT_PATH.open("x", encoding="utf-8") as output:
            json.dump(results, output, ensure_ascii=False, indent=2)
        print(f"Saved to {OUT_PATH}")
        print(json.dumps(results["summary"], ensure_ascii=False, indent=2))
        for c in results["cases"]:
            print(f"[{c['category']:11s}] {c['tier']:16s} hit={str(c['hit']):5s} ms={c['elapsed_ms']:7.1f} px={c['px']} box={c['box']} q={c['query']}")
    finally:
        srv.stop()


if __name__ == "__main__":
    main()
