"""
Controlled Live-Desktop Acceptance Harness for Live Pilot v0.3.

Strictly uses real Live Pilot v0.3 components (`UnifiedTaskController`,
`UnifiedInputSubmitter`, `PhysicalInputMonitor`, `PointerStateTracker`,
`DoubleEscEmergencyListener`, `ExplorerUiaWorker`, `LocalFastGrounder`,
`LocalModel`, `PilotOverlay`, `launch_associated_app_and_bind`,
`BackgroundWindowActions`).

Safety guarantees:
- NEVER auto-clicks authorization dialogs (`authorize_desktop_input` / `approve`).
- NEVER touches or closes pre-existing user windows (records `before_*` HWNDs/PIDs).
- NEVER accesses private files, clipboard, external websites, microphone, or port 8790.
- Announces upcoming real inputs and waits for user confirmation inside Live Pilot's own dialog.
- Closes ONLY test instances launched by this run with explicit PID/HWND checks.
"""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import http.server
import io
import json
import os
import tempfile
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import tkinter as tk
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFont

from live_pilot.paths import WORK_DIR, installed_exe
from live_pilot.app_handoff import (
    WindowInfo,
    check_file_association,
    enumerate_work_windows,
    launch_associated_app_and_bind,
)
from live_pilot.assistant_local import Action, Cancelled, Gate, LocalModel, check
from live_pilot.assistant_windows import BackgroundWindowActions, Target, read_label
from live_pilot.explorer_uia import ExplorerUiaWorker
from live_pilot.grounding import LocalFastGrounder
from live_pilot.input_monitor import (
    PhysicalInputMonitor,
    PointerStateTracker,
    SystemCursorVisibilityGuard,
    get_physical_cursor_pos,
)
from live_pilot.observers.pure_visual_pilot import PureVisualPilotObserver
from live_pilot.pilot_pointer import PilotOverlay
from live_pilot.safety import DoubleEscEmergencyListener
from live_pilot.task_controller import UnifiedInputSubmitter, UnifiedTaskController

_user32 = ctypes.windll.user32
WM_CLOSE = 0x0010


def _say(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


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


def _save_printwindow(pid: int, hwnd: int, grounder: LocalFastGrounder, out_path: Path) -> Dict[str, Any]:
    obs = PureVisualPilotObserver(pid, hwnd, grounder)
    cap = obs.capture_frame()
    if cap.jpeg_bytes:
        out_path.write_bytes(cap.jpeg_bytes)
    return {
        "saved": bool(cap.jpeg_bytes),
        "path": str(out_path) if cap.jpeg_bytes else "",
        "client_size": list(cap.client_size),
        "client_rect_screen": list(cap.client_rect_screen),
        "dpi": cap.dpi,
        "is_foreground": cap.is_foreground,
        "occluded": cap.occluded,
        "unavailable_reason": cap.unavailable_reason,
    }


def _close_hwnd_safely(hwnd: int, before_hwnds: set[int]) -> bool:
    if not hwnd or hwnd in before_hwnds:
        return False
    if _user32.IsWindow(hwnd):
        _user32.PostMessageW(ctypes.wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
        return True
    return False


def _prepare_fixture(tmp_dir: Path) -> Dict[str, Any]:
    auth_dir = tmp_dir / "auth"
    web_dir = tmp_dir / "web"
    edge_dir = tmp_dir / "edge_profile"
    auth_dir.mkdir(parents=True, exist_ok=True)
    web_dir.mkdir(parents=True, exist_ok=True)
    edge_dir.mkdir(parents=True, exist_ok=True)

    budget_tok = "BUD" + secrets.token_hex(3).upper()
    docx_tok = "DCX" + secrets.token_hex(3).upper()
    weekly_tok = "WKL" + secrets.token_hex(3).upper()
    page_tok = "WEB" + secrets.token_hex(3).upper()

    txt_lines = [
        "Live Pilot v0.3 受控真机验收测试文档（TXT）",
        "一、项目背景：本次仅使用新建临时文件验证打开、跟进与段落定位。",
        "",
        "二、阶段计划：",
    ]
    for i in range(1, 20):
        txt_lines.append(f"  第 {i:02d} 条常规进度记录：保持与当前测试目录隔离，不涉及私人文件。")
    txt_lines.extend([
        "",
        f"三、预算说明：本季度试点总预算 128000 元，核验编号 {budget_tok}。",
        "  明细：本地推理设备复用现有显卡，无新增外部服务支出。",
        "",
        "四、收尾说明：验收结束仅关闭本次创建的测试窗口。",
    ])
    p_txt = auth_dir / "项目说明.txt"
    p_txt.write_text("\r\n".join(txt_lines), encoding="utf-8")

    p_docx = auth_dir / "项目说明.docx"
    _make_minimal_docx(
        p_docx,
        [
            "Live Pilot v0.3 受控真机验收测试文档（DOCX）",
            "第一段：仅用于测试 Microsoft Word 关联打开与文档身份核对。",
            f"预算段落：本季度测试预算 128000 元，核验编号 {docx_tok}。",
        ],
        [["项目", "预算(元)"], ["设备复用", "0"], ["测试预留", "128000"]],
    )

    p_weekly = auth_dir / "周报.txt"
    p_weekly.write_text(
        f"Live Pilot v0.3 周报测试文件\r\n本周状态：受控验收进行中，核验编号 {weekly_tok}。\r\n",
        encoding="utf-8",
    )

    p_blank = auth_dir / "空白草稿.txt"
    p_blank.write_text("", encoding="utf-8")

    # Local browser acceptance page with independent /state & /event grading endpoint (NOT passed to Pilot!)
    html = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>LivePilot-v03-隔离浏览器验收页-{page_tok}</title>
<style>
  body {{ margin:0; padding:24px; font-family:"Microsoft YaHei UI",sans-serif; background:#f8fafc; color:#0f172a; }}
  .bar {{ display:flex; align-items:center; gap:20px; margin-bottom:20px; }}
  button {{ font-size:18px; padding:12px 24px; border-radius:8px; border:0; background:#0f766e; color:#fff; cursor:pointer; }}
  #canvasWrap {{ display:inline-block; background:#fff; border:2px solid #cbd5e1; border-radius:10px; padding:6px; cursor:pointer; }}
  #list {{ height:260px; overflow:auto; background:#fff; border:1px solid #cbd5e1; border-radius:8px; padding:12px; transition:margin-top 0.1s; }}
  .row {{ padding:12px; margin:8px 0; background:#e2e8f0; border-radius:6px; font-size:18px; }}
  .moved {{ margin-top:72px; background:#fef08a; }}
  #status {{ font-size:16px; font-weight:bold; color:#0f172a; }}
</style>
</head>
<body>
  <div class="bar">
    <button id="submitBtn">提交</button>
    <button id="reflowBtn">重排列表</button>
    <div id="canvasWrap" title="">
      <canvas id="starCanvas" width="96" height="96"></canvas>
    </div>
    <span id="status">状态：待操作-{page_tok}</span>
  </div>
  <div id="list">
    <div class="row">第一行：项目背景说明</div>
    <div class="row">第二行：阶段里程碑</div>
    <div class="row">第三行：风险控制预案</div>
    <div class="row" id="budgetRow">第四行：预算明细 128000 元</div>
    <div class="row">第五行：验收标准说明</div>
    <div class="row">第六行：测试滚动行 A</div>
    <div class="row">第七行：测试滚动行 B</div>
  </div>
<script>
  const state = {{
    pageToken: "{page_tok}",
    submitClicks: 0,
    reflowClicks: 0,
    reflowed: false,
    starClicks: 0,
    events: []
  }};
  function report(evName) {{
    const br = document.getElementById('budgetRow').getBoundingClientRect();
    const sr = document.getElementById('starCanvas').getBoundingClientRect();
    const rr = document.getElementById('reflowBtn').getBoundingClientRect();
    state.events.push({{ ev: evName, t: Date.now(), budgetTop: Math.round(br.top) }});
    fetch('/event', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{
        ...state,
        rects: {{
          budgetTop: Math.round(br.top),
          budgetCenter: [Math.round(br.left + br.width/2), Math.round(br.top + br.height/2)],
          starCenter: [Math.round(sr.left + sr.width/2), Math.round(sr.top + sr.height/2)],
          reflowCenter: [Math.round(rr.left + rr.width/2), Math.round(rr.top + rr.height/2)]
        }}
      }})
    }}).catch(() => {{}});
  }}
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
  c.addEventListener('click', () => {{
    state.starClicks += 1;
    document.getElementById('status').textContent = '状态：星标已点击(' + state.starClicks + ')';
    report('star_click');
  }});
  document.getElementById('submitBtn').addEventListener('click', () => {{
    state.submitClicks += 1;
    document.getElementById('status').textContent = '状态：已提交(' + state.submitClicks + ')';
    report('submit_click');
  }});
  document.getElementById('reflowBtn').addEventListener('click', () => {{
    state.reflowClicks += 1;
    state.reflowed = !state.reflowed;
    document.getElementById('list').classList.toggle('moved');
    document.getElementById('status').textContent = '状态：已重排(' + state.reflowClicks + ')';
    setTimeout(() => report('reflow_click'), 120);
  }});
  window.addEventListener('load', () => setTimeout(() => report('loaded'), 150));
</script>
</body>
</html>
"""
    p_html = web_dir / "index.html"
    p_html.write_text(html, encoding="utf-8")

    return {
        "tmp_dir": str(tmp_dir),
        "auth_dir": str(auth_dir),
        "web_dir": str(web_dir),
        "edge_dir": str(edge_dir),
        "txt_path": str(p_txt),
        "docx_path": str(p_docx),
        "weekly_path": str(p_weekly),
        "blank_path": str(p_blank),
        "html_path": str(p_html),
        "budget_tok": budget_tok,
        "docx_tok": docx_tok,
        "weekly_tok": weekly_tok,
        "page_tok": page_tok,
    }


class LocalPageServer:
    def __init__(self, web_dir: str) -> None:
        self.web_dir = web_dir
        self.latest_state: Dict[str, Any] = {}
        self.lock = threading.Lock()
        self.httpd: Optional[socketserver.TCPServer] = None
        self.port: int = 0
        self.thread: Optional[threading.Thread] = None

    def start(self) -> str:
        outer = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *a, **kw):
                super().__init__(*a, directory=outer.web_dir, **kw)

            def log_message(self, *a):
                pass

            def do_POST(self):
                if self.path == "/event":
                    ln = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(ln) if ln > 0 else b"{}"
                    try:
                        data = json.loads(raw.decode("utf-8"))
                        with outer.lock:
                            outer.latest_state = data
                    except Exception:
                        pass
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')
                else:
                    self.send_response(404)
                    self.end_headers()

        self.httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.port}/index.html"

    def snapshot_state(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.latest_state)

    def stop(self) -> None:
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
            self.httpd = None


def _wait_new_window(before_hwnds: set[int], predicate, timeout_s: float = 10.0) -> Optional[WindowInfo]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for w in enumerate_work_windows(include_minimized=False):
            if w.hwnd not in before_hwnds and predicate(w):
                return w
        time.sleep(0.15)
    return None


def _run_tk_auth_dialog(root: tk.Tk, title: str, hwnd: int, scope_desc: str, task_version: int, token: threading.Event, timeout_s: int = 90) -> bool:
    """Real Live Pilot v0.3 desktop authorization dialog — NEVER auto-clicked!"""
    ans = threading.Event()
    allowed: List[bool] = []
    _say(f"【需要本人确认】请在弹出的「Live Pilot · 申请本次桌面操作授权」窗口中决定是否允许：{scope_desc}（最多等待 {timeout_s} 秒，不会自动通过）")

    def _open():
        top = tk.Toplevel(root)
        top.title("Live Pilot v0.3  ·  申请本次桌面操作授权")
        top.configure(bg="#eff3f5", padx=18, pady=14)
        top.attributes("-topmost", True)
        top.geometry("+80+80")
        tk.Label(top, text="需要向本次临时测试窗口发送系统鼠标/键盘输入", font=("Microsoft YaHei UI", 10, "bold"), bg="#eff3f5", fg="#142e35").pack(anchor="w")
        tk.Label(
            top,
            text=f"目标窗口：{title[:64]} (HWND {hwnd})\n本次范围：{scope_desc}\n任务版本：v{task_version}\n停止方式：随时动鼠标/打字自动让路，或连按两次 Esc 立即急停。",
            bg="#eff3f5", fg="#334155", font=("Microsoft YaHei UI", 9), justify="left", wraplength=540,
        ).pack(pady=10, anchor="w")
        btn_row = tk.Frame(top, bg="#eff3f5")
        btn_row.pack(fill="x", pady=(6, 0))

        def _decide(ok: bool):
            if ans.is_set():
                return
            try:
                top.destroy()
            except Exception:
                pass
            if ok and not token.is_set():
                allowed.append(True)
            ans.set()

        tk.Button(btn_row, text="拒绝（跳过真输入）", command=lambda: _decide(False), font=("Microsoft YaHei UI", 9, "bold"), bg="#e2e8f0", fg="#142e35", relief="flat", padx=12, pady=6).pack(side="left")
        tk.Button(btn_row, text="授权本次操作", command=lambda: _decide(True), font=("Microsoft YaHei UI", 9, "bold"), bg="#086858", fg="white", relief="flat", padx=12, pady=6).pack(side="right")
        top.protocol("WM_DELETE_WINDOW", lambda: _decide(False))
        top.after(timeout_s * 1000, lambda: _decide(False))
        top.lift()

    root.after(0, _open)
    while not ans.wait(0.05):
        if token.is_set():
            return False
    return bool(allowed)


def _run_tk_user_prompt(root: tk.Tk, heading: str, body: str, button_label: str = "我已完成", timeout_s: int = 90) -> bool:
    done = threading.Event()
    clicked: List[bool] = []
    _say(f"【需要本人参与】{heading} —— {body}（最多等待 {timeout_s} 秒）")

    def _open():
        top = tk.Toplevel(root)
        top.title("Live Pilot v0.3  ·  受控真机验收提示")
        top.configure(bg="#fef3c7", padx=18, pady=14)
        top.attributes("-topmost", True)
        top.geometry("+80+80")
        tk.Label(top, text=heading, font=("Microsoft YaHei UI", 10, "bold"), bg="#fef3c7", fg="#92400e").pack(anchor="w")
        tk.Label(top, text=body, font=("Microsoft YaHei UI", 9), bg="#fef3c7", fg="#78350f", justify="left", wraplength=520).pack(pady=8, anchor="w")

        def _finish(ok: bool):
            if done.is_set():
                return
            try:
                top.destroy()
            except Exception:
                pass
            if ok:
                clicked.append(True)
            done.set()

        btn_row = tk.Frame(top, bg="#fef3c7")
        btn_row.pack(fill="x")
        tk.Button(btn_row, text="跳过本项", command=lambda: _finish(False), bg="#fde68a", fg="#78350f", relief="flat", padx=10, pady=5).pack(side="left")
        tk.Button(btn_row, text=button_label, command=lambda: _finish(True), bg="#086858", fg="white", font=("Microsoft YaHei UI", 9, "bold"), relief="flat", padx=12, pady=5).pack(side="right")
        top.protocol("WM_DELETE_WINDOW", lambda: _finish(False))
        top.after(timeout_s * 1000, lambda: _finish(False))

    root.after(0, _open)
    done.wait(timeout=timeout_s + 2)
    return bool(clicked)


def _make_tk_thread():
    ready = threading.Event()
    holder: Dict[str, Any] = {}

    def _ui():
        root = tk.Tk()
        root.withdraw()
        holder["root"] = root
        ready.set()
        root.mainloop()

    t = threading.Thread(target=_ui, daemon=True)
    t.start()
    ready.wait(timeout=3.0)
    return holder["root"], t


def _run_stage1(args, out_dir: Path, fixture: Dict[str, Any], report: Dict[str, Any]) -> None:
    """Stage 1: Real Explorer, Notepad TXT, Word DOCX, and isolated Edge (ZERO SendInput!)."""
    before_wins = enumerate_work_windows(include_minimized=True)
    before_hwnds = {w.hwnd for w in before_wins}
    before_explorer = {w.hwnd for w in before_wins if w.cls == "CabinetWClass"}
    before_pids = {w.pid for w in before_wins}
    report["before_windows_count"] = len(before_wins)
    report["before_explorer_hwnds"] = sorted(before_explorer)

    root, _tk_t = _make_tk_thread()
    ov = PilotOverlay(root)
    gate = Gate()
    tracker = PointerStateTracker()
    cursor_guard = SystemCursorVisibilityGuard(allow_hide=False)
    listener = DoubleEscEmergencyListener(lambda r: gate.change(freeze=True))
    listener.start()
    input_monitor = PhysicalInputMonitor(pointer_tracker=tracker, idle_threshold_ms=600.0, install_hooks=True)
    input_monitor.start()
    submitter = UnifiedInputSubmitter(gate=gate, input_monitor=input_monitor, pointer_tracker=tracker, cursor_guard=cursor_guard)
    grounder = LocalFastGrounder()
    model = LocalModel()
    uia = ExplorerUiaWorker()

    created_hwnds: List[int] = []
    created_pids: List[int] = []
    server = LocalPageServer(fixture["web_dir"])
    url = server.start()
    report["local_page_url"] = url
    report["safety_checks_startup"] = {
        "double_esc_listener_running": listener.is_running,
        "physical_input_monitor_healthy": input_monitor.is_healthy,
        "desktop_input_authorized_default": submitter.auth.granted,
        "system_cursor_hidden": cursor_guard.is_hidden,
    }

    ambiguous_seen: List[List[str]] = []
    rebound_log: List[Dict[str, Any]] = []
    pointer_events: List[Dict[str, Any]] = []

    def _on_ptr(state, label, client_xy, bbox_client, screen_xy, bbox_screen):
        pointer_events.append({"state": state, "label": label, "screen_xy": list(screen_xy) if screen_xy else None})
        if screen_xy is not None:
            root.after(0, lambda: ov.show_at(screen_xy[0], screen_xy[1], state=state, label=label, target_bbox_screen=bbox_screen, smooth=False))

    def _on_ambig(choices, mode, auth_root):
        ambiguous_seen.append([c.name for c in choices])

    def _on_rebound(new_w: WindowInfo, ev: str):
        rebound_log.append({"hwnd": new_w.hwnd, "pid": new_w.pid, "title": new_w.title, "evidence": ev})

    ctrl = UnifiedTaskController(
        gate=gate, grounder=grounder, model=model, uia=uia, listener=listener,
        input_monitor=input_monitor, pointer_tracker=tracker, submitter=submitter,
        ask_confirm=lambda *_a: (_ for _ in ()).throw(ValueError("stage1_no_confirm_expected")),
        ask_desktop_auth=lambda *_a: False,
        on_pointer=_on_ptr,
        on_ambiguous=_on_ambig,
        on_target_rebound=_on_rebound,
    )

    try:
        # ── Scenario 1: Real Explorer -> ambiguity -> Notepad TXT -> find 预算 -> 换成周报 ──
        _say("场景 1/3：启动临时资源管理器，测试同名消歧、打开真实记事本 TXT、跟进查找「预算」段落并转向周报（零 SendInput）…")
        fg_initial = int(_user32.GetForegroundWindow())
        cur_before = get_physical_cursor_pos()
        subprocess.Popen(["explorer.exe", fixture["auth_dir"]])
        exp_win = _wait_new_window(
            before_hwnds | before_explorer,
            lambda w: w.cls == "CabinetWClass",
            timeout_s=10.0,
        )
        s1: Dict[str, Any] = {"ok": False, "cursor_before": list(cur_before) if cur_before else None}
        if exp_win is None:
            s1["error"] = "new_explorer_window_not_found"
        else:
            created_hwnds.append(exp_win.hwnd)
            # Wait briefly for Explorer Shell.Application registration
            snap = None
            for _ in range(15):
                snap = uia.inspect_explorer(exp_win.hwnd, exp_win.pid)
                if snap.ok and snap.is_explorer and len(snap.items) >= 3:
                    break
                time.sleep(0.25)
            s1["explorer_hwnd"] = exp_win.hwnd
            s1["explorer_pid"] = exp_win.pid
            s1["explorer_items"] = [it.name for it in snap.items] if (snap and snap.ok) else []
            s1["explorer_shot"] = _save_printwindow(exp_win.pid, exp_win.hwnd, grounder, out_dir / "s1_explorer.jpg")

            exp_target = Target(exp_win.hwnd, exp_win.pid, exp_win.title, exp_win.cls)
            ctrl.last_explorer_target = exp_target
            ctrl.auth_root = fixture["auth_dir"]
            actor_exp = BackgroundWindowActions(
                exp_target, grounder, gate, listener,
                lambda *_a: None, uia, auth_root=fixture["auth_dir"],
                on_pointer=_on_ptr, on_ambiguous=_on_ambig,
            )

            # 1a. Ambiguous "打开项目说明" must NOT guess first!
            t_amb = time.perf_counter()
            _, r_amb = ctrl.execute_step(actor_exp, Action("open_external", "项目说明"), gate.change())
            s1["ambiguity"] = {"res": r_amb, "choices_seen": ambiguous_seen, "ms": round((time.perf_counter() - t_amb) * 1000, 1)}

            # 1b. Explicit "打开项目说明.txt" -> real Notepad handoff
            t_open = time.perf_counter()
            new_t, r_open = ctrl.execute_step(actor_exp, Action("open_external", "项目说明.txt"), gate.change())
            open_ms = round((time.perf_counter() - t_open) * 1000, 1)
            s1["open_txt"] = {"res": r_open, "ms": open_ms}
            if r_open.get("status") == "handoff_opened":
                np_hwnd = int(r_open["new_hwnd"])
                np_pid = int(r_open["new_pid"])
                if np_hwnd not in before_hwnds:
                    created_hwnds.append(np_hwnd)
                if np_pid not in before_pids:
                    created_pids.append(np_pid)
                time.sleep(0.6)
                np_target = Target(np_hwnd, np_pid, str(r_open["new_title"]), "Notepad")
                actor_np = BackgroundWindowActions(
                    np_target, grounder, gate, listener, lambda *_a: None, uia,
                    auth_root=fixture["auth_dir"], on_pointer=_on_ptr,
                )
                # 1c. Find & point "预算" paragraph in real Notepad!
                t_find = time.perf_counter()
                try:
                    _, r_find = ctrl.execute_step(actor_np, Action("find_text", "预算"), gate.change())
                    find_ms = round((time.perf_counter() - t_find) * 1000, 1)
                    s1["find_budget_notepad"] = {
                        "res": r_find,
                        "ms": find_ms,
                        "token_in_snippet": (fixture["budget_tok"] in str(r_find.get("snippet", ""))),
                    }
                except Exception as exc:
                    s1["find_budget_notepad"] = {"error": str(exc)}
                time.sleep(0.25)
                s1["notepad_shot"] = _save_printwindow(np_pid, np_hwnd, grounder, out_dir / "s1_notepad_budget.jpg")

                # 1d. Reword "等一下，换成周报" while bound to Notepad -> preserves Explorer folder context!
                t_sw = time.perf_counter()
                try:
                    _, r_sw = ctrl.execute_step(actor_np, Action("open_external", "周报"), gate.change())
                    sw_ms = round((time.perf_counter() - t_sw) * 1000, 1)
                    sw_hwnd = int(r_sw.get("new_hwnd", np_hwnd))
                    sw_pid = int(r_sw.get("new_pid", np_pid))
                    time.sleep(0.5)
                    insp_w = uia.inspect_window(sw_hwnd, sw_pid)
                    s1["switch_weekly"] = {
                        "res": r_sw,
                        "ms": sw_ms,
                        "token_in_uia": (fixture["weekly_tok"] in str(insp_w.get("snippet", ""))),
                    }
                    s1["notepad_weekly_shot"] = _save_printwindow(sw_pid, sw_hwnd, grounder, out_dir / "s1_notepad_weekly.jpg")
                    if sw_hwnd not in before_hwnds and sw_hwnd not in created_hwnds:
                        created_hwnds.append(sw_hwnd)
                    if sw_pid not in before_pids and sw_pid not in created_pids:
                        created_pids.append(sw_pid)
                except Exception as exc:
                    s1["switch_weekly"] = {"error": str(exc)}

            s1["ok"] = bool(
                r_amb.get("status") == "ambiguous"
                and r_open.get("status") == "handoff_opened"
                and s1.get("find_budget_notepad", {}).get("res", {}).get("status") == "found_text"
                and s1.get("switch_weekly", {}).get("res", {}).get("status") == "handoff_opened"
            )
        cur_after = get_physical_cursor_pos()
        s1["cursor_after"] = list(cur_after) if cur_after else None
        s1["cursor_unchanged"] = (cur_before == cur_after)
        report["scenarios"]["1_explorer_notepad_txt"] = s1
        _say(f"场景 1 完成：ok={s1['ok']}，消歧={s1.get('ambiguity',{}).get('res',{}).get('status')}，TXT查找={s1.get('find_budget_notepad',{}).get('res',{}).get('via')}，换周报={s1.get('switch_weekly',{}).get('res',{}).get('status')}，光标未动={s1['cursor_unchanged']}")

        # ── Scenario 2: Real Microsoft Word DOCX check ──
        _say("场景 2/3：测试用真实 Microsoft Word 打开临时 DOCX，核对是否弹窗拦截及文档身份/预算段落…")
        before_word_wins = {w.hwnd for w in enumerate_work_windows(include_minimized=True)}
        t_w0 = time.perf_counter()
        hr_word = launch_associated_app_and_bind(
            fixture["docx_path"], fixture["auth_dir"], uia=uia, timeout_s=10.0,
        )
        word_ms = round((time.perf_counter() - t_w0) * 1000, 1)
        new_word_wins = [
            {"hwnd": w.hwnd, "pid": w.pid, "cls": w.cls, "title": w.title}
            for w in enumerate_work_windows(include_minimized=True)
            if w.hwnd not in before_word_wins and w.hwnd not in before_hwnds
        ]
        for nw in new_word_wins:
            if nw["hwnd"] not in created_hwnds:
                created_hwnds.append(nw["hwnd"])
            if nw["pid"] not in before_pids and nw["pid"] not in created_pids:
                created_pids.append(nw["pid"])

        s2: Dict[str, Any] = {
            "ok": False,
            "handoff_ok": hr_word.ok,
            "launched": hr_word.launched,
            "verified": hr_word.verified,
            "app_name": hr_word.app_name,
            "evidence": hr_word.identity_evidence,
            "reason": hr_word.reason,
            "elapsed_ms": word_ms,
            "new_windows_observed": new_word_wins,
        }
        if hr_word.ok and hr_word.target is not None:
            wt = hr_word.target
            time.sleep(0.8)
            s2["word_shot"] = _save_printwindow(wt.pid, wt.hwnd, grounder, out_dir / "s2_word_docx.jpg")
            ft_w = uia.find_text(wt.hwnd, wt.pid, "预算")
            insp_wd = uia.inspect_window(wt.hwnd, wt.pid)
            s2["find_budget_word_uia"] = ft_w
            s2["word_token_in_uia"] = (
                fixture["docx_tok"] in str(ft_w.get("snippet", ""))
                or fixture["docx_tok"] in str(insp_wd.get("snippet", ""))
            )
            s2["ok"] = bool(ft_w.get("ok") or s2["word_token_in_uia"])
            if ft_w.get("ok") and ft_w.get("bbox_screen"):
                bs = tuple(int(v) for v in ft_w["bbox_screen"])
                root.after(0, lambda: ov.show_at((bs[0] + bs[2]) // 2, (bs[1] + bs[3]) // 2, state="pointing", label="Word预算", target_bbox_screen=bs, smooth=False))
                time.sleep(0.4)
        elif new_word_wins:
            nw0 = new_word_wins[0]
            s2["word_dialog_shot"] = _save_printwindow(nw0["pid"], nw0["hwnd"], grounder, out_dir / "s2_word_dialog.jpg")
        report["scenarios"]["2_word_docx"] = s2
        _say(f"场景 2 完成：Word handoff_ok={hr_word.ok}，verified={hr_word.verified}，新窗口={[w['title'] for w in new_word_wins]}，原因={hr_word.reason or '已确认'}")

        # ── Scenario 3: Isolated Edge local acceptance page (launch + locate_only, NO clicks yet) ──
        _say("场景 3/3：启动隔离 Microsoft Edge 本地验收页，测试 OCR/VLM「在哪」只指路不点击…")
        edge_exe = str(installed_exe("Microsoft/Edge/Application/msedge.exe"))
        before_edge = {w.hwnd for w in enumerate_work_windows(include_minimized=True)}
        edge_proc = subprocess.Popen(
            [
                edge_exe,
                f"--user-data-dir={fixture['edge_dir']}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                "--new-window",
                "--window-size=960,640",
                "--window-position=120,120",
                url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        edge_win = _wait_new_window(
            before_edge | before_hwnds,
            lambda w: fixture["page_tok"] in w.title or ("LivePilot-v03" in w.title),
            timeout_s=12.0,
        )
        s3: Dict[str, Any] = {"ok": False, "edge_launcher_pid": edge_proc.pid}
        if edge_win is None:
            s3["error"] = "isolated_edge_window_not_found"
        else:
            created_hwnds.append(edge_win.hwnd)
            if edge_win.pid not in before_pids:
                created_pids.append(edge_win.pid)
            time.sleep(0.8)
            s3["edge_hwnd"] = edge_win.hwnd
            s3["edge_pid"] = edge_win.pid
            s3["edge_title"] = edge_win.title
            s3["page_state_before"] = server.snapshot_state()
            s3["edge_shot"] = _save_printwindow(edge_win.pid, edge_win.hwnd, grounder, out_dir / "s3_edge_initial.jpg")

            edge_target = Target(edge_win.hwnd, edge_win.pid, edge_win.title, edge_win.cls)
            actor_edge = BackgroundWindowActions(
                edge_target, grounder, gate, listener, lambda *_a: None, uia,
            )
            # Test "在哪" point-only (ZERO clicks!)
            t_loc = time.perf_counter()
            _, r_sub = ctrl.execute_step(actor_edge, Action("locate_only", "提交"), gate.change())
            s3["locate_submit"] = {"res": r_sub, "ms": round((time.perf_counter() - t_loc) * 1000, 1)}

            # Locate owner-drawn canvas star icon using VLM (ground truth NOT given!)
            frame_e = ctrl.capture_observed_frame(edge_target)
            if frame_e.jpeg_bytes:
                t_vlm = time.perf_counter()
                nx, ny = model.icon("蓝色五角星图标", frame_e.jpeg_bytes, gate.change())
                vlm_ms = round((time.perf_counter() - t_vlm) * 1000, 1)
                px_star = round(nx * (frame_e.client_size[0] - 1) / 1000.0)
                py_star = round(ny * (frame_e.client_size[1] - 1) / 1000.0)
                s3["locate_star_vlm"] = {
                    "norm_xy": [nx, ny],
                    "client_xy": [px_star, py_star],
                    "ms": vlm_ms,
                }
                # Check independent ground truth AFTER localization!
                st_now = server.snapshot_state()
                s3["page_state_after_locate_only"] = st_now
                s3["zero_clicks_during_locate"] = (
                    st_now.get("submitClicks", 0) == 0
                    and st_now.get("reflowClicks", 0) == 0
                    and st_now.get("starClicks", 0) == 0
                )
            s3["ok"] = bool(
                s3.get("locate_submit", {}).get("res", {}).get("status") == "located_only"
                and s3.get("locate_star_vlm")
                and s3.get("zero_clicks_during_locate")
            )
        report["scenarios"]["3_edge_locate_only"] = s3
        _say(f"场景 3 完成：ok={s3['ok']}，提交定位={s3.get('locate_submit',{}).get('res',{}).get('via')}，星标VLM={s3.get('locate_star_vlm',{}).get('client_xy')}，仅指路零点击={s3.get('zero_clicks_during_locate')}")

        report["real_sendinput_calls_stage1"] = len(submitter.send_log)
        report["created_hwnds"] = sorted(set(created_hwnds))
        report["created_pids"] = sorted(set(created_pids))
        report["rebound_log"] = rebound_log
        report["pointer_events_count"] = len(pointer_events)
    finally:
        # Save session metadata so Stage 2 can reuse OR cleanly close ONLY our own instances
        (out_dir / "stage1_state.json").write_text(json.dumps({
            "fixture": fixture,
            "before_hwnds": sorted(before_hwnds),
            "before_pids": sorted(before_pids),
            "created_hwnds": sorted(set(created_hwnds)),
            "created_pids": sorted(set(created_pids)),
            "local_page_url": url,
            "scenarios": report["scenarios"],
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        ov.destroy()
        root.after(0, root.quit)
        server.stop()
        input_monitor.stop()
        listener.stop()
        cursor_guard.close()
        uia.close()
        grounder.close()
        model.close()

        # Close ONLY our newly spawned Word/Edge/Explorer/Notepad instances cleanly
        if not args.keep_windows:
            _say("清理本次创建的独立测试窗口（不影响你的任何原有窗口）…")
            for h in reversed(created_hwnds):
                _close_hwnd_safely(h, before_hwnds)
            time.sleep(0.5)


def _run_stage2(args, out_dir: Path, fixture: Dict[str, Any], report: Dict[str, Any]) -> None:
    """
    Stage 2: Authorized real SendInput tests on NEW isolated blank Notepad & local Edge page,
    plus real human takeover & Double-Esc test.
    NEVER auto-clicks authorization dialogs!
    """
    before_wins = enumerate_work_windows(include_minimized=True)
    before_hwnds = {w.hwnd for w in before_wins}
    before_pids = {w.pid for w in before_wins}
    created_hwnds: List[int] = []
    created_pids: List[int] = []

    root, _tk_t = _make_tk_thread()
    ov = PilotOverlay(root)
    gate = Gate()
    tracker = PointerStateTracker()
    cursor_guard = SystemCursorVisibilityGuard(allow_hide=False)
    estop_ts: List[float] = []

    def _on_estop(reason: str):
        estop_ts.append(time.perf_counter() * 1000.0)
        ctrl.bump_task_version(freeze=True)
        root.after(0, lambda: ov.hide())
        _say(f"【急停触发】原因={reason}，已冻结任务、撤销授权并释放 Pilot 按下键，不会自动恢复。")

    listener = DoubleEscEmergencyListener(_on_estop)
    listener.start()
    takeover_events: List[Tuple[float, str]] = []

    def _on_user_act(cat: str):
        takeover_events.append((time.perf_counter() * 1000.0, cat))
        root.after(0, lambda: ov.park_yield("用户操作中，已让路"))

    input_monitor = PhysicalInputMonitor(
        on_user_activity=_on_user_act,
        pointer_tracker=tracker,
        idle_threshold_ms=600.0,
        install_hooks=True,
    )
    input_monitor.start()
    submitter = UnifiedInputSubmitter(gate=gate, input_monitor=input_monitor, pointer_tracker=tracker, cursor_guard=cursor_guard)
    grounder = LocalFastGrounder()
    model = LocalModel()
    uia = ExplorerUiaWorker()
    server = LocalPageServer(fixture["web_dir"])
    url = server.start()

    report["safety_checks_startup"] = {
        "double_esc_listener_running": listener.is_running,
        "physical_input_monitor_healthy": input_monitor.is_healthy,
        "desktop_input_authorized_default": submitter.auth.granted,
    }
    if not (listener.is_running and input_monitor.is_healthy):
        raise RuntimeError("双 Esc 监听或物理输入监听不可用，已拒绝真实输入。")

    def _ask_auth(tok: threading.Event, title: str, hwnd: int, scope: str) -> bool:
        return _run_tk_auth_dialog(root, title, hwnd, scope, ctrl.task_version, tok, timeout_s=args.auth_timeout)

    ctrl = UnifiedTaskController(
        gate=gate, grounder=grounder, model=model, uia=uia, listener=listener,
        input_monitor=input_monitor, pointer_tracker=tracker, submitter=submitter,
        ask_confirm=lambda tok, desc, _p: _run_tk_auth_dialog(root, "敏感动作确认", 0, desc, ctrl.task_version, tok, timeout_s=args.auth_timeout) or (_ for _ in ()).throw(ValueError("未确认")),
        ask_desktop_auth=_ask_auth,
        on_pointer=lambda st, lb, cx, bc, sx, bs: root.after(0, lambda: ov.show_at(sx[0], sx[1], state=st, label=lb, target_bbox_screen=bs, smooth=False)) if sx else None,
    )

    try:
        # ── Scenario 4: Blank Notepad chunked typing + mid-stream interrupt + reword ──
        _say("场景 4/6：打开空白测试记事本，等待你在 Live Pilot 弹窗中授权后，测试分段输入与中途「停一下」打断…")
        np_proc = subprocess.Popen(["notepad.exe", fixture["blank_path"]])
        np_win = _wait_new_window(before_hwnds, lambda w: "空白草稿" in w.title, timeout_s=10.0)
        s4: Dict[str, Any] = {"ok": False}
        if np_win is None:
            s4["error"] = "blank_notepad_not_found"
        else:
            created_hwnds.append(np_win.hwnd)
            if np_win.pid not in before_pids:
                created_pids.append(np_win.pid)
            time.sleep(0.6)
            tok4 = ctrl.bump_task_version()
            _say("预告：将向「空白草稿.txt」前台窗口发送第一段文字并在中途打断，不会保存到硬盘。")
            authed = _ask_auth(tok4, np_win.title, np_win.hwnd, "在空白测试记事本「空白草稿.txt」内分段输入并测试中途打断")
            s4["user_authorized"] = authed
            if not authed:
                s4["status"] = "declined_or_timeout"
            else:
                submitter.grant_authorization(ctrl.task_version, np_win.hwnd, "blank_notepad_typing")
                _user32.SetForegroundWindow(ctypes.wintypes.HWND(np_win.hwnd))
                time.sleep(0.35)
                # Ensure user idle before sending
                if not ctrl.wait_until_user_idle(tok4, max_wait_s=15.0):
                    s4["status"] = "user_busy_skipped"
                else:
                    first_text = "第一段测试输入：项目预算核对记录正在分段输入中……"
                    # Trigger synthetic verbal "停一下" interrupt right after 6 chars!
                    interrupt_ms: List[float] = []
                    sent_tracker: List[int] = [0]
                    def _mid_stop(n_sent: int, _total: int):
                        sent_tracker[0] = n_sent
                        if n_sent >= 6 and not interrupt_ms:
                            interrupt_ms.append(time.perf_counter() * 1000.0)
                            _say("触发「停一下」打断，旧输入任务立即失效…")
                            tok4.set()

                    _say(f"开始输入（预告）：「{first_text}」（将在约 6 字处触发中途打断）")
                    try:
                        ok1, n_sent1, r1 = submitter.submit_text_chunked(
                            token=tok4, target_hwnd=np_win.hwnd, target_pid=np_win.pid,
                            text=first_text, chunk_size=3, chunk_delay_s=0.08,
                            on_chunk_sent=_mid_stop,
                        )
                    except Cancelled:
                        ok1, n_sent1, r1 = False, sent_tracker[0], "cancelled_mid_stream"
                    last_send1 = submitter.last_send_ms
                    time.sleep(0.25)
                    insp_mid = uia.inspect_window(np_win.hwnd, np_win.pid)
                    s4["mid_interrupt"] = {
                        "completed": ok1,
                        "chars_sent": n_sent1,
                        "reason": r1,
                        "interrupt_ms": round(interrupt_ms[0], 2) if interrupt_ms else None,
                        "last_send_ms": round(last_send1, 2),
                        "text_after_stop": str(insp_mid.get("snippet", "")),
                    }
                    # Now switch/reword (appends cleanly without deleting prior text!)
                    tok4b = ctrl.bump_task_version()
                    reword_text = "\n改口追加：周四下午确认预算明细。"
                    _say(f"开始改口追加（不删原有文字）：「{reword_text.strip()}」")
                    if ctrl.wait_until_user_idle(tok4b, max_wait_s=10.0):
                        try:
                            ok2, n_sent2, r2 = submitter.submit_text_chunked(
                                token=tok4b, target_hwnd=np_win.hwnd, target_pid=np_win.pid,
                                text=reword_text, chunk_size=4, chunk_delay_s=0.05,
                            )
                        except Cancelled:
                            ok2, n_sent2, r2 = False, 0, "cancelled"
                        time.sleep(0.3)
                        insp_end = uia.inspect_window(np_win.hwnd, np_win.pid)
                        s4["reword_append"] = {
                            "ok": ok2,
                            "chars_sent": n_sent2,
                            "reason": r2,
                            "text_final": str(insp_end.get("snippet", "")),
                        }
                    s4["shot"] = _save_printwindow(np_win.pid, np_win.hwnd, grounder, out_dir / "s4_notepad_typed.jpg")
                    s4["ok"] = bool(
                        (not ok1)
                        and n_sent1 > 0
                        and s4.get("reword_append", {}).get("ok")
                        and "改口追加" in s4.get("reword_append", {}).get("text_final", "")
                    )
        report["scenarios"]["4_notepad_sendinput_interrupt"] = s4
        _say(f"场景 4 完成：ok={s4['ok']}，打断前已发={s4.get('mid_interrupt',{}).get('chars_sent')} 字，改口追加={s4.get('reword_append',{}).get('ok')}")

        # ── Scenario 5: Isolated Edge real click "重排列表" + VLM click star icon ──
        _say("场景 5/6：启动隔离 Edge 本地验收页，等待授权后真实点击「重排列表」与自绘五角星图标…")
        edge_exe = str(installed_exe("Microsoft/Edge/Application/msedge.exe"))
        before_edge = {w.hwnd for w in enumerate_work_windows(include_minimized=True)}
        subprocess.Popen(
            [
                edge_exe, f"--user-data-dir={fixture['edge_dir']}",
                "--no-first-run", "--no-default-browser-check", "--disable-sync",
                "--new-window", "--window-size=960,640", "--window-position=120,120", url,
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        edge_win = _wait_new_window(
            before_edge | before_hwnds,
            lambda w: fixture["page_tok"] in w.title or "LivePilot-v03" in w.title,
            timeout_s=12.0,
        )
        s5: Dict[str, Any] = {"ok": False}
        if edge_win is None:
            s5["error"] = "isolated_edge_not_found"
        else:
            created_hwnds.append(edge_win.hwnd)
            if edge_win.pid not in before_pids:
                created_pids.append(edge_win.pid)
            time.sleep(0.9)
            tok5 = ctrl.bump_task_version()
            _say("预告：将向隔离 Edge 本地验收页点击「重排列表」和蓝色五角星图标。")
            authed_e = _ask_auth(tok5, edge_win.title, edge_win.hwnd, "在隔离 Edge 本地验收页点击「重排列表」和自绘五角星图标")
            s5["user_authorized"] = authed_e
            if not authed_e:
                s5["status"] = "declined_or_timeout"
            else:
                submitter.grant_authorization(ctrl.task_version, edge_win.hwnd, "edge_local_page_click")
                _user32.SetForegroundWindow(ctypes.wintypes.HWND(edge_win.hwnd))
                time.sleep(0.35)
                edge_target = Target(edge_win.hwnd, edge_win.pid, edge_win.title, edge_win.cls)
                actor_e = BackgroundWindowActions(edge_target, grounder, gate, listener, lambda *_a: None, uia)
                st_before = server.snapshot_state()
                s5["state_before"] = st_before

                # 5a. Click "重排列表" (UIA first, or authorized visual SendInput)
                if ctrl.wait_until_user_idle(tok5, max_wait_s=15.0):
                    _say("执行：点击「重排列表」…")
                    try:
                        _, r_reflow = ctrl.execute_step(actor_e, Action("click", "重排列表"), tok5)
                    except Exception as exc:
                        r_reflow = {"error": str(exc)}
                    time.sleep(0.45)
                    st_after_reflow = server.snapshot_state()
                    s5["click_reflow"] = {
                        "res": r_reflow,
                        "reflow_clicks": st_after_reflow.get("reflowClicks"),
                        "budget_top_before": (st_before.get("rects") or {}).get("budgetTop"),
                        "budget_top_after": (st_after_reflow.get("rects") or {}).get("budgetTop"),
                    }
                    s5["shot_after_reflow"] = _save_printwindow(edge_win.pid, edge_win.hwnd, grounder, out_dir / "s5_edge_after_reflow.jpg")

                # 5b. Click owner-drawn canvas star icon via local Qwen3-VL 4B (NO ground truth given!)
                tok5b = ctrl.bump_task_version()
                if ctrl.wait_until_user_idle(tok5b, max_wait_s=15.0):
                    _say("执行：使用本地 Qwen3-VL 定位并点击蓝色五角星图标…")
                    try:
                        _, r_star = ctrl.execute_step(actor_e, Action("icon", "蓝色五角星图标"), tok5b)
                    except Exception as exc:
                        r_star = {"error": str(exc)}
                    time.sleep(0.4)
                    st_after_star = server.snapshot_state()
                    s5["click_star"] = {
                        "res": r_star,
                        "star_clicks": st_after_star.get("starClicks"),
                        "gt_star_center": (st_after_star.get("rects") or {}).get("starCenter"),
                    }
                    s5["shot_after_star"] = _save_printwindow(edge_win.pid, edge_win.hwnd, grounder, out_dir / "s5_edge_after_star.jpg")

                s5["ok"] = bool(
                    (s5.get("click_reflow", {}).get("reflow_clicks") or 0) >= 1
                    and (s5.get("click_star", {}).get("star_clicks") or 0) >= 1
                )
        report["scenarios"]["5_edge_sendinput_reflow_star"] = s5
        _say(f"场景 5 完成：ok={s5['ok']}，重排次数={s5.get('click_reflow',{}).get('reflow_clicks')}，星标点击={s5.get('click_star',{}).get('star_clicks')}")

        # ── Scenario 6: Real user takeover yield & real double-Esc emergency stop ──
        s6: Dict[str, Any] = {"ok": False}
        takeover_events.clear()
        sends_before_s6 = len(submitter.send_log)
        moved_ok = _run_tk_user_prompt(
            root,
            "真人让路测试（请动一下鼠标）",
            "请随意移动一下鼠标或按一下 Shift，然后点击下方「我已完成」。本步骤不会移动你的鼠标。",
            button_label="我已完成",
            timeout_s=args.human_timeout,
        )
        s6["user_yield_prompt_done"] = moved_ok
        s6["real_user_events_detected"] = len(takeover_events)
        s6["last_user_event_categories"] = [e[1] for e in takeover_events[-5:]]
        s6["sends_during_user_yield"] = len(submitter.send_log) - sends_before_s6

        estop_ts.clear()
        estop_ok = _run_tk_user_prompt(
            root,
            "真实双 Esc 急停测试",
            "请连续快速按两次键盘左上角 Esc 键（450 ms 内），测试急停冻结；触发后本窗口也会自动提示结果。",
            button_label="我已按过双 Esc",
            timeout_s=args.human_timeout,
        )
        time.sleep(1.5)
        s6["double_esc_triggered"] = bool(estop_ts)
        s6["frozen_after_double_esc"] = gate.frozen
        s6["stayed_frozen_after_1500ms"] = gate.frozen
        s6["desktop_auth_revoked_after_estop"] = (not submitter.auth.granted) if gate.frozen else None
        s6["ok"] = bool(
            s6["real_user_events_detected"] > 0
            and s6["sends_during_user_yield"] == 0
            and s6["double_esc_triggered"]
            and s6["stayed_frozen_after_1500ms"]
        )
        report["scenarios"]["6_human_yield_and_double_esc"] = s6
        _say(f"场景 6 完成：ok={s6['ok']}，捕获真人事件={s6['real_user_events_detected']}，双Esc冻结={s6['double_esc_triggered']}，静止未恢复={s6['stayed_frozen_after_1500ms']}")

        report["total_real_sendinput_batches"] = len(submitter.send_log)
        report["send_log"] = submitter.send_log
        report["rejected_log"] = submitter.rejected_log
    finally:
        ov.destroy()
        root.after(0, root.quit)
        server.stop()
        input_monitor.stop()
        listener.stop()
        cursor_guard.close()
        uia.close()
        grounder.close()
        model.close()
        _say("清理场景 4/5 创建的独立测试窗口…")
        for h in reversed(created_hwnds):
            _close_hwnd_safely(h, before_hwnds)
        time.sleep(0.5)


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Pilot v0.3 controlled live-desktop acceptance")
    parser.add_argument("--phase", choices=("stage1", "stage2"), required=True)
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--fixture-json", default="")
    parser.add_argument("--keep-windows", action="store_true")
    parser.add_argument("--auth-timeout", type=int, default=90)
    parser.add_argument("--human-timeout", type=int, default=90)
    args = parser.parse_args()

    ts = time.strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) if args.out_dir else ((WORK_DIR / "results") / f"v03_live_accept_{ts}")
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.fixture_json and Path(args.fixture_json).is_file():
        fixture = json.loads(Path(args.fixture_json).read_text(encoding="utf-8"))
    else:
        tmp_dir = Path(tempfile.gettempdir()) / f"lp_v03_live_{ts}"
        fixture = _prepare_fixture(tmp_dir)
        (out_dir / "fixture.json").write_text(json.dumps(fixture, ensure_ascii=False, indent=2), encoding="utf-8")

    report: Dict[str, Any] = {
        "phase": args.phase,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "out_dir": str(out_dir),
        "fixture_dir": fixture["tmp_dir"],
        "scenarios": {},
    }

    try:
        if args.phase == "stage1":
            _run_stage1(args, out_dir, fixture, report)
        else:
            _run_stage2(args, out_dir, fixture, report)
    finally:
        report["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        rpath = out_dir / f"report_{args.phase}.json"
        rpath.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        _say(f"报告已写入：{rpath}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
