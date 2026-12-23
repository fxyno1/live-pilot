"""
Phase 0C Minimal Local Approval & Control Window (tkinter, zero external deps):
- Owned exclusively by the single-instance LivePilotHost process
- Polls host pending approvals and local-only pause states
- Displays: task source (DSH / MCP / local), target window, action & parameter summary
- Provides local-only controls: Allow / Deny / Terminate Task + Local Resume (after Esc×2 or User Takeover)
"""

from __future__ import annotations

import json
import tkinter as tk
from typing import Any, Dict, Optional

from ..host import LivePilotHost


class MinimalApprovalWindow:
    """Minimal topmost local approval & safety control window for Phase 0C."""

    def __init__(self, host: LivePilotHost, poll_ms: int = 120) -> None:
        self.host = host
        self.poll_ms = poll_ms
        self._current_request_id: Optional[str] = None
        self._current_task_id: Optional[str] = None

        self.root = tk.Tk()
        self.root.title("Live Pilot · 本地审批与急停控制")
        self.root.geometry("460x310+1120+90")
        self.root.configure(bg="#0F172A")
        self.root.attributes("-topmost", True)
        self.root.resizable(False, False)

        # Header
        self.header_lbl = tk.Label(
            self.root,
            text="Live Pilot 宿主运行中（双击 Esc 急停）",
            fg="#38BDF8",
            bg="#0F172A",
            font=("Microsoft YaHei UI", 11, "bold"),
            anchor="w",
        )
        self.header_lbl.pack(fill="x", padx=16, pady=(12, 6))

        # Status & Approval detail box
        self.detail_box = tk.Text(
            self.root,
            height=9,
            bg="#1E293B",
            fg="#F8FAFC",
            font=("Microsoft YaHei UI", 10),
            bd=0,
            padx=10,
            pady=8,
            state="disabled",
            wrap="word",
        )
        self.detail_box.pack(fill="both", expand=True, padx=16, pady=6)

        # Action buttons row
        row1 = tk.Frame(self.root, bg="#0F172A")
        row1.pack(fill="x", padx=16, pady=(6, 6))

        self.btn_allow = tk.Button(
            row1,
            text="允许执行",
            command=self._on_allow,
            bg="#10B981",
            fg="#FFFFFF",
            font=("Microsoft YaHei UI", 10, "bold"),
            padx=14,
            pady=6,
            bd=0,
            state="disabled",
        )
        self.btn_allow.pack(side="left", padx=(0, 8))

        self.btn_deny = tk.Button(
            row1,
            text="拒绝动作",
            command=self._on_deny,
            bg="#F59E0B",
            fg="#0F172A",
            font=("Microsoft YaHei UI", 10, "bold"),
            padx=14,
            pady=6,
            bd=0,
            state="disabled",
        )
        self.btn_deny.pack(side="left", padx=(0, 8))

        self.btn_cancel = tk.Button(
            row1,
            text="终止任务",
            command=self._on_cancel_task,
            bg="#EF4444",
            fg="#FFFFFF",
            font=("Microsoft YaHei UI", 10, "bold"),
            padx=14,
            pady=6,
            bd=0,
            state="disabled",
        )
        self.btn_cancel.pack(side="left")

        # Local safety override row (Resume after E-Stop / Emergency Stop / Reset Fault)
        row2 = tk.Frame(self.root, bg="#0F172A")
        row2.pack(fill="x", padx=16, pady=(0, 12))

        self.btn_estop = tk.Button(
            row2,
            text="立即急停",
            command=self._on_estop,
            bg="#991B1B",
            fg="#FFFFFF",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=12,
            pady=5,
            bd=0,
        )
        self.btn_estop.pack(side="left", padx=(0, 8))

        self.btn_local_resume = tk.Button(
            row2,
            text="本地确认恢复",
            command=self._on_local_resume,
            bg="#2563EB",
            fg="#FFFFFF",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=12,
            pady=5,
            bd=0,
            state="disabled",
        )
        self.btn_local_resume.pack(side="left", padx=(0, 8))

        self.btn_reset_fault = tk.Button(
            row2,
            text="故障复位",
            command=self._on_reset_fault,
            bg="#475569",
            fg="#FFFFFF",
            font=("Microsoft YaHei UI", 9, "bold"),
            padx=12,
            pady=5,
            bd=0,
            state="disabled",
        )
        self.btn_reset_fault.pack(side="left")

        self.feedback_lbl = tk.Label(
            self.root,
            text="就绪",
            fg="#94A3B8",
            bg="#0F172A",
            font=("Microsoft YaHei UI", 9),
            anchor="w",
        )
        self.feedback_lbl.pack(fill="x", padx=16, pady=(0, 8))

        self.root.after(self.poll_ms, self._poll_host)

    def _set_detail(self, text: str) -> None:
        self.detail_box.config(state="normal")
        self.detail_box.delete("1.0", "end")
        self.detail_box.insert("1.0", text)
        self.detail_box.config(state="disabled")

    def _snapshot_ui_state(self) -> Dict[str, Any]:
        with self.host._lock:
            tid = self.host._active_task_id
            faulted = self.host._faulted_reason
            if tid is None:
                return {"active": False, "faulted": faulted}
            st = self.host.desktop_get_status(tid)
            task = self.host._tasks[tid]
            return {
                "active": True,
                "faulted": faulted,
                "task_id": tid,
                "source": task.source,
                "goal": task.goal,
                "status": st,
            }

    def _poll_host(self) -> None:
        info = self._snapshot_ui_state()
        if not info["active"]:
            self._current_task_id = None
            self._current_request_id = None
            self.btn_allow.config(state="disabled")
            self.btn_deny.config(state="disabled")
            self.btn_cancel.config(state="disabled")
            self.btn_local_resume.config(state="disabled")
            if info["faulted"]:
                self.header_lbl.config(text="宿主处于故障保护态（桌面已锁定）", fg="#F87171")
                self._set_detail(f"故障原因：{info['faulted']}\n确认旧后端已退出后点击「故障复位」。")
                self.btn_reset_fault.config(state="normal")
            else:
                self.header_lbl.config(text="Live Pilot 宿主待命（双击 Esc 急停）", fg="#38BDF8")
                self._set_detail("当前无活跃任务。\n等待外部 MCP Agent（DSH / Codex）委托任务…")
                self.btn_reset_fault.config(state="disabled")
        else:
            st = info["status"]
            tid = info["task_id"]
            self._current_task_id = tid
            state = st["state"]
            pending = st.get("pending_approvals") or []
            self.btn_cancel.config(state="normal")
            self.btn_reset_fault.config(state="normal" if info["faulted"] else "disabled")

            if pending:
                apr = pending[0]
                self._current_request_id = apr["request_id"]
                self.header_lbl.config(text="等待本地用户审批！", fg="#FBBF24")
                self.btn_allow.config(state="normal")
                self.btn_deny.config(state="normal")
                self.btn_local_resume.config(state="disabled")
                self._set_detail(
                    f"任务来源：{apr.get('source')}\n"
                    f"任务编号：{tid} (rev {apr.get('revision')})\n"
                    f"目标窗口：{apr.get('window_id')}\n"
                    f"待执行动作：{apr.get('action')}\n"
                    f"动作参数：{json.dumps(apr.get('target'), ensure_ascii=False)}"
                )
            else:
                self._current_request_id = None
                self.btn_allow.config(state="disabled")
                self.btn_deny.config(state="disabled")
                if state == "paused":
                    self.header_lbl.config(text=f"任务已暂停 ({st.get('pause_reason')})", fg="#FBBF24")
                    self.btn_local_resume.config(state="normal")
                else:
                    self.header_lbl.config(text=f"任务执行中：{state} (rev {st.get('revision')})", fg="#34D399")
                    self.btn_local_resume.config(state="disabled")
                self._set_detail(
                    f"任务来源：{info['source']}\n"
                    f"任务编号：{tid} (rev {st.get('revision')})\n"
                    f"当前目标：{info['goal']}\n"
                    f"最新检查：{json.dumps(st.get('last_check'), ensure_ascii=False)}"
                )

        self.root.after(self.poll_ms, self._poll_host)

    def _set_feedback(self, msg: str) -> None:
        try:
            self.root.after(0, lambda m=msg: self.feedback_lbl.config(text=m))
        except Exception:
            pass

    def _on_allow(self) -> None:
        if self._current_request_id:
            self._set_feedback("已放行，本地高速定位并执行中…")
            res = self.host.local_resolve_approval(
                self._current_request_id, allow=True, task_id=self._current_task_id
            )
            self._set_feedback(f"允许结果: {res.get('reason') or res.get('state') or res}")

    def _on_deny(self) -> None:
        if self._current_request_id:
            res = self.host.local_resolve_approval(
                self._current_request_id, allow=False, task_id=self._current_task_id
            )
            self._set_feedback(f"拒绝结果: {res.get('state') or res}")

    def _on_cancel_task(self) -> None:
        if self._current_task_id:
            res = self.host.desktop_cancel(self._current_task_id, reason="local_ui_cancelled")
            self._set_feedback(f"终止结果: {res.get('state')} (shutdown={res.get('backend_shutdown_confirmed')})")

    def _on_estop(self) -> None:
        res = self.host.local_emergency_stop("local_ui_button")
        self._set_feedback(f"已急停: {res.get('pause_reason')} (外部 MCP 无法代恢复)")

    def _on_local_resume(self) -> None:
        if self._current_task_id:
            res = self.host.local_resume_task(self._current_task_id)
            self._set_feedback(f"本地恢复结果: {res.get('state') or res}")

    def _on_reset_fault(self) -> None:
        res = self.host.local_reset_fault()
        self._set_feedback(f"故障复位: {res}")

    def run(self) -> None:
        self.root.mainloop()
