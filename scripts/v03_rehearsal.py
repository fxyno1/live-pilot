"""
Isolated automated rehearsal & evidence generator for Live Pilot v0.3.

STRICTLY adheres to Section 6 authorization boundary:
- ZERO real desktop SendInput sent to user's desktop.
- ZERO hijacking/closing of user windows.
- ZERO auto-approving real desktop authorization dialogs.
- Uses ONLY newly created temporary test files, isolated non-activating test windows,
  headless Chromium/Edge local HTML rendering, local WinRT OCR, local Qwen3-VL 4B,
  local SenseVoice ASR + Silero VAD WAV replay, and deterministic fault/takeover injection.
- Truthfully records which live-desktop / human-parallel checks remain PENDING user authorization.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import http.server
import io
import json
import os
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import wave
import zipfile
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw

from live_pilot.paths import WORK_DIR, installed_exe
from live_pilot.app_handoff import check_file_association
from live_pilot.assistant_local import Action, Cancelled, Gate, LocalModel, Speech, instruction
from live_pilot.assistant_windows import Target, read_label
from live_pilot.doc_actions import ExplorerItem, read_document_safe, resolve_explorer_target, validate_safe_path
from live_pilot.explorer_uia import ExplorerUiaWorker
from live_pilot.grounding import LocalFastGrounder
from live_pilot.input_monitor import (
    PILOT_INPUT_EXTRA_INFO,
    PhysicalInputMonitor,
    PointerStateTracker,
    SystemCursorVisibilityGuard,
    physical_to_virtual_abs,
    VirtualScreenMetrics,
)
from live_pilot.pilot_pointer import PilotOverlay
from live_pilot.task_controller import UnifiedInputSubmitter, UnifiedTaskController


def _make_minimal_docx(path: Path, paragraphs: List[str], table_rows: List[List[str]]) -> None:
    def _esc(s: str) -> str:
        return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    parts = [f"<w:p><w:r><w:t>{_esc(p)}</w:t></w:r></w:p>" for p in paragraphs]
    rows_xml = "".join(
        "<w:tr>" + "".join(f"<w:tc><w:p><w:r><w:t>{_esc(c)}</w:t></w:r></w:p></w:tc>" for c in row) + "</w:tr>"
        for row in table_rows
    )
    parts.append(f"<w:tbl>{rows_xml}</w:tbl>")
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{"".join(parts)}<w:sectPr/></w:body></w:document>'
    )
    ctypes_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/></Relationships>'
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ctypes_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", rels.encode("utf-8"))
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))


def _synthesize_zh_wav(text: str, out_wav: Path) -> bool:
    ps = (
        "Add-Type -AssemblyName System.Speech;"
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
        "$s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::NotSet,[System.Speech.Synthesis.VoiceAge]::NotSet,0,[System.Globalization.CultureInfo]::GetCultureInfo('zh-CN'));"
        "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000,[System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,[System.Speech.AudioFormat.AudioChannel]::Mono);"
        f"$s.SetOutputToWaveFile('{str(out_wav)}',$fmt);"
        f"$s.Speak('{text}');"
        "$s.Dispose();"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True, text=True, timeout=20,
    )
    return proc.returncode == 0 and out_wav.is_file() and out_wav.stat().st_size > 1000


def _write_test_html_page(page_path: Path, state_marker: str) -> Dict[str, Any]:
    """Local browser page with normal button, owner-drawn canvas star icon (NO UIA), scroll list, reflow button."""
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>LivePilot v0.3 浏览器验收页</title>
<style>
  body {{ margin:0; padding:24px; font-family:"Microsoft YaHei UI",sans-serif; background:#f8fafc; color:#0f172a; }}
  .bar {{ display:flex; align-items:center; gap:20px; margin-bottom:20px; }}
  button {{ font-size:18px; padding:12px 24px; border-radius:8px; border:0; background:#0f766e; color:#fff; }}
  #canvasWrap {{ display:inline-block; background:#fff; border:2px solid #cbd5e1; border-radius:10px; padding:6px; }}
  #list {{ height:260px; overflow:auto; background:#fff; border:1px solid #cbd5e1; border-radius:8px; padding:12px; }}
  .row {{ padding:12px; margin:8px 0; background:#e2e8f0; border-radius:6px; font-size:18px; }}
  .moved {{ margin-top:64px; background:#fef08a; }}
</style>
</head>
<body>
  <div class="bar">
    <button id="submitBtn">提交</button>
    <button id="reflowBtn">重排列表</button>
    <div id="canvasWrap" title="">
      <canvas id="starCanvas" width="96" height="96"></canvas>
    </div>
    <span id="status">状态：待点击-{state_marker}</span>
  </div>
  <div id="list">
    <div class="row">第一行：项目背景说明</div>
    <div class="row">第二行：阶段里程碑</div>
    <div class="row">第三行：风险控制预案</div>
    <div class="row">第四行：预算明细 128000 元</div>
    <div class="row">第五行：验收标准说明</div>
  </div>
<script>
  const c = document.getElementById('starCanvas');
  const ctx = c.getContext('2d');
  ctx.fillStyle = '#0ea5e9';
  ctx.beginPath();
  for (let i = 0; i < 5; i++) {{
    const a1 = -Math.PI/2 + i * 2 * Math.PI / 5;
    const a2 = a1 + Math.PI / 5;
    ctx.lineTo(48 + Math.cos(a1)*38, 48 + Math.sin(a1)*38);
    ctx.lineTo(48 + Math.cos(a2)*16, 48 + Math.sin(a2)*16);
  }}
  ctx.closePath();
  ctx.fill();
  document.getElementById('starCanvas').addEventListener('click', () => {{
    document.getElementById('status').textContent = '状态：星标已点击';
  }});
  document.getElementById('submitBtn').addEventListener('click', () => {{
    document.getElementById('status').textContent = '状态：已提交';
  }});
  document.getElementById('reflowBtn').addEventListener('click', () => {{
    document.getElementById('list').classList.toggle('moved');
  }});
</script>
</body>
</html>
"""
    page_path.write_text(html, encoding="utf-8")
    # Independent ground-truth boxes NOT passed to model/executor
    return {"page_path": str(page_path)}


def _test_editor_window_ocr_and_overlay(grounder: LocalFastGrounder, out_dir: Path) -> Dict[str, Any]:
    """Isolated non-activating Tk test window + overlay WDA_EXCLUDEFROMCAPTURE OCR check."""
    import tkinter as tk
    from live_pilot.observers.pure_visual_pilot import PureVisualPilotObserver

    budget_tok = secrets.token_hex(4).upper()
    root = tk.Tk()
    root.title(f"项目说明.txt - 隔离测试编辑器")
    root.geometry("680x420+80+80")
    root.configure(bg="white")
    txt = tk.Text(root, font=("Microsoft YaHei UI", 14), bg="white", fg="#111827", padx=16, pady=12)
    txt.pack(fill="both", expand=True)
    content = (
        "项目概述：本季度桌面协作验证。\n\n"
        "进度安排：第一阶段完成统一调度。\n\n"
        f"预算明细：总预算 128000 元，编号 {budget_tok}。\n\n"
        "风险说明：默认关闭真实鼠标输入，用户优先让路。\n"
    )
    txt.insert("1.0", content)
    root.update_idletasks()
    # Keep non-activating overlay test in same screen region
    hwnd = int(ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id())
    pid = os.getpid()

    # Do NOT steal focus from user's active window!
    SW_SHOWNOACTIVATE = 4
    ctypes.windll.user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    root.update()
    time.sleep(0.2)

    fg_before = int(ctypes.windll.user32.GetForegroundWindow())
    ov = PilotOverlay(root)
    ov.show_at(240, 220, state="pointing", label="预算", target_hwnd=hwnd, target_bbox_screen=(120, 180, 560, 240), smooth=False)
    root.update()
    time.sleep(0.15)
    fg_after = int(ctypes.windll.user32.GetForegroundWindow())

    ex_style = int(ctypes.windll.user32.GetWindowLongW(ov._hwnd, -20))
    aff = ctypes.c_uint(0)
    ctypes.windll.user32.GetWindowDisplayAffinity(ctypes.c_void_p(ov._hwnd), ctypes.byref(aff))

    obs = PureVisualPilotObserver(pid, hwnd, grounder)
    cap = obs.capture_frame()
    ocr_res = grounder.ocr.recognize(cap.jpeg_bytes) if cap.jpeg_bytes else {"ok": False, "lines": []}
    lines = ocr_res.get("lines") or []
    all_ocr = " ".join(str(l.get("text", "")) for l in lines)
    all_ocr_compact = all_ocr.replace(" ", "")
    budget_pt = None
    try:
        budget_pt = read_label(grounder.ocr, cap.jpeg_bytes, "预算明细") if cap.jpeg_bytes else None
    except Exception:
        budget_pt = None

    # Save screenshot for evidence
    if cap.jpeg_bytes:
        (out_dir / "shot_isolated_editor_printwindow.jpg").write_bytes(cap.jpeg_bytes)

    # Check non-overwrite draft protection
    from live_pilot.assistant_app import Draft
    user_box = tk.Text(root)
    user_box.insert("1.0", "用户原有正文")
    dr = Draft(user_box)
    dr.begin(False)
    dr.append("Pilot追加")
    user_box.insert("end", "用户继续输入")
    overwrite_blocked = False
    try:
        dr.begin(True)
    except ValueError:
        overwrite_blocked = True

    ov.destroy()
    root.destroy()

    return {
        "ok": bool(cap.jpeg_bytes and ("预算" in all_ocr_compact) and ("Pilot" not in all_ocr) and overwrite_blocked),
        "fg_before": fg_before,
        "fg_after": fg_after,
        "focus_stolen": fg_after != fg_before,
        "overlay_exstyle_hex": hex(ex_style),
        "overlay_wda_affinity": int(aff.value),
        "ocr_polluted_by_pilot": ("Pilot" in all_ocr),
        "budget_token_in_ocr": (budget_tok in all_ocr.replace(" ", "")),
        "budget_label_point_px": list(budget_pt) if budget_pt else None,
        "ocr_elapsed_ms": ocr_res.get("elapsed_ms"),
        "user_content_overwrite_blocked": overwrite_blocked,
    }


def _test_browser_headless_visual_and_vlm(
    grounder: LocalFastGrounder,
    model: LocalModel,
    out_dir: Path,
    *,
    use_vlm: bool = True,
) -> Dict[str, Any]:
    """Render real HTML in headless Microsoft Edge and test WinRT OCR + Local Qwen3-VL 4B visual grounding."""
    edge_exe = str(installed_exe("Microsoft/Edge/Application/msedge.exe"))
    if not Path(edge_exe).is_file():
        return {"ok": False, "skipped": True, "reason": "msedge_not_found"}

    tmp_web = Path(tempfile.mkdtemp(prefix="lp_v03_web_"))
    try:
        state_tok = secrets.token_hex(3).upper()
        page = tmp_web / "index.html"
        _write_test_html_page(page, state_tok)

        class _QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=str(tmp_web), **kw)
            def log_message(self, *a):
                pass

        with socketserver.TCPServer(("127.0.0.1", 0), _QuietHandler) as httpd:
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            shot_png = out_dir / "shot_browser_headless_edge.png"
            t0 = time.perf_counter()
            proc = subprocess.run(
                [
                    edge_exe,
                    "--headless=new",
                    "--disable-gpu",
                    "--window-size=900,560",
                    f"--screenshot={shot_png}",
                    f"http://127.0.0.1:{port}/index.html",
                ],
                capture_output=True, text=True, timeout=25,
            )
            render_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            httpd.shutdown()

        if proc.returncode != 0 or not shot_png.is_file():
            return {"ok": False, "error": f"edge_headless_failed:{proc.returncode}", "stderr": proc.stderr[:240]}

        png_bytes = shot_png.read_bytes()
        ocr_t0 = time.perf_counter()
        ocr_res = grounder.ocr.recognize(png_bytes)
        ocr_ms = round((time.perf_counter() - ocr_t0) * 1000.0, 1)
        submit_pt = read_label(grounder.ocr, png_bytes, "提交")
        reflow_pt = read_label(grounder.ocr, png_bytes, "重排列表")

        # Compute independent ground-truth pixel center for #submitBtn (teal #0f766e)
        im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        w, h = im.size
        px = im.load()
        b1x, b1y = [], []
        for y in range(0, 160):
            for x in range(0, 120):
                r, g, b = px[x, y]
                if abs(r - 15) < 15 and abs(g - 118) < 15 and abs(b - 110) < 15:
                    b1x.append(x)
                    b1y.append(y)
        gt_submit = ((min(b1x) + max(b1x)) // 2, (min(b1y) + max(b1y)) // 2) if b1x else None
        submit_err_px = (
            round(((submit_pt[0] - gt_submit[0]) ** 2 + (submit_pt[1] - gt_submit[1]) ** 2) ** 0.5, 1)
            if (submit_pt and gt_submit)
            else None
        )

        # Verify OCR alone does NOT find the owner-drawn canvas star icon!
        star_ocr_pt = None
        try:
            star_ocr_pt = read_label(grounder.ocr, png_bytes, "星星")
        except Exception:
            star_ocr_pt = None

        # Compute actual blue-star centroid INDEPENDENTLY for grading (never given to model!)
        xs, ys = [], []
        for y in range(0, h // 2, 2):
            for x in range(0, w, 2):
                r, g, b = px[x, y]
                if b > 200 and g > 130 and r < 80:
                    xs.append(x)
                    ys.append(y)
        gt_star = (round(sum(xs) / len(xs)), round(sum(ys) / len(ys))) if xs else None

        # Reflow check: render post-click reflowed HTML state and verify OCR tracks moved "预算" row
        reflow_info: Dict[str, Any] = {"tested": False}
        budget_before_pt = read_label(grounder.ocr, png_bytes, "预算")
        moved_page = tmp_web / "index_moved.html"
        moved_page.write_text(
            page.read_text(encoding="utf-8").replace('id="list">', 'id="list" class="moved">'),
            encoding="utf-8",
        )
        with socketserver.TCPServer(("127.0.0.1", 0), _QuietHandler) as httpd2:
            port2 = httpd2.server_address[1]
            t2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
            t2.start()
            shot_moved = out_dir / "shot_browser_reflowed.png"
            proc2 = subprocess.run(
                [
                    edge_exe, "--headless=new", "--disable-gpu", "--window-size=900,560",
                    f"--screenshot={shot_moved}", f"http://127.0.0.1:{port2}/index_moved.html",
                ],
                capture_output=True, text=True, timeout=25,
            )
            httpd2.shutdown()
        if proc2.returncode == 0 and shot_moved.is_file():
            budget_after_pt = read_label(grounder.ocr, shot_moved.read_bytes(), "预算")
            dy = (budget_after_pt[1] - budget_before_pt[1]) if (budget_before_pt and budget_after_pt) else None
            reflow_info = {
                "tested": True,
                "budget_before_px": list(budget_before_pt) if budget_before_pt else None,
                "budget_after_px": list(budget_after_pt) if budget_after_pt else None,
                "dy_px": dy,
                "tracked_shift": (dy is not None and dy >= 35),
            }

        vlm_info: Dict[str, Any] = {"tested": False}
        if use_vlm and gt_star is not None:
            try:
                bio = io.BytesIO()
                im.save(bio, format="JPEG", quality=85)
                jpeg = bio.getvalue()
                tok = threading.Event()
                vt0 = time.perf_counter()
                nx, ny = model.icon("蓝色五角星图标", jpeg, tok)
                vlm_ms = round((time.perf_counter() - vt0) * 1000.0, 1)
                # Also measure warm VLM latency (model already loaded in VRAM)
                vt1 = time.perf_counter()
                nx_w, ny_w = model.icon("蓝色五角星图标", jpeg, tok)
                vlm_warm_ms = round((time.perf_counter() - vt1) * 1000.0, 1)
                pred_x = round(nx * (w - 1) / 1000.0)
                pred_y = round(ny * (h - 1) / 1000.0)
                dist_px = round(((pred_x - gt_star[0]) ** 2 + (pred_y - gt_star[1]) ** 2) ** 0.5, 1)
                vlm_info = {
                    "tested": True,
                    "norm_xy": [nx, ny],
                    "pred_px": [pred_x, pred_y],
                    "gt_star_centroid_px": list(gt_star),
                    "error_px": dist_px,
                    "hit_within_60px": dist_px <= 60.0,
                    "cold_elapsed_ms": vlm_ms,
                    "warm_elapsed_ms": vlm_warm_ms,
                    "warm_norm_xy": [nx_w, ny_w],
                }
                # Annotate copy showing OCR + VLM point-only highlight using Chinese font
                from PIL import ImageFont
                ann = im.copy()
                d = ImageDraw.Draw(ann)
                try:
                    font = ImageFont.truetype(os.path.join(os.environ["WINDIR"], "Fonts", "msyh.ttc"), 14)
                except Exception:
                    font = ImageFont.load_default()
                if submit_pt:
                    d.rectangle((submit_pt[0] - 42, submit_pt[1] - 20, submit_pt[0] + 42, submit_pt[1] + 20), outline="#0ea5e9", width=3)
                    d.text((max(8, submit_pt[0] - 32), max(8, submit_pt[1] - 40)), "OCR: 提交", fill="#0284c7", font=font)
                d.ellipse((pred_x - 24, pred_y - 24, pred_x + 24, pred_y + 24), outline="#16a34a", width=3)
                d.text((max(8, pred_x - 42), max(8, pred_y + 28)), "Pilot · 星标", fill="#16a34a", font=font)
                ann.save(out_dir / "shot_browser_grounded_annotated.png")
            except Exception as exc:
                vlm_info = {"tested": True, "error": str(exc)}

        return {
            "ok": bool(
                submit_pt
                and (submit_err_px is not None and submit_err_px <= 10.0)
                and reflow_pt
                and reflow_info.get("tracked_shift")
                and (star_ocr_pt is None)
                and (not use_vlm or vlm_info.get("hit_within_60px"))
            ),
            "render_ms": render_ms,
            "img_size": [w, h],
            "ocr_ms": ocr_ms,
            "ocr_text_angle": ocr_res.get("text_angle"),
            "submit_ocr_px": list(submit_pt) if submit_pt else None,
            "submit_gt_center_px": list(gt_submit) if gt_submit else None,
            "submit_error_px": submit_err_px,
            "reflow_ocr_px": list(reflow_pt) if reflow_pt else None,
            "reflow_tracking": reflow_info,
            "star_ocr_missed_as_expected": (star_ocr_pt is None),
            "vlm_visual_grounding": vlm_info,
        }
    finally:
        shutil.rmtree(tmp_web, ignore_errors=True)


def _test_voice_replay_latencies(out_dir: Path) -> Dict[str, Any]:
    """Local SenseVoice ASR + Silero VAD replay (NO live mic opened!) with timing breakdown."""
    tmp_wav_dir = Path(tempfile.mkdtemp(prefix="lp_v03_wav_"))
    try:
        t_load0 = time.perf_counter()
        sp = Speech()
        load_ms = round((time.perf_counter() - t_load0) * 1000.0, 1)

        samples = []
        # Test newly synthesized Skydive Chinese voice commands
        for idx, phrase in enumerate(["打开项目说明，找到预算那一段，帮我指一下", "等一下，换成周报", "停一下"], start=1):
            wav_p = tmp_wav_dir / f"cmd_{idx}.wav"
            if not _synthesize_zh_wav(phrase, wav_p):
                continue
            sp.vad.reset()
            with wave.open(str(wav_p)) as wf:
                pcm = wf.readframes(wf.getnframes()) + bytes(32000)
            t0 = time.perf_counter()
            voice_start_ms = None
            speech_end_ms = None
            found_pcm = None
            for off in range(0, len(pcm), 1024):
                for ev in sp.vad.feed(pcm[off : off + 1024]):
                    now_ms = (time.perf_counter() - t0) * 1000.0
                    if ev.kind == "speech_start" and voice_start_ms is None:
                        voice_start_ms = round(now_ms, 2)
                    if ev.kind == "speech_end" and speech_end_ms is None:
                        speech_end_ms = round(now_ms, 2)
                        found_pcm = ev.pcm
            asr_text = ""
            asr_ms = None
            if found_pcm:
                at0 = time.perf_counter()
                asr_text = sp.decode(found_pcm)
                asr_ms = round((time.perf_counter() - at0) * 1000.0, 1)
            samples.append({
                "prompt": phrase,
                "asr_text": asr_text,
                "voice_start_detect_ms": voice_start_ms,
                "speech_end_detect_ms": speech_end_ms,
                "asr_ms": asr_ms,
            })

        return {
            "ok": len(samples) >= 2 and all(s["asr_text"] for s in samples),
            "model_load_ms": load_ms,
            "samples": samples,
        }
    finally:
        shutil.rmtree(tmp_wav_dir, ignore_errors=True)


def _test_physical_hook_lifecycle_and_takeover_sim() -> Dict[str, Any]:
    """Verify real Win32 WH_MOUSE_LL / WH_KEYBOARD_LL hook install+unhook cleanly, plus synthetic takeover timing."""
    tracker = PointerStateTracker()
    mon_real = PhysicalInputMonitor(pointer_tracker=tracker, install_hooks=True)
    hook_started = mon_real.start()
    hook_healthy = mon_real.is_healthy
    hook_err = mon_real.snapshot().error
    mon_real.stop()
    hook_stopped_clean = not mon_real.is_healthy

    # Synthetic takeover latency benchmark (no real OS input sent!)
    gate = Gate()
    mon_sim = PhysicalInputMonitor(pointer_tracker=tracker, idle_threshold_ms=600.0, install_hooks=False)
    mon_sim.start()

    class _MockDrv:
        def __init__(self):
            self.calls = 0
        def send_inputs(self, inputs):
            self.calls += 1
            return len(inputs), len(inputs)
        def get_foreground_hwnd(self): return 100
        def is_window(self, h): return True
        def is_window_visible(self, h): return True
        def is_iconic(self, h): return False
        def get_window_pid(self, h): return 42
        def get_client_rect_screen(self, h): return (0, 0, 800, 600)
        def get_window_dpi(self, h): return 144
        def check_occlusion(self, *a): return False, ""

    drv = _MockDrv()
    sub = UnifiedInputSubmitter(gate=gate, input_monitor=mon_sim, pointer_tracker=tracker, driver=drv)
    sub.grant_authorization(1, 100, "sim")
    tok = gate.change()
    t_takeover = time.perf_counter() * 1000.0
    mon_sim.inject_test_event(kind="mouse", category="move", pt_xy=(400, 300), ts_ms=t_takeover)
    ok, reason = sub.submit_click(token=tok, target_hwnd=100, target_pid=42, screen_xy=(100, 100), auth_rect=(0, 0, 800, 600), auth_dpi=144, point_px=(100, 100))
    stop_ms = round(time.perf_counter() * 1000.0 - t_takeover, 3)
    mon_sim.stop()

    guard = SystemCursorVisibilityGuard(allow_hide=False)
    return {
        "ok": hook_started and hook_healthy and hook_stopped_clean and (not ok) and drv.calls == 0,
        "real_hook_installed": hook_started,
        "real_hook_healthy": hook_healthy,
        "real_hook_error": hook_err,
        "real_hook_unhooked_cleanly": hook_stopped_clean,
        "takeover_blocked_send": (not ok),
        "takeover_block_reason": reason,
        "post_takeover_sends": drv.calls,
        "takeover_to_block_ms": stop_ms,
        "cursor_visible_default": (not guard.is_hidden),
    }


def _test_docs_and_security() -> Dict[str, Any]:
    tmp = Path(tempfile.mkdtemp(prefix="lp_v03_docs_"))
    try:
        root = tmp / "auth"
        outside = tmp / "outside"
        root.mkdir()
        outside.mkdir()
        t_txt = secrets.token_hex(6)
        t_docx = secrets.token_hex(6)
        p_txt = root / "项目说明.txt"
        p_docx = root / "项目说明.docx"
        p_bat = root / "bad.bat"
        p_lnk = root / "escape.lnk"
        p_out = outside / "secret.txt"
        p_txt.write_text(f"正文\n预算：{t_txt}\n", encoding="utf-8")
        _make_minimal_docx(p_docx, [f"说明-{t_docx}"], [["项", "预算"], ["开发", "12万"]])
        p_bat.write_text("@echo off\r\n", encoding="utf-8")
        p_lnk.write_bytes(b"lnk")
        p_out.write_text("SECRET", encoding="utf-8")

        items = (
            ExplorerItem("项目说明.txt", str(p_txt), False, ext=".txt"),
            ExplorerItem("项目说明.docx", str(p_docx), False, ext=".docx"),
            ExplorerItem("bad.bat", str(p_bat), False, ext=".bat"),
            ExplorerItem("escape.lnk", str(p_lnk), False, is_link=True, ext=".lnk"),
        )
        r_amb = resolve_explorer_target("项目说明", items, (), str(root), mode="open_document")
        r_txt = resolve_explorer_target("项目说明点提艾克斯提", items, (), str(root), mode="open_document")
        r_bat = resolve_explorer_target("bad.bat", items, (), str(root), mode="open_document")
        r_lnk = resolve_explorer_target("escape.lnk", items, (), str(root), mode="open_document")
        r_trav = resolve_explorer_target("..\\outside\\secret.txt", items, (), str(root), mode="open_document")
        d_txt = read_document_safe(str(p_txt), str(root))
        d_docx = read_document_safe(str(p_docx), str(root))

        assocs = {ext: check_file_association(ext) for ext in (".txt", ".docx", ".md", ".html")}
        ok = (
            r_amb.status == "ambiguous"
            and r_txt.status == "matched"
            and r_bat.status == "blocked"
            and r_lnk.status == "blocked"
            and r_trav.status == "blocked"
            and t_txt in d_txt.text
            and t_docx in d_docx.text
        )
        return {
            "ok": ok,
            "ambiguity_choices": [c.name for c in r_amb.choices],
            "blocked_statuses": {"bat": r_bat.status, "lnk": r_lnk.status, "traversal": r_trav.status},
            "associations": {k: {"has": v[0], "app": v[2], "exe": v[1]} for k, v in assocs.items()},
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _test_uia_worker_startup() -> Dict[str, Any]:
    w = ExplorerUiaWorker()
    t0 = time.perf_counter()
    try:
        res = w.inspect_window(0, 0)
        elapsed = round((time.perf_counter() - t0) * 1000.0, 1)
        # Expect graceful window_binding_invalid error for hwnd=0 without crashing
        return {"ok": (res.get("error") == "window_binding_invalid"), "startup_and_call_ms": elapsed, "response": res}
    finally:
        w.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Pilot v0.3 isolated automated rehearsal")
    parser.add_argument("--quick", action="store_true", help="Skip heavy local VLM warm load")
    args = parser.parse_args()

    ts = time.strftime("%Y%m%d_%H%M%S")
    out_dir = (WORK_DIR / "results") / f"v03_rehearsal_{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)

    grounder = LocalFastGrounder()
    model = LocalModel()
    report: Dict[str, Any] = {
        "version": "v0.3",
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "output_dir": str(out_dir),
        "real_desktop_sendinput_sent": 0,
        "cases": {},
        "pending_user_desktop_authorization": [
            "真实资源管理器 -> 记事本/Word 跨窗口打开并前台跟进（避免未获授权弹窗或抢焦点）",
            "真实前景编辑器 SendInput 分段输入与中途打断（需用户授权本次桌面输入）",
            "真实有头浏览器点击重排列表并实测真实 SendInput 视觉路径",
            "真人同时手动移动鼠标、拖动、打字与开口打断并行体验测试",
            "物理多显示器负原点与 100%/150% 混合 DPI 实机跨屏拖动验证（本机仅数学与 API 模拟）",
            "Microsoft Word 打开 .docx 的授权/弹窗与 UIA 正文定位实测",
        ],
    }

    try:
        report["cases"]["docs_ambiguity_security_assoc"] = _test_docs_and_security()
        report["cases"]["uia_worker_startup"] = _test_uia_worker_startup()
        report["cases"]["physical_hook_and_takeover_sim"] = _test_physical_hook_lifecycle_and_takeover_sim()
        report["cases"]["isolated_editor_ocr_overlay"] = _test_editor_window_ocr_and_overlay(grounder, out_dir)
        report["cases"]["browser_headless_ocr_and_vlm"] = _test_browser_headless_visual_and_vlm(
            grounder, model, out_dir, use_vlm=(not args.quick)
        )
        if not args.quick:
            report["cases"]["voice_sapi_sensevoice_replay"] = _test_voice_replay_latencies(out_dir)
    finally:
        grounder.close()
        model.close()

    all_ok = all(bool(v.get("ok")) for v in report["cases"].values())
    report["all_isolated_ok"] = all_ok
    report["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    (out_dir / "rehearsal_v03_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"OUT_DIR={out_dir}")
    for k, v in report["cases"].items():
        print(f"  [{'PASS' if v.get('ok') else 'FAIL'}] {k}")
    print(f"ALL_ISOLATED_OK={all_ok}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
