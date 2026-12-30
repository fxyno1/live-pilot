"""
Phase 0C Interactive Live Demo:
Launches:
  1. PilotTest synthetic target window (left side)
  2. Single-instance LivePilotHost with Win32PilotWindowObserver + DoubleEscEmergencyListener
     + real iCode Dive sidecar (isolated --data-dir under the configured work directory)
  3. MinimalApprovalWindow + DSH/Codex real thin MCP stdio subprocess trigger panel (right side)

Reads API key ONLY from env ICODE_DIVE_LIVE_API_KEY (never persisted or printed).
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import simpledialog
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from live_pilot.paths import ROOT as REPO_ROOT, WORK_DIR
from live_pilot.backends.icode_dive_sidecar import ICodeDiveSidecarBackend
from live_pilot.grounding import LocalFastGrounder, LocalGroundingServer
from live_pilot.host import LivePilotHost, SingleInstanceGuard
from live_pilot.ipc import HostIPCServer
from live_pilot.observers.win32_pilot_observer import Win32PilotWindowObserver
from live_pilot.safety import DoubleEscEmergencyListener
from live_pilot.ui.approval_window import MinimalApprovalWindow

PILOT_SCRIPT = WORK_DIR / "pilot_test_window.py"
PILOT_PORT = 18766
RUNTIME_DESC = WORK_DIR / "runtime/phase0c_ipc.json"
DATA_DIR = WORK_DIR / "data/phase0c_demo"
LOG_PATH = WORK_DIR / "results/phase0c_demo_log.jsonl"


class ThinMCPClient:
    """Real `python -m live_pilot.mcp_server` stdio subprocess (DSH / Codex simulator)."""

    def __init__(self, descriptor: Path, client_name: str) -> None:
        self.client_name = client_name
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "live_pilot.mcp_server",
                "--descriptor",
                str(descriptor),
                "--client-name",
                client_name,
            ],
            cwd=REPO_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=os.environ.copy(),
        )
        self._id = 0
        self._lock = threading.Lock()
        self.request("initialize", {"clientInfo": {"name": client_name}})

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            self._id += 1
            req = {"jsonrpc": "2.0", "id": self._id, "method": method}
            if params is not None:
                req["params"] = params
            assert self.proc.stdin is not None and self.proc.stdout is not None
            self.proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            raw = self.proc.stdout.readline()
            if not raw:
                raise RuntimeError(f"MCP client {self.client_name} closed stdout")
            return json.loads(raw.decode("utf-8"))

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        if "error" in resp:
            return {"mcp_error": resp["error"]}
        return resp["result"]["structuredContent"]

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=2.0)
        except Exception:
            self.proc.kill()
        for s in (self.proc.stdout, self.proc.stderr):
            if s:
                try:
                    s.close()
                except Exception:
                    pass


def http_post(url: str, body: Dict[str, Any]) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=3.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ensure_api_key_in_memory() -> bool:
    """Read API key from env, or ask locally via a masked dialog (kept strictly in memory)."""
    if os.environ.get("ICODE_DIVE_LIVE_API_KEY", "").strip():
        return True
    prompt_root = tk.Tk()
    prompt_root.withdraw()
    prompt_root.attributes("-topmost", True)
    try:
        key = simpledialog.askstring(
            "Live Pilot Phase 0C · 临时凭证",
            "请输入 Qwen Live API Key（仅存当前进程内存，不写磁盘/日志）：",
            show="*",
            parent=prompt_root,
        )
    finally:
        prompt_root.destroy()
    if not key or not key.strip():
        return False
    os.environ["ICODE_DIVE_LIVE_API_KEY"] = key.strip()
    return True


def _local_button(ui, action, run_bg, log, focus=None):
    """Capture the displayed task on the Tk thread before any focus change."""
    host = ui.host

    def trigger():
        tid = ui._current_task_id
        req = ui._current_request_id if action in ("allow", "deny") else None
        if action != "estop" and not tid:
            return
        if action in ("allow", "deny") and not req:
            return
        if focus:
            focus("")

        def execute():
            if focus:
                time.sleep(0.12)
            if action == "estop":
                # Stop whichever task is actually running, even if Tk is one poll behind.
                result = host.local_emergency_stop("local_ui_button")
                actual = result.get("task_id")
            else:
                actual = tid
                if action == "resume":
                    result = host.local_resume_task(tid)
                elif action == "cancel":
                    result = host.desktop_cancel(tid, reason="local_ui_cancelled")
                elif action in ("allow", "deny"):
                    result = host.local_resolve_approval(req, allow=action == "allow", task_id=tid)
                else:
                    raise ValueError(action)
            status = host.desktop_get_status(actual) if actual else {}
            record = {"task_id": actual, "request_id": req,
                      "revision": result.get("revision", result.get("current_revision", status.get("revision"))),
                      "state": result.get("state", status.get("state")),
                      "pause_reason": result.get("pause_reason", status.get("pause_reason"))}
            for key in ("ok", "blocked", "error", "reason", "backend_shutdown_confirmed"):
                if key in result:
                    record[key] = result[key]
            log("LOCAL " + action, record)
            ui._set_feedback(f"{action} · {actual or '-'} · {result.get('error') or result.get('reason') or record['state']}")
        run_bg(execute)
    return trigger


def main() -> None:
    if not _ensure_api_key_in_memory():
        sys.stderr.write("CANCELLED: ICODE_DIVE_LIVE_API_KEY was not provided.\n")
        sys.exit(2)

    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    ui_events = LOG_PATH.parent / "phase0c_ui_events.jsonl"
    log_lock = threading.Lock()

    def _write_log_record(tag: str, payload: Any) -> Dict[str, Any]:
        rec = {"ts": time.strftime("%H:%M:%S"), "epoch": round(time.time(), 3), "tag": tag, "payload": payload}
        with log_lock:
            with LOG_PATH.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    _write_log_record("DEMO session_start", {"data_dir": str(DATA_DIR), "pilot_port": PILOT_PORT})

    # 1. Start PilotTest target window on the left side
    pilot_proc = subprocess.Popen(
        [sys.executable, str(PILOT_SCRIPT), str(PILOT_PORT), str(ui_events)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PILOT_PORT}/health", timeout=1.0):
                break
        except Exception:
            time.sleep(0.15)
    else:
        pilot_proc.kill()
        raise RuntimeError("PilotTest window failed to start")

    http_post(
        f"http://127.0.0.1:{PILOT_PORT}/reset",
        {"trial_id": "phase0c_demo", "mode": "draft_list", "seed": 201},
    )

    # 2. Start local fast Grounder (~50 ms WinRT OCR + optional local Ollama VLM fallback)
    grounder_srv = LocalGroundingServer(
        grounder=LocalFastGrounder(
            vlm_fallback_url="http://127.0.0.1:11434/v1",
            vlm_fallback_model="qwen3-vl:4b",
        )
    )
    grounding_url = grounder_srv.start(warmup=True)
    _write_log_record("DEMO local_grounder_ready", {"grounding_url": grounding_url, "mode": "prefer"})

    # 3. Start single-instance LivePilotHost + IPC + Double-Esc listener
    guard = SingleInstanceGuard(profile_name="phase0c_demo")
    guard.acquire()

    observer = Win32PilotWindowObserver(pilot_base_url=f"http://127.0.0.1:{PILOT_PORT}")
    backend = ICodeDiveSidecarBackend(
        data_dir=DATA_DIR,
        provider="qwen",
        model="qwen3.8-omni-flash-realtime",
        region="cn-beijing",
        workspace_id="ws-bt8at3lsh0uddix2",
        bridge="windows",
        enable_mock_provider=False,
        grounding_mode="prefer",
        grounding_url=grounding_url,
        grounding_model="local-fast-grounder",
    )
    host = LivePilotHost(backend=backend, observer=observer)
    ipc = HostIPCServer(host=host, descriptor_path=RUNTIME_DESC)
    ipc.start()

    def _on_double_esc(reason: str) -> None:
        res = host.local_emergency_stop(reason)
        _write_log_record("DOUBLE_ESC estop", res)

    esc = DoubleEscEmergencyListener(on_emergency_stop=_on_double_esc)
    esc.start()

    dsh_mcp = ThinMCPClient(RUNTIME_DESC, "dsh")
    codex_mcp = ThinMCPClient(RUNTIME_DESC, "codex")

    # 3. Launch MinimalApprovalWindow with integrated Phase 0C interactive DSH/Codex demo buttons
    ui = MinimalApprovalWindow(host=host, poll_ms=150)
    ui.root.geometry("540x520+1120+80")

    demo_frame = tk.LabelFrame(
        ui.root,
        text="Phase 0C 外部 MCP 联调操作台（经真实 stdio MCP 子进程）",
        fg="#CBD5E1",
        bg="#0F172A",
        font=("Microsoft YaHei UI", 9, "bold"),
        padx=10,
        pady=8,
    )
    demo_frame.pack(fill="x", padx=16, pady=(0, 12))

    demo_state: Dict[str, Any] = {"task_id": None, "req_seq": 0}

    def _append_log(tag: str, payload: Any) -> None:
        rec = _write_log_record(tag, payload)
        ui.root.after(0, lambda r=rec, t=tag, p=payload: ui.feedback_lbl.config(text=f"[{r['ts']}] {t}: {json.dumps(p, ensure_ascii=False)[:95]}"))

    def _run_bg(fn: Any) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _cmd_start_dsh() -> None:
        # Hand Windows foreground focus to PilotTest synchronously while Live Pilot holds foreground
        observer.focus_window("")
        def _do() -> None:
            http_post(f"http://127.0.0.1:{PILOT_PORT}/reset", {"trial_id": "phase0c_demo", "mode": "draft_list", "seed": 201})
            observer.focus_window("")
            time.sleep(0.25)
            demo_state["req_seq"] += 1
            res = dsh_mcp.call_tool(
                "desktop_start_task",
                {
                    "request_id": f"dsh_demo_{demo_state['req_seq']}",
                    "goal": "先点击「刷新列表」按钮，等列表随机重排后，点击选中「草稿 B」，然后点击「打开预览」按钮，完成后调用 done。",
                    "allowed_apps": ["python.exe", "PilotTest.exe"],
                    "policy": "review",
                    "goal_spec": {"mode": "draft_list", "selected": "草稿 B", "preview_open": True, "require_refresh": True},
                },
            )
            if res.get("task_id"):
                demo_state["task_id"] = res["task_id"]
            _append_log("DSH start_task", res)
        _run_bg(_do)

    def _cmd_update_dsh() -> None:
        observer.focus_window("")
        def _do() -> None:
            tid = demo_state.get("task_id")
            if not tid:
                _append_log("DSH update", {"error": "请先点击 1. 发起任务"})
                return
            st = dsh_mcp.call_tool("desktop_get_status", {"task_id": tid})
            rev = st.get("revision", 1)
            observer.focus_window("")
            time.sleep(0.15)
            res = dsh_mcp.call_tool(
                "desktop_update_task",
                {
                    "task_id": tid,
                    "expected_revision": rev,
                    "goal": "改口：只选中当前列表中的「草稿 C」，不要打开预览，完成后调用 done。",
                    "constraints": ["禁止打开预览"],
                    "goal_spec": {"mode": "draft_list", "selected": "草稿 C", "preview_open": False, "require_refresh": False},
                },
            )
            _append_log("DSH update_task", res)
        _run_bg(_do)

    def _cmd_test_busy_and_resume_guard() -> None:
        def _do() -> None:
            busy_res = codex_mcp.call_tool(
                "desktop_start_task",
                {
                    "request_id": f"codex_probe_{int(time.time())}",
                    "goal": "尝试抢占桌面",
                    "allowed_apps": ["python.exe"],
                    "policy": "review",
                },
            )
            _append_log("Codex 抢占测试", busy_res)
            tid = demo_state.get("task_id")
            if tid:
                st = dsh_mcp.call_tool("desktop_get_status", {"task_id": tid})
                if st.get("state") == "paused":
                    r_try = dsh_mcp.call_tool(
                        "desktop_resume_task",
                        {"task_id": tid, "expected_revision": st["revision"]},
                    )
                    _append_log("DSH 外部恢复测试", r_try)
        _run_bg(_do)

    def _cmd_get_result() -> None:
        def _do() -> None:
            tid = demo_state.get("task_id")
            if not tid:
                _append_log("DSH get_result", {"error": "暂无任务"})
                return
            res = dsh_mcp.call_tool("desktop_get_result", {"task_id": tid})
            _append_log("DSH get_result", {
                "state": res.get("state"),
                "goal_achieved": (res.get("evidence") or {}).get("goal_achieved"),
                "comm": (res.get("evidence") or {}).get("communication_integrity"),
                "unfinished": res.get("unfinished"),
                "selected": ((res.get("evidence") or {}).get("window_snapshot") or {}).get("state", {}).get("selected"),
                "preview": ((res.get("evidence") or {}).get("window_snapshot") or {}).get("state", {}).get("preview_open"),
            })
        _run_bg(_do)

    def button(action: str, restore_focus: bool = False):
        return _local_button(ui, action, _run_bg, _write_log_record,
                             observer.focus_window if restore_focus else None)

    ui.btn_allow.config(text="允许执行 (F9)", command=button("allow", True))
    ui.btn_deny.config(command=button("deny"))
    ui.btn_cancel.config(command=button("cancel"))
    ui.btn_estop.config(command=button("estop"))
    ui.btn_local_resume.config(command=button("resume", True))

    # Global F9 hotkey for zero-focus-switch local approval (local host process only!)
    f9_stop = threading.Event()

    def _f9_loop() -> None:
        user32 = getattr(ctypes, "windll", None)
        u32 = user32.user32 if user32 else None
        if u32 is None:
            return
        prev_down = False
        while not f9_stop.is_set():
            down = bool(u32.GetAsyncKeyState(0x78) & 0x8000)  # VK_F9
            if down and not prev_down and ui._current_request_id:
                req_id = ui._current_request_id
                tid = ui._current_task_id
                res = host.local_resolve_approval(req_id, allow=True, task_id=tid)
                g_ms = grounder_srv.grounder.stats().get("last_ms")
                ui._set_feedback(f"F9 已放行 ({res.get('reason') or res.get('state')}) | 本地定位={g_ms}ms")
                _write_log_record("LOCAL allow_f9", {"task_id": tid, "request_id": req_id, "res": res})
            prev_down = down
            f9_stop.wait(0.02)

    threading.Thread(target=_f9_loop, daemon=True).start()

    b_row1 = tk.Frame(demo_frame, bg="#0F172A")
    b_row1.pack(fill="x", pady=(0, 6))
    tk.Button(b_row1, text="1. DSH 发起任务 (review)", command=_cmd_start_dsh, bg="#0284C7", fg="#FFFFFF", font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=5, bd=0).pack(side="left", padx=(0, 8))
    tk.Button(b_row1, text="2. DSH 中途改口 (选草稿C)", command=_cmd_update_dsh, bg="#7C3AED", fg="#FFFFFF", font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=5, bd=0).pack(side="left")

    b_row2 = tk.Frame(demo_frame, bg="#0F172A")
    b_row2.pack(fill="x")
    tk.Button(b_row2, text="3. 测 Codex 抢占 / 急停后拒恢复", command=_cmd_test_busy_and_resume_guard, bg="#334155", fg="#FFFFFF", font=("Microsoft YaHei UI", 9), padx=10, pady=5, bd=0).pack(side="left", padx=(0, 8))
    tk.Button(b_row2, text="4. DSH 取证据结果", command=_cmd_get_result, bg="#0D9488", fg="#FFFFFF", font=("Microsoft YaHei UI", 9, "bold"), padx=10, pady=5, bd=0).pack(side="left")

    try:
        ui.run()
    finally:
        # Persist non-secret sidecar event summary for Phase 0C report
        ev_summary = [
            {
                "type": e.get("type"),
                "sessionId": e.get("sessionId"),
                "state": e.get("state"),
                "name": e.get("name"),
                "callId": e.get("callId"),
                "requestId": e.get("requestId"),
                "status": e.get("status"),
                "ok": e.get("ok"),
                "error": e.get("error"),
                "message": e.get("message"),
                "reason": e.get("reason"),
            }
            for e in backend.observed_events
        ]
        _write_log_record("DEMO sidecar_events_summary", {"count": len(ev_summary), "dropped_stale": backend.dropped_stale_events, "events": ev_summary})
        _write_log_record(
            "DEMO local_grounder_summary",
            {"stats": grounder_srv.grounder.stats(), "calls": grounder_srv.recent_calls},
        )
        f9_stop.set()
        esc.stop()
        active = ui._snapshot_ui_state().get("task_id")
        if active:
            try:
                host.desktop_cancel(active, reason="demo_window_closed")
            except Exception as exc:
                _write_log_record("DEMO cancel_failed", {"task_id": active, "error": type(exc).__name__})
        dsh_mcp.close()
        codex_mcp.close()
        ipc.stop()
        grounder_srv.stop()
        guard.release()
        try:
            http_post(f"http://127.0.0.1:{PILOT_PORT}/quit", {})
        except Exception:
            pass
        try:
            pilot_proc.wait(timeout=2.0)
        except Exception:
            pilot_proc.kill()


if __name__ == "__main__":
    main()
