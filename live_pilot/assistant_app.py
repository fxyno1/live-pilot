"""Live Pilot v0.3 desktop assistant: unified task controller, Skydive pointer, physical yield & real app handoff."""
from __future__ import annotations

import io
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import wave
from pathlib import Path
from tkinter import messagebox, ttk

from PIL import Image, ImageDraw, ImageTk

from .app_handoff import WindowInfo, classify_app
from .assistant_local import (
    Action,
    AppContext,
    Cancelled,
    Gate,
    LocalModel,
    SENSITIVITY,
    Speech,
    check,
    explicit_switch_plan,
    instruction,
    validate_plan_for_target,
)
from .assistant_windows import BackgroundWindowActions, Target, windows
from .doc_actions import DocumentContent, ExplorerItem, parse_choice_index
from .explorer_uia import ExplorerUiaWorker
from .grounding import LocalFastGrounder
from .input_monitor import PhysicalInputMonitor, PointerStateTracker, SystemCursorVisibilityGuard
from .observers.pure_visual_pilot import PureVisualPilotObserver, get_window_pid
from .phase1c2_controller import NamedDesktopMutex
from .pilot_pointer import PilotOverlay, PilotPreviewPanel
from .safety import DoubleEscEmergencyListener
from .task_controller import UnifiedInputSubmitter, UnifiedTaskController

BG, INK, TEAL, QUIET = "#eff3f5", "#142e35", "#086858", "#50646c"
FONT = "Microsoft YaHei UI"


def spawn(fn, *args):
    thread = threading.Thread(target=fn, args=args, daemon=True)
    thread.start()
    return thread


def button(parent, label, fn, bg="white", fg=INK, **kw):
    return tk.Button(parent, text=label, command=fn, font=(FONT, 9, "bold"), bg=bg, fg=fg,
                     activebackground="#cce9e3", activeforeground=INK, relief="flat", bd=0,
                     cursor="hand2", padx=12, pady=6, **kw)


class Draft:
    """Replace only our last insertion when no subsequent edit has changed the document."""
    def __init__(self, widget):
        self.text = widget
        self.snapshot = None
        self.start = self.end = None

    def content(self):
        return self.text.get("1.0", "end-1c")

    def begin(self, replace):
        if replace and self.snapshot is not None:
            if self.content() != self.snapshot:
                raise ValueError("便笺已手动编辑，保留原文。请用“输入”追加内容")
            self.text.delete(self.start, self.end)
        self.start = self.text.index("end-1c")
        self.end = self.start
        self.snapshot = self.content()

    def append(self, chunk):
        if self.snapshot != self.content():
            raise ValueError("检测到手动编辑，自动输入已停")
        self.text.insert("end-1c", chunk)
        self.end = self.text.index("end-1c")
        self.text.see("end")
        self.snapshot = self.content()


class App:
    def __init__(self, root):
        self.root = root
        self.gate = Gate()
        self.q = queue.SimpleQueue()
        self.model = LocalModel()
        self.ocr = LocalFastGrounder()
        self.uia = ExplorerUiaWorker()
        self.voice = None
        self.voice_lock = threading.Lock()
        self.listener = DoubleEscEmergencyListener(self.freeze)
        self.pointer_tracker = PointerStateTracker()
        self.cursor_guard = SystemCursorVisibilityGuard(allow_hide=False)
        self.input_monitor = PhysicalInputMonitor(
            on_user_activity=self._on_physical_user_activity,
            pointer_tracker=self.pointer_tracker,
            idle_threshold_ms=600.0,
            install_hooks=True,
        )
        self.submitter = UnifiedInputSubmitter(
            gate=self.gate,
            input_monitor=self.input_monitor,
            pointer_tracker=self.pointer_tracker,
            cursor_guard=self.cursor_guard,
        )
        self.controller = UnifiedTaskController(
            gate=self.gate,
            grounder=self.ocr,
            model=self.model,
            uia=self.uia,
            listener=self.listener,
            input_monitor=self.input_monitor,
            pointer_tracker=self.pointer_tracker,
            submitter=self.submitter,
            ask_confirm=self.approve,
            ask_desktop_auth=self.authorize_desktop_input,
            on_pointer=self._handle_pointer,
            on_document_opened=self._display_document,
            on_ambiguous=self._on_ambiguous_cb,
            on_folder_changed=self._on_folder_changed,
            on_target_rebound=self._on_target_rebound,
            on_status=lambda s: self.post(self.status, s),
            on_draft_ready=self._display_draft,
        )
        self.mic = None
        self.mic_mode = "轻声"
        self.demo_stop = None
        self.target = None
        self.auth_root = ""
        self.pending_choices = None  # (choices_tuple, mode, auth_root)
        self.pending_choice_kind = ""  # "explorer" | "window"
        self.pending_followups = []  # remaining steps after disambiguation
        self.last_opened_doc: DocumentContent | None = None
        self._active_confirm_title = ""
        self.overlay_enabled = tk.BooleanVar(value=True)
        self.overlay = PilotOverlay(
            self.root,
            on_planned_move=self.pointer_tracker.record_pilot_planned,
        )
        self.preview_stop = threading.Event()
        self.preview_thread = None
        self.closing = False
        self.last_request = ""
        self.popup = None
        self._last_yield_notice_ms = 0.0
        self.build()
        self.refresh(auto_bind_last=True)
        self.listener.start()
        self.input_monitor.start()
        self.root.after(12, self.pump)
        self.root.after(200, self._poll_foreground_history)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        spawn(self.warmup)

    def build(self):
        r = self.root
        r.title("Live Pilot v0.3   ·   Skydive 桌面协作助手")
        r.configure(bg=BG)
        scale = min(r.winfo_fpixels("1i") / 96, 2)
        w = min(int(1020 * scale), r.winfo_screenwidth() - 60)
        h = min(int(740 * scale), r.winfo_screenheight() - 100)
        r.geometry(f"{w}x{h}")
        r.minsize(780, 580)
        pad = int(16 * scale)

        header = tk.Frame(r, bg=INK, padx=pad, pady=10)
        header.pack(fill="x")
        tk.Label(header, text="Live Pilot", font=("Segoe UI", 18, "bold"), fg="white", bg=INK).pack(side="left")
        tk.Label(header, text="  /  v0.3    独立指针  ·  自然协作  ·  用户优先让路", font=(FONT, 10), fg="#9fd5c8", bg=INK).pack(side="left")
        self.health = tk.Label(header, text="正在加载本地模型…", font=(FONT, 9), bg=INK, fg="#d1ebe5")
        self.health.pack(side="right")

        body = tk.Frame(r, bg=BG, padx=pad, pady=10)
        body.pack(fill="both", expand=True)

        # Target window selection row
        line = tk.Frame(body, bg=BG)
        line.pack(fill="x")
        tk.Label(line, text="当前对象", bg=BG, fg=QUIET, font=(FONT, 9)).pack(side="left", padx=(0, 8))
        self.combo = ttk.Combobox(line, state="readonly", font=(FONT, 9))
        self.combo.pack(side="left", fill="x", expand=True)
        self.combo.bind("<<ComboboxSelected>>", lambda _: self.choose(is_manual=True))
        button(line, "刷新", lambda: self.refresh(auto_bind_last=False)).pack(side="left", padx=(6, 0))
        self.demo_btn = button(line, "体验演示", self.demo, "#d7ebe6", TEAL)
        self.demo_btn.pack(side="left", padx=(6, 0))
        self.rehearsal_btn = button(line, "一键演练", self.run_rehearsal, "#e0e7ff", "#1e3a8a")
        self.rehearsal_btn.pack(side="left", padx=(6, 0))
        tk.Checkbutton(
            line, text="桌面指针", variable=self.overlay_enabled,
            command=self._on_overlay_toggle, bg=BG, fg=QUIET, font=(FONT, 9), activebackground=BG,
        ).pack(side="left", padx=(8, 0))

        # Voice / status bar
        bar = tk.Frame(body, bg=BG)
        bar.pack(fill="x", pady=(10, 4))
        self.mic_btn = button(bar, "开启麦克风", self.toggle_mic, TEAL, "white")
        self.mic_btn.pack(side="left")
        self.state = tk.Label(bar, text="就绪  ·  可直接说或打字", font=(FONT, 10, "bold"), fg=TEAL, bg=BG)
        self.stop_btn = button(bar, "停止  Esc × 2", lambda: self.freeze("button"), "#ffe2da", "#922d20")
        self.stop_btn.pack(side="right")
        self.auth_badge = tk.Label(bar, text="独立输入：未授权（仅指路/UIA）", font=(FONT, 8, "bold"), bg="#e2e8f0", fg="#334155", padx=8, pady=4)
        self.auth_badge.pack(side="right", padx=(0, 8))
        self.state.pack(side="left", padx=10)

        levels = tk.Frame(body, bg=BG)
        levels.pack(fill="x", pady=(2, 4))
        tk.Label(levels, text="麦克风灵敏度", bg=BG, fg=QUIET, font=(FONT, 9)).pack(side="left")
        modes = ttk.Combobox(levels, state="readonly", values=list(SENSITIVITY), width=6, font=(FONT, 9))
        modes.set(self.mic_mode)
        modes.pack(side="left", padx=(8, 12))
        modes.bind("<<ComboboxSelected>>", lambda e: self.set_mode(modes.get()))
        self.meter = ttk.Progressbar(levels, maximum=100, length=100)
        self.meter.pack(side="left")
        tk.Label(
            levels, text="动鼠标或打字自动让路 · 开口即停 · 问「在哪」只指路，说「点一下」才执行",
            bg=BG, fg=QUIET, font=(FONT, 9),
        ).pack(side="left", padx=(12, 0))
        self.root.after(100, self.update_meter)

        self.heard = tk.Label(
            body, text="示例：「打开项目说明，找到预算那一段，帮我指一下」「预算在哪」「点一下提交」「等一下，换成周报」",
            fg=QUIET, bg=BG, font=(FONT, 9), anchor="w", justify="left",
        )
        self.heard.pack(fill="x", pady=(4, 6))
        self.heard.bind("<Configure>", lambda e: self.heard.configure(wraplength=max(300, e.width - 4)))

        # Inline disambiguation choice bar
        self.choice_bar = tk.Frame(body, bg="#fef3c7", padx=10, pady=6, highlightthickness=1, highlightbackground="#f59e0b")

        # Bottom input bar & log
        bottom = tk.Frame(body, bg=BG)
        bottom.pack(fill="x", side="bottom", pady=(8, 0))
        self.entry = tk.Entry(bottom, font=(FONT, 10), relief="flat", fg=INK, insertbackground=TEAL)
        self.entry.pack(side="left", expand=True, fill="both", ipadx=8)
        self.entry.bind("<Return>", lambda _: self.submit())
        button(bottom, "执行指令", self.submit, TEAL, "white").pack(side="left", padx=(8, 0))

        self.hint = tk.Label(
            body, text="默认关闭麦克风与外部输入。Pilot 绝不移动/点击/滚动系统鼠标。双击 Esc 随时急停。",
            bg=BG, fg=QUIET, font=(FONT, 9), anchor="w",
        )
        self.hint.pack(fill="x", side="bottom", pady=(5, 0))

        self.history = tk.Text(
            body, height=4, font=(FONT, 9), bg=BG, fg=QUIET, relief="flat",
            wrap="word", state="disabled", highlightthickness=0,
        )
        self.history.pack(fill="x", side="bottom", pady=(6, 0))

        # Main split area
        split = tk.PanedWindow(body, orient="horizontal", sashwidth=6, bg=BG, relief="flat")
        split.pack(fill="both", expand=True, pady=(4, 0))

        self.preview_panel = PilotPreviewPanel(split)
        split.add(self.preview_panel, minsize=280, width=int(w * 0.50))

        self.tabs = ttk.Notebook(split)
        split.add(self.tabs, minsize=280)

        # Tab 1: Draft notepad
        paper = tk.Frame(self.tabs, bg="white", padx=12, pady=10)
        self.label = tk.Label(paper, text="临时便笺", font=(FONT, 9, "bold"), fg=TEAL, bg="white", anchor="w")
        self.label.pack(fill="x", pady=(0, 4))
        self.pad = tk.Text(
            paper, font=(FONT, 11), fg=INK, bg="white", relief="flat", wrap="char",
            spacing2=4, spacing3=3, undo=True, highlightthickness=0, height=5,
        )
        self.pad.pack(fill="both", expand=True)
        self.draft = Draft(self.pad)
        self.tabs.add(paper, text="临时便笺")

        # Tab 2: Built-in safe read-only viewer
        viewer_frame = tk.Frame(self.tabs, bg="white", padx=12, pady=10)
        vtop = tk.Frame(viewer_frame, bg="white")
        vtop.pack(fill="x", pady=(0, 6))
        self.doc_title = tk.Label(vtop, text="尚未打开文档", font=(FONT, 10, "bold"), fg=INK, bg="white", anchor="w")
        self.doc_title.pack(side="left", fill="x", expand=True)
        self.ext_open_btn = button(vtop, "在系统默认应用中打开", self._open_in_external_app, "#e2e8f0", INK)
        self.ext_open_btn.configure(state="disabled")
        self.ext_open_btn.pack(side="right")

        self.doc_meta = tk.Label(
            viewer_frame, text="助手内只读打开（未抢焦点、未修改原文件）",
            font=(FONT, 8), fg=TEAL, bg="#f0fdfa", anchor="w", justify="left", padx=6, pady=4,
        )
        self.doc_meta.pack(fill="x", pady=(0, 6))
        self.doc_meta.bind("<Configure>", lambda e: self.doc_meta.configure(wraplength=max(180, e.width - 14)))

        doc_scroll = tk.Scrollbar(viewer_frame)
        doc_scroll.pack(side="right", fill="y")
        self.doc_text = tk.Text(
            viewer_frame, font=(FONT, 10), fg=INK, bg="#fcfdfd", relief="flat",
            wrap="char", state="disabled", yscrollcommand=doc_scroll.set, spacing2=3, spacing3=3,
        )
        self.doc_text.pack(fill="both", expand=True)
        doc_scroll.config(command=self.doc_text.yview)
        self.tabs.add(viewer_frame, text="文档查看器")

        # Tab 3: Chat / message draft preview (never overwrites scratchpad, never auto-sends)
        draft_frame = tk.Frame(self.tabs, bg="white", padx=12, pady=10)
        self.draft_target_label = tk.Label(draft_frame, text="消息草稿（未发送）", font=(FONT, 10, "bold"), fg=INK, bg="white", anchor="w")
        self.draft_target_label.pack(fill="x", pady=(0, 4))
        self.draft_status_label = tk.Label(
            draft_frame, text="当目标应用不支持后台安全填入或输入框已有内容时，草稿会保留在此处供预览和手动复制。",
            font=(FONT, 8), fg=TEAL, bg="#f0fdfa", anchor="w", justify="left", padx=6, pady=4,
        )
        self.draft_status_label.pack(fill="x", pady=(0, 6))
        self.draft_status_label.bind("<Configure>", lambda e: self.draft_status_label.configure(wraplength=max(180, e.width - 14)))
        draft_scroll = tk.Scrollbar(draft_frame)
        draft_scroll.pack(side="right", fill="y")
        self.draft_preview_text = tk.Text(
            draft_frame, font=(FONT, 10), fg=INK, bg="#fcfdfd", relief="flat",
            wrap="char", state="disabled", yscrollcommand=draft_scroll.set, spacing2=3, spacing3=3,
        )
        self.draft_preview_text.pack(fill="both", expand=True)
        draft_scroll.config(command=self.draft_preview_text.yview)
        self.tabs.add(draft_frame, text="消息草稿")

    def _target_from_window_info(self, win: WindowInfo) -> Target:
        cat = win.app_category
        disp = win.display_app_name
        if not cat or not disp:
            cat, disp = classify_app(win.exe_name, win.title, win.cls)
        return Target(
            win.hwnd,
            win.pid,
            win.title,
            win.cls,
            exe_name=win.exe_name,
            app_category=cat,
            display_app_name=disp,
        )

    def _format_target_label(self, t: Target) -> str:
        if t.cls == "CabinetWClass":
            prefix = "[文件夹] "
        elif t.display_app_name:
            prefix = f"[{t.display_app_name}] "
        else:
            prefix = ""
        return f"{prefix}{t.title[:54]}  ·  {t.pid}"

    def _poll_foreground_history(self):
        if self.closing:
            return
        try:
            fg = self.submitter.driver.get_foreground_hwnd()
            if fg and fg not in self.controller.excluded_hwnds and get_window_pid(fg) != os.getpid():
                self.controller.record_foreground_window(fg)
        except Exception:
            pass
        self.root.after(250, self._poll_foreground_history)

    def _on_physical_user_activity(self, category: str):
        self.controller.record_takeover(category)
        now = time.monotonic() * 1000.0
        if self.submitter.in_flight_send or self.overlay._visible:
            self.post(self.overlay.park_yield, "用户操作中，已让路")
            if now - self._last_yield_notice_ms > 1500.0:
                self._last_yield_notice_ms = now
                self.post(self.preview_panel.set_notice, f"检测到用户{category}，Pilot 已让路", "paused_yield")

    def _on_folder_changed(self, new_dir: str):
        self.auth_root = new_dir
        self.controller.auth_root = new_dir

    def _on_target_rebound(self, new_win: WindowInfo, evidence: str):
        new_t = self._target_from_window_info(new_win)
        if new_t.cls != "CabinetWClass" and not getattr(self.controller, "from_explorer_handoff", False):
            self.auth_root = ""
        def _apply():
            self.target = new_t
            self._active_confirm_title = new_t.title
            self.choices = [t for t in getattr(self, "choices", [None])]
            replaced = False
            for i in range(1, len(self.choices)):
                if self.choices[i] is not None and self.choices[i].hwnd == new_t.hwnd:
                    self.choices[i] = new_t
                    replaced = True
                    break
            if not replaced:
                self.choices.append(new_t)
            labels = ["临时便笺  ·  在这里体验"]
            sel_idx = 0
            for idx, t in enumerate(self.choices[1:], start=1):
                labels.append(self._format_target_label(t))
                if t.hwnd == new_t.hwnd:
                    sel_idx = idx
            self.combo.configure(values=labels)
            self.combo.current(sel_idx)
            self._refresh_auth_badge()
            self._start_preview_loop(new_t)
            disp = new_t.display_app_name or new_t.title[:22]
            self.status(f"已绑定窗口：{disp}")
        self.post(_apply)

    def _refresh_auth_badge(self):
        if self.target:
            has_m = self.submitter.is_authorized_for(self.target.hwnd, kind="mouse")
            has_k = self.submitter.is_authorized_for(self.target.hwnd, kind="keyboard")
            if has_m and has_k:
                self.auth_badge.configure(text="已授权：独立指针消息 + 前景键盘（不动系统鼠标）", bg="#dcfce7", fg="#166534")
            elif has_m:
                self.auth_badge.configure(text="已授权：独立指针消息（不动系统鼠标，键盘未授权）", bg="#dcfce7", fg="#166534")
            elif has_k:
                self.auth_badge.configure(text="已授权：前景键盘（不动系统鼠标，指针点击未授权）", bg="#fef3c7", fg="#92400e")
            else:
                self.auth_badge.configure(text="独立输入：未授权（仅指路/UIA）", bg="#e2e8f0", fg="#334155")
        else:
            self.auth_badge.configure(text="独立输入：未授权（仅指路/UIA）", bg="#e2e8f0", fg="#334155")

    def _on_overlay_toggle(self):
        if not self.overlay_enabled.get():
            self.overlay.hide()

    def _clear_choices(self, *, keep_followups: bool = False):
        self.pending_choices = None
        self.pending_choice_kind = ""
        if not keep_followups:
            self.pending_followups = []
        for ch in self.choice_bar.winfo_children():
            ch.destroy()
        self.choice_bar.pack_forget()

    def _show_choices(self, choices, mode: str, auth_root: str):
        self._clear_choices(keep_followups=True)
        self.pending_choices = (choices, mode, auth_root)
        self.pending_choice_kind = "window" if mode == "switch_window" else "explorer"
        header_txt = "找到多个匹配窗口，请点击或说出编号：" if mode == "switch_window" else "找到多个匹配项，请点击或说出编号："
        tk.Label(
            self.choice_bar, text=header_txt,
            bg="#fef3c7", fg="#92400e", font=(FONT, 9, "bold"),
        ).pack(side="left", padx=(0, 8))
        for idx, it in enumerate(choices[:9], start=1):
            if mode == "switch_window":
                lbl = f"{idx}. {it.display_app_name or it.exe_name or ''} {it.title[:26]}".strip()
            else:
                lbl = f"{idx}. {it.display_label}"
            button(
                self.choice_bar,
                lbl,
                lambda i=idx: self._pick_choice(i),
                "#ffffff", INK,
            ).pack(side="left", padx=(0, 5))
        button(self.choice_bar, "取消", self._clear_choices, "#fde68a", "#78350f").pack(side="right")
        self.choice_bar.pack(fill="x", before=self.history, pady=(2, 4))

    def _pick_choice(self, idx_1based: int):
        if not self.pending_choices or self.gate.frozen:
            return
        choices, mode, auth_root = self.pending_choices
        if not self.target and mode != "switch_window":
            return
        if not (1 <= idx_1based <= len(choices)):
            self.status(f"编号超出范围（1–{len(choices)}）")
            return
        picked = choices[idx_1based - 1]
        followups = list(self.pending_followups)
        self._clear_choices()
        token = self.controller.bump_task_version()
        spawn(self._run_picked_item, token, self.target, picked, mode, auth_root, followups)

    def _run_picked_item(self, token, target, picked, mode: str, auth_root: str, followups=None):
        try:
            check(token)
            actor = self._make_actor(target or Target(0, 0, "临时便笺", ""))
            actor.auth_root = auth_root
            cur_target = target
            if mode == "switch_window":
                if not self.controller._verify_switched_window_alive(picked):
                    raise RuntimeError(f"目标窗口「{picked.title[:30]}」已关闭或身份变化，已停止")
                self.controller.bind_target(picked, mode="manual", from_explorer_handoff=False)
                self._on_target_rebound(picked, "user_disambiguated")
                cur_target = self._target_from_window_info(picked)
                actor = self._make_actor(cur_target)
                res = {
                    "status": "window_switched",
                    "target_hwnd": picked.hwnd,
                    "target_pid": picked.pid,
                    "target_title": picked.title,
                    "app_name": picked.display_app_name or picked.exe_name or picked.title,
                }
            elif mode == "open_external":
                from .app_handoff import launch_associated_app_and_bind
                hr = launch_associated_app_and_bind(
                    picked.path, auth_root, uia=self.uia,
                    is_cancelled=lambda: token.is_set() or self.gate.frozen,
                )
                if not hr.ok or hr.target is None:
                    raise RuntimeError(hr.reason)
                self.controller.bind_target(hr.target, mode="handoff", from_explorer_handoff=True)
                self.controller.last_explorer_target = target
                self.controller.auth_root = auth_root
                self._on_target_rebound(hr.target, hr.identity_evidence)
                cur_target = self._target_from_window_info(hr.target)
                actor = self._make_actor(cur_target)
                res = {"status": "handoff_opened", "name": picked.name, "new_title": hr.target.title}
            else:
                res = actor.open_resolved_item(picked, token, mode=mode, auth_root=auth_root)
            for idx_f, f_step in enumerate(followups or []):
                check(token)
                self._active_confirm_title = getattr(cur_target, "title", "")
                new_t, res = self.controller.execute_step(actor, f_step, token, prefer_external=True)
                if res.get("posted") and not res.get("verified"):
                    break
                if res.get("outcome_unknown"):
                    break
                if res.get("status") == "ambiguous":
                    self.pending_followups = list((followups or [])[idx_f + 1 :])
                    break
                if res.get("status") == "draft_retained" and idx_f + 1 < len(followups or []):
                    break
                if new_t is not cur_target and getattr(new_t, "hwnd", 0) != getattr(cur_target, "hwnd", 0):
                    cur_target = self._target_from_window_info(new_t) if isinstance(new_t, WindowInfo) else new_t
                    actor = self._make_actor(cur_target)
            self.ui(token, lambda: self.status(self._format_result_status(res)))
        except Cancelled:
            pass
        except Exception as err:
            self.post(self.gate.run, token, lambda msg=str(err): self.status("已停  " + msg))

    def _display_draft(self, draft_text: str, target_title: str, state: str, reason: str):
        def _render():
            badge = {
                "draft_preview": "草稿已生成（尚未填入、未发送）",
                "filled_unsent": "已通过 UIA 安全填入输入框（未发送、未按回车）",
                "draft_retained": "已保留草稿（未写入、未发送）",
                "unverified_retained": "已尝试填入但未核验（已保留草稿，未重试、未发送）",
                "unknown_no_retry": "结果未知已停止（未重试、未发送）",
            }.get(state, "消息草稿（未发送）")
            self.draft_target_label.configure(text=f"{badge}  ·  {target_title[:36]}")
            self.draft_status_label.configure(text=reason or badge)
            self.draft_preview_text.configure(state="normal")
            self.draft_preview_text.delete("1.0", "end")
            self.draft_preview_text.insert("1.0", draft_text)
            self.draft_preview_text.configure(state="disabled")
            self.tabs.select(2)
            self.preview_panel.set_notice(reason[:48] if reason else badge, "waiting" if state != "filled_unsent" else "success")
        self.post(_render)

    def _format_result_status(self, res: dict) -> str:
        st = res.get("status")
        if st == "window_switched":
            return f"已切换目标：{res.get('app_name', res.get('target_title', ''))[:24]}"
        if st == "draft_filled_uia":
            return "已安全填入草稿（未发送、未按回车）"
        if st == "draft_retained":
            return str(res.get("reason", "已保留草稿，未写入、未发送"))[:36]
        if st == "handoff_opened":
            return f"已打开并绑定：{res.get('new_title', res.get('name', ''))[:24]}"
        if st == "found_text":
            return f"已指向「{res.get('query')}」"
        if st == "located_only":
            return f"已指路「{res.get('query')}」（未点击、未动系统鼠标）"
        if st in ("clicked_independent", "clicked_visual"):
            return f"已独立点击「{res.get('target')}」（未动系统鼠标）"
        if st == "posted_unverified":
            return f"已向窗口发送点击「{res.get('target')}」的请求，未确认效果，已停止后续操作"
        if st == "typed_sendinput":
            return f"已输入 {res.get('chars', 0)} 字（未发送）"
        if st == "key_sent":
            return f"已按键：{res.get('key')}"
        if st == "document_opened_internal":
            return f"已在助手内打开：{res.get('name')}（未抢焦点）"
        if st == "folder_opened":
            return f"已进入文件夹：{res.get('item')}"
        if st == "selected":
            return f"已后台选中：{res.get('item')}"
        if st == "ambiguous":
            return res.get("reason", "找到多个匹配项，请选择编号")
        if st == "invoked":
            return f"已通过 UIA 触发：{res.get('control')}"
        if st in ("scrolled", "scrolled_independent"):
            return f"已独立向{res.get('direction')}滚动（未动系统鼠标）"
        if st in ("scrolled_posted_unverified", "scrolled_sendinput"):
            return f"已向窗口发送向{res.get('direction')}滚动的请求，未确认效果，已停止后续操作"
        if st == "typed_uia":
            return "已通过 UIA 安全填入（未发送）"
        if st == "typed_uia_unverified":
            return "已调用 UIA 写入但未核验（未重试、未发送）"
        return "完成"

    def _display_document(self, doc: DocumentContent) -> bool:
        done = threading.Event()
        ok_flag = [False]

        def _render():
            try:
                self.last_opened_doc = doc
                self.doc_title.configure(text=doc.name)
                info = f"已在助手内只读打开（未抢焦点、未启动外部软件）  ·  路径：{doc.path}  ·  {doc.size_bytes} B  ·  SHA256:{doc.sha256_prefix}"
                if doc.truncated:
                    info += "  ·  [内容过长已截断]"
                self.doc_meta.configure(text=info)
                self.doc_text.configure(state="normal")
                self.doc_text.delete("1.0", "end")
                self.doc_text.insert("1.0", doc.text)
                self.doc_text.configure(state="disabled")
                self.ext_open_btn.configure(state="normal")
                self.tabs.select(1)
                self.root.update_idletasks()
                shown = self.doc_text.get("1.0", "end-1c")
                ok_flag[0] = (self.doc_title.cget("text") == doc.name and shown == doc.text)
            finally:
                done.set()

        self.post(_render)
        done.wait(timeout=3.0)
        return ok_flag[0]

    def _open_in_external_app(self):
        doc = self.last_opened_doc
        if not doc:
            return
        if not messagebox.askokcancel(
            "在系统默认应用中打开",
            f"将调用系统默认程序打开以下文件（可能会切换前台焦点）：\n\n{doc.path}\n\n确定打开吗？",
            parent=self.root,
        ):
            return
        try:
            os.startfile(doc.path)
            self.doc_meta.configure(text=f"已在外部系统应用打开：{doc.path}")
            self.status(f"已交给系统打开：{doc.name}")
        except Exception as err:
            messagebox.showerror("打开失败", str(err), parent=self.root)

    def _handle_pointer(self, state, label, client_xy, bbox_client, screen_xy, bbox_screen):
        if self.controller.metrics.get("first_ui_change_ms") is None:
            self.controller.metrics["first_ui_change_ms"] = round(time.perf_counter() * 1000.0, 3)
        def _upd():
            if self.closing:
                return
            self.preview_panel.set_pointer(client_xy, bbox_client=bbox_client, state=state, label=label)
            if self.overlay_enabled.get() and screen_xy is not None and self.target is not None:
                self.overlay.show_at(
                    screen_xy[0], screen_xy[1],
                    state=state, label=label,
                    target_hwnd=self.target.hwnd,
                    target_bbox_screen=bbox_screen,
                    smooth=(state not in ("paused_yield", "failed", "stopped")),
                )
                if state in ("success", "failed", "stopped"):
                    self.root.after(2600, lambda s=state: self.overlay.hide() if (not self.closing and self.overlay._state == s) else None)
            elif state in ("failed", "stopped"):
                self.overlay.hide()
        self.post(_upd)

    def _start_preview_loop(self, target):
        self._stop_preview_loop()
        self.preview_panel.clear_pointer()
        self.overlay.hide()
        if not target:
            self.preview_panel.set_frame(None, (0, 0), notice="未绑定外部窗口（可先在上方「当前对象」选择窗口）")
            self.preview_panel.set_notice("未绑定外部窗口（可先在上方「当前对象」选择窗口）", "idle")
            return
        stop_ev = self.preview_stop = threading.Event()

        def _loop():
            viewer = PureVisualPilotObserver(target.pid, target.hwnd, self.ocr)
            while not stop_ev.is_set() and not self.closing:
                cap = viewer.capture_frame()
                if stop_ev.is_set() or self.closing:
                    break
                if cap.unavailable_reason in ("window_destroyed", "pid_changed"):
                    self.post(lambda: self.preview_panel.set_frame(None, (0, 0), notice="目标窗口已关闭或被替换，请点击「刷新」重选"))
                    self.post(self.preview_panel.set_notice, "目标窗口已关闭或被替换，请点击「刷新」重选", "failed")
                    self.post(self.overlay.hide)
                    break
                if cap.is_iconic or not cap.is_visible:
                    self.post(lambda: self.preview_panel.set_frame(None, (0, 0), notice="目标窗口已最小化或隐藏，暂时无法获取画面"))
                    self.post(self.preview_panel.set_notice, "目标窗口已最小化或隐藏，暂时无法获取画面", "waiting")
                    self.post(self.overlay.hide)
                elif cap.jpeg_bytes:
                    self.post(self.preview_panel.set_frame, cap.jpeg_bytes, cap.client_size)
                else:
                    self.post(lambda: self.preview_panel.set_frame(None, (0, 0), notice="暂时无法获取目标窗口画面"))
                    self.post(self.preview_panel.set_notice, "暂时无法获取目标窗口画面", "waiting")
                # Throttle when idle
                stop_ev.wait(0.35 if self.input_monitor.is_user_idle() else 0.50)

        self.preview_thread = spawn(_loop)

    def _stop_preview_loop(self):
        self.preview_stop.set()
        self.preview_thread = None

    def post(self, fn, *args):
        self.q.put((fn, args))

    def pump(self):
        if self.closing:
            return
        for _ in range(80):
            try:
                fn, args = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args)
            except Cancelled:
                pass
            except Exception as exc:
                self.status(str(exc))
        if self.popup and self.popup[0].is_set():
            self.popup[1](False)
        self.root.after(12, self.pump)

    def ui(self, token, fn):
        done = threading.Event()
        result = []

        def run():
            try:
                result.append(self.gate.run(token, fn))
            except Exception as exc:
                result.append(exc)
            finally:
                done.set()

        self.post(run)
        while not done.wait(.04):
            check(token)
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0]

    def status(self, text):
        self.state.configure(text=text[:30])
        self.history.configure(state="normal")
        self.history.insert("end", time.strftime("%H:%M:%S  ") + text + "\n")
        self.history.see("end")
        self.history.configure(state="disabled")

    def speech(self):
        with self.voice_lock:
            if not self.voice:
                self.voice = Speech()
            return self.voice

    def warmup(self):
        def prepare_voice():
            try:
                self.speech()
            except Exception as err:
                self.post(self.status, "语音初始化失败 " + str(err))
        spawn(prepare_voice)
        try:
            self.model.warm()
            self.ocr.vlm_fallback_url = f"http://127.0.0.1:{self.model.port}/api/chat"
            self.ocr.vlm_fallback_model = "qwen3-vl:4b"
            self.post(self.health.configure, {"text": "●  Qwen3-VL 4B  ·  本机"})
        except Exception as err:
            self.post(self.health.configure, {"text": "本地模型未就绪"})
            self.post(self.status, str(err))

    def end_input(self):
        if self.demo_stop:
            self.demo_stop.set()
        if self.mic:
            self.mic.set()
        self.controller.bump_task_version(freeze=False)

    def refresh(self, auto_bind_last: bool = False):
        self.end_input()
        self._clear_choices()
        all_wins = windows()
        all_wins.sort(key=lambda t: (0 if t.cls == "CabinetWClass" else (1 if t.app_category == "chat" else 2), t.title.casefold()))
        self.choices = [None] + all_wins
        labels = ["临时便笺  ·  在这里体验"]
        for t in self.choices[1:]:
            labels.append(self._format_target_label(t))
        self.combo.configure(values=labels)
        sel_idx = 0
        if auto_bind_last:
            last_w = self.controller.resolve_initial_work_window()
            if last_w is not None:
                for i, t in enumerate(self.choices[1:], start=1):
                    if t.hwnd == last_w.hwnd:
                        sel_idx = i
                        break
        self.combo.current(sel_idx)
        self.choose(is_manual=not auto_bind_last)

    def choose(self, is_manual: bool = True):
        self.end_input()
        self._clear_choices()
        self.submitter.revoke_authorization()
        self.target = self.choices[self.combo.current()]
        self._active_confirm_title = self.target.title if self.target else ""
        self.auth_root = ""
        self.controller.auth_root = ""
        self.controller.last_explorer_target = None
        self.controller.bind_target(
            self.target,
            mode=("manual" if is_manual else "follow") if self.target else "none",
            from_explorer_handoff=False,
        )
        self.last_request = ""
        self._refresh_auth_badge()
        self.label.configure(text="临时便笺" + ("  ·  已绑定外部窗口" if self.target else ""))
        self.hint.configure(
            text="独立协作模式：自动匹配目标应用，优先后台 UIA/安全填入；绝不动系统鼠标、不抢焦点；草稿不自动发送。"
            if self.target else "便笺仅保留在本窗口，关闭前请自行复制。麦克风和外部输入默认关闭。"
        )
        self.demo_btn.configure(state="disabled" if self.target else "normal")
        self._start_preview_loop(self.target)
        if self.target:
            if not self.gate.frozen:
                self.status("正在读取窗口信息…")
            bound = self.target
            def _probe():
                try:
                    snap = self.uia.inspect_explorer(bound.hwnd, bound.pid)
                    if self.target is bound and snap.ok and snap.is_explorer:
                        self.controller.last_explorer_target = bound
                        self._on_folder_changed(snap.folder_path)
                        self.post(self.status, f"已绑定：{Path(snap.folder_path).name or snap.folder_path}")
                    elif self.target is bound and not self.gate.frozen:
                        disp = bound.display_app_name or bound.title[:22]
                        self.post(self.status, f"已绑定：{disp}")
                except Exception as err:
                    if self.target is bound and not self.gate.frozen:
                        self.post(self.status, "窗口信息读取失败：" + str(err))
            spawn(_probe)
        elif not self.gate.frozen:
            self.status("便笺就绪  ·  也可打字")

    def freeze(self, reason):
        self.controller.bump_task_version(freeze=True)
        if self.mic:
            self.mic.set()
        if self.demo_stop:
            self.demo_stop.set()
        self.post(self.show_frozen)

    def show_frozen(self):
        self._clear_choices()
        self._refresh_auth_badge()
        self.stop_btn.configure(text="手动恢复", command=self.resume)
        self.preview_panel.set_pointer(None, state="stopped", label="已急停")
        self.overlay.hide()
        self.status("已急停  ·  麦克风关闭，已释放自身输入")

    def resume(self):
        self.gate.resume()
        self.submitter.partial_receipt_frozen = False
        self.stop_btn.configure(text="停止  Esc × 2", command=lambda: self.freeze("button"))
        self.preview_panel.clear_pointer()
        self.status("已恢复  ·  等待新指令")

    def submit(self):
        text = self.entry.get().strip()
        if not text or self.gate.frozen:
            return
        if self.demo_stop:
            self.demo_stop.set()
        self.entry.delete(0, "end")
        token = self.controller.bump_task_version()
        spawn(self.process, token, self.target, text)

    def set_mode(self, mode):
        self.mic_mode = mode
        if not self.gate.frozen:
            self.status("麦克风灵敏度已切换到「" + mode + "」")

    def update_meter(self):
        if not self.closing:
            self.meter.configure(value=self.voice.vad.level if self.mic and self.voice else 0)
            self.root.after(100, self.update_meter)

    def toggle_mic(self):
        if self.mic:
            self.end_input()
            self.status("麦克风已关闭")
            return
        if self.gate.frozen:
            self.show_frozen()
            return
        self.end_input()
        done = self.mic = threading.Event()
        self.mic_btn.configure(text="关闭麦克风", bg="#964134")
        self.status("正在打开麦克风…")
        spawn(self.listen, done, self.target)

    def listen(self, done, target):
        def start():
            with self.gate.lock:
                if done.is_set() or self.gate.frozen:
                    return None
                token = self.controller.bump_task_version()
            self.post(self.gate.run, token, lambda: self.status("听到了  ·  旧任务已停"))
            current = self.target
            if current is not None:
                # Read-only pre-observation while user is speaking; never executes prematurely!
                spawn(self.controller.pre_observe_while_listening, current)
            return token

        def finish(pcm, token):
            spawn(self.decode_run, pcm, token, self.target)

        try:
            self.speech().listen(
                done, start, finish,
                lambda: self.post(self.status, "正在听  ·  开口即可打断"),
                lambda: self.mic_mode,
            )
        except Exception as err:
            if not done.is_set():
                self.controller.bump_task_version()
                self.post(self.status, "语音已停 " + str(err))
        finally:
            def reset():
                if self.mic is done:
                    self.mic = None
                    self.mic_btn.configure(text="开启麦克风", bg=TEAL)
            self.post(reset)

    def decode_run(self, pcm, token, target):
        try:
            check(token)
            start = time.perf_counter()
            text = self.speech().decode(pcm)
            took = round((time.perf_counter() - start) * 1000)
            if text:
                self.process(token, target, text, asr_ms=took)
            else:
                self.ui(token, lambda: self.status("没听清，已停止旧任务"))
        except Cancelled:
            pass
        except Exception as err:
            self.post(self.gate.run, token, lambda msg=str(err): self.status(msg))

    def authorize_desktop_input(self, token, title: str, hwnd: int, scope_desc: str) -> bool:
        """Explicit single-task authorization dialog (NEVER auto-approved, NEVER moves system mouse)."""
        answer = threading.Event()
        allowed = []
        is_kbd = (
            "独立窗口消息投递" not in scope_desc
            and "受控隔离网页会话" not in scope_desc
            and "独立窗口滚轮消息" not in scope_desc
            and ("前景键盘" in scope_desc or "前景发送键盘" in scope_desc)
        )

        def dialog():
            if self.popup:
                self.popup[1](False)
            top = tk.Toplevel(self.root)
            top.title("Live Pilot  ·  申请本次前景键盘输入授权" if is_kbd else "Live Pilot  ·  申请本次独立窗口输入授权")
            top.configure(bg=BG, padx=18, pady=14)
            top.attributes("-topmost", True)
            heading = (
                "需要向前台目标窗口发送键盘输入（不移动系统鼠标）"
                if is_kbd
                else "将向目标窗口直接投递独立输入消息（不移动/点击/滚动系统鼠标）"
            )
            detail = (
                f"目标窗口：{title[:52]}\n本次范围：{scope_desc}\n任务版本：v{self.controller.task_version}\n"
                "说明：键盘仅在目标窗口处于前台时发送；你动鼠标/打字或按两次 Esc 立即停。"
                if is_kbd
                else f"目标窗口：{title[:52]}\n本次范围：{scope_desc}\n任务版本：v{self.controller.task_version}\n"
                     "说明：优先 UIA，其次受控隔离网页会话或窗口子控件消息；绝不动系统鼠标、不抢焦点。\n"
                     "提示：并非所有应用都响应后台消息；投递不等于成功，未确认变化不会重试。"
            )
            tk.Label(top, text=heading, font=(FONT, 10, "bold"), bg=BG, fg=INK).pack(anchor="w")
            tk.Label(
                top,
                text=detail,
                bg=BG, fg=QUIET, font=(FONT, 9), justify="left", wraplength=520,
            ).pack(pady=10, anchor="w")

            def _top_hwnds(win):
                ids = set()
                try:
                    wid = int(win.winfo_id())
                    ids.add(wid)
                    import ctypes
                    par = int(ctypes.windll.user32.GetParent(wid) or 0)
                    if par:
                        ids.add(par)
                except Exception:
                    pass
                return ids

            def decide(ok):
                if answer.is_set():
                    return
                for hid in _top_hwnds(top):
                    self.controller.excluded_hwnds.discard(hid)
                self.popup = None
                top.destroy()
                if ok and not token.is_set():
                    allowed.append(True)
                answer.set()

            self.popup = (token, decide)
            try:
                top.update_idletasks()
                self.controller.excluded_hwnds.update(_top_hwnds(top))
            except Exception:
                pass
            top.protocol("WM_DELETE_WINDOW", lambda: decide(False))
            top.after(30000, lambda: decide(False))
            button(top, "拒绝（仅指路/UIA）", lambda: decide(False)).pack(side="left")
            button(top, "授权本次操作", lambda: decide(True), TEAL, "white").pack(side="right")
            self.status("等待本次独立输入授权…" if not is_kbd else "等待本次键盘输入授权…")

        self.ui(token, dialog)
        while not answer.wait(.04):
            check(token)
        check(token)
        ok = bool(allowed)
        self.post(self._refresh_auth_badge)
        return ok

    def approve(self, token, description, preview):
        """Single-action confirmation dialog WITHOUT stealing target app focus."""
        answer = threading.Event()
        allowed = []

        def dialog():
            if self.popup:
                self.popup[1](False)
            top = tk.Toplevel(self.root)
            top.title("Live Pilot  ·  仅确认这一次")
            top.configure(bg=BG, padx=18, pady=14)
            top.attributes("-topmost", True)
            shown_title = self._active_confirm_title or (self.target.title if self.target else "")
            tk.Label(top, text=shown_title[:56], font=(FONT, 10, "bold"), bg=BG, fg=TEAL, wraplength=530).pack()
            if preview:
                data, (x, y) = preview
                img = Image.open(io.BytesIO(data)).convert("RGB").crop((x - 175, y - 69, x + 175, y + 69))
                ImageDraw.Draw(img).ellipse((164, 58, 186, 80), outline="#ec4828", width=2)
                top.photo = ImageTk.PhotoImage(img)
                tk.Label(top, image=top.photo).pack(pady=6)
            tk.Label(top, text=description, bg=BG, fg=INK, font=(FONT, 10), wraplength=540).pack(pady=12)

            def _top_hwnds(win):
                ids = set()
                try:
                    wid = int(win.winfo_id())
                    ids.add(wid)
                    import ctypes
                    par = int(ctypes.windll.user32.GetParent(wid) or 0)
                    if par:
                        ids.add(par)
                except Exception:
                    pass
                return ids

            def decide(ok):
                if answer.is_set():
                    return
                for hid in _top_hwnds(top):
                    self.controller.excluded_hwnds.discard(hid)
                self.popup = None
                top.destroy()
                if ok and not token.is_set():
                    allowed.append(True)
                answer.set()

            self.popup = (token, decide)
            try:
                top.update_idletasks()
                self.controller.excluded_hwnds.update(_top_hwnds(top))
            except Exception:
                pass
            top.protocol("WM_DELETE_WINDOW", lambda: decide(False))
            top.after(30000, lambda: decide(False))
            button(top, "取消", lambda: decide(False)).pack(side="left")
            button(top, "允许这一次", lambda: decide(True), TEAL, "white").pack(side="right")
            self.status("等待本次确认  ·  30 秒后取消")

        self.ui(token, dialog)
        while not answer.wait(.04):
            check(token)
        check(token)
        if not allowed:
            raise ValueError("未授权，已取消")

    def _on_ambiguous_cb(self, choices, mode, root_dir):
        self.pending_choices = (choices, mode, root_dir)
        self.post(self._show_choices, choices, mode, root_dir)

    def _make_actor(self, target) -> BackgroundWindowActions:
        return BackgroundWindowActions(
            target, self.ocr, self.gate, self.listener, self.approve, self.uia,
            auth_root=self.auth_root,
            on_pointer=self._handle_pointer,
            on_document_opened=self._display_document,
            on_ambiguous=self._on_ambiguous_cb,
            on_folder_changed=self._on_folder_changed,
        )

    def process(self, token, target, raw, wrote=None, asr_ms=None):
        try:
            req, edit = instruction(raw)

            def announce():
                self.heard.configure(text="指令    " + raw[:140])
                prefix = "" if asr_ms is None else f"识别 {asr_ms} ms  ·  "
                self.status(prefix + "正在处理…" if req else "已停止  ·  不自动续跑")
                return self.last_request

            context = self.ui(token, announce)
            if not req:
                self.post(self._clear_choices)
                self.post(self.preview_panel.set_pointer, None, state="waiting", label="已暂停，等待新指令")
                return

            if self.pending_choices and (target or self.pending_choices[1] == "switch_window"):
                c_idx = parse_choice_index(req)
                if c_idx is not None:
                    choices, mode, auth_root = self.pending_choices
                    if 1 <= c_idx <= len(choices):
                        picked = choices[c_idx - 1]
                        followups = list(self.pending_followups)
                        self.pending_choices = None
                        self.pending_choice_kind = ""
                        self.pending_followups = []
                        self.post(self._clear_choices)
                        self._run_picked_item(token, target, picked, mode, auth_root, followups)
                        return
                    raise ValueError(f"编号超出范围（1–{len(choices)}）")

            if target and req.strip("。！!，, ") == "继续":
                self.ui(token, lambda: self.status("当前无暂停中的安全步骤，请直接说出下一步"))
                return

            start = time.perf_counter()
            self.controller.metrics["first_ui_change_ms"] = None
            # A closed or unresponsive previous target must not block a new destination.
            maybe_cross = explicit_switch_plan(req)
            if maybe_cross:
                self.pending_choices = None
                self.pending_followups = []
                self.post(self._clear_choices)
                placeholder = Target(0, 0, "临时便笺", "")
                actor = self._make_actor(placeholder)
                cur_target = placeholder
                last_res = {}
                for idx_s, step in enumerate(maybe_cross):
                    check(token)
                    self._active_confirm_title = getattr(cur_target, "title", "")
                    new_t, last_res = self.controller.execute_step(actor, step, token, prefer_external=True)
                    if last_res.get("posted") and not last_res.get("verified"):
                        break
                    if last_res.get("outcome_unknown"):
                        break
                    if new_t is not cur_target and getattr(new_t, "hwnd", 0) != getattr(cur_target, "hwnd", 0):
                        cur_target = self._target_from_window_info(new_t) if isinstance(new_t, WindowInfo) else new_t
                        actor = self._make_actor(cur_target)
                    if last_res.get("status") == "ambiguous":
                        self.pending_followups = list(maybe_cross[idx_s + 1 :])
                        break
                    if last_res.get("status") == "draft_retained" and idx_s + 1 < len(maybe_cross):
                        break
                self.ui(token, lambda: self.status(self._format_result_status(last_res)))
                return
            if target:
                # Natural foreground following ONLY when user has NOT manually pinned a target!
                if getattr(self.controller, "binding_mode", "none") == "follow":
                    latest = self.controller.resolve_initial_work_window()
                    if latest is not None and latest.hwnd != getattr(target, "hwnd", 0):
                        self.controller.bind_target(latest, mode="follow", from_explorer_handoff=False)
                        target = self._target_from_window_info(latest)
                        self._on_target_rebound(latest, "foreground_follow")

                actor = self._make_actor(target)
                actor.guard_window_alive()
                is_exp_now = (getattr(target, "cls", "") == "CabinetWClass")
                uia_clues = None
                if not is_exp_now and hasattr(self.uia, "inspect_window"):
                    try:
                        maybe = self.uia.inspect_window(target.hwnd, target.pid)
                        if isinstance(maybe, dict) and maybe.get("ok"):
                            uia_clues = maybe
                    except Exception:
                        uia_clues = None
                app_ctx = self.controller.build_app_context(target, uia_clues=uia_clues)
                if is_exp_now and self.auth_root:
                    plan_ctx = f"explorer:{self.auth_root}"
                elif getattr(self.controller, "from_explorer_handoff", False) and self.auth_root:
                    plan_ctx = f"explorer_external:{self.auth_root}"
                else:
                    plan_ctx = context if edit else ""
                if isinstance(app_ctx, AppContext):
                    steps = self.model.plan(req, token, plan_ctx, app_context=app_ctx)
                    steps = validate_plan_for_target(steps, app_ctx, raw_text=req)
                else:
                    steps = self.model.plan(req, token, plan_ctx)
                elapsed = round(1000 * (time.perf_counter() - start))
                self.ui(token, lambda: self.status(f"规划 {elapsed} ms  ·  {len(steps)} 步"))
                # v0.3: "打开项目说明" launches real associated app by default; "看一下..." uses built-in reader!
                prefer_ext = not any(s.op == "open_internal" for s in steps)
                last_res = {}
                cur_target = target
                for idx_s, step in enumerate(steps):
                    check(token)
                    if step.op == "select_choice":
                        if not self.pending_choices:
                            raise ValueError("当前没有待选择的重名项")
                        choices, mode, auth_root = self.pending_choices
                        c_idx = int(step.value)
                        if not (1 <= c_idx <= len(choices)):
                            raise ValueError(f"编号超出范围（1–{len(choices)}）")
                        picked = choices[c_idx - 1]
                        followups = list(self.pending_followups)
                        self.pending_choices = None
                        self.pending_choice_kind = ""
                        self.pending_followups = []
                        self.post(self._clear_choices)
                        self._run_picked_item(token, cur_target, picked, mode, auth_root, followups)
                        return
                    else:
                        self.pending_choices = None
                        self.pending_choice_kind = ""
                        self.pending_followups = []
                        self.post(self._clear_choices)
                        self._active_confirm_title = getattr(cur_target, "title", "")
                        new_t, last_res = self.controller.execute_step(
                            actor, step, token, prefer_external=prefer_ext,
                        )
                        if last_res.get("posted") and not last_res.get("verified"):
                            break
                        if last_res.get("outcome_unknown"):
                            break
                        if new_t is not cur_target and getattr(new_t, "hwnd", 0) != getattr(cur_target, "hwnd", 0):
                            cur_target = self._target_from_window_info(new_t) if isinstance(new_t, WindowInfo) else new_t
                            actor = self._make_actor(cur_target)
                        if last_res.get("status") == "ambiguous":
                            self.pending_followups = list(steps[idx_s + 1 :])
                            break
                        if last_res.get("status") == "draft_retained" and idx_s + 1 < len(steps):
                            break
                self.ui(token, lambda: self.status(self._format_result_status(last_res)))
            else:
                count = 0
                for chunk in self.model.write(req, token, context if edit else ""):
                    def draw():
                        prefix = ""
                        if not count:
                            if not (edit and self.draft.snapshot is not None) and self.draft.content():
                                prefix = "\n"
                            self.draft.begin(edit)
                            self.last_request = req
                            self.tabs.select(0)
                            elapsed = round(1000 * (time.perf_counter() - start))
                            self.status(f"首字 {elapsed} ms  ·  可说“停一下”")
                        self.draft.append(prefix + chunk)
                    self.ui(token, draw)
                    count += len(chunk)
                    if wrote:
                        wrote.set()
                if not count:
                    raise ValueError("没有生成正文")
                self.ui(token, lambda: self.status(f"完成  ·  {count} 字"))
        except Cancelled:
            pass
        except Exception as err:
            self.post(self.gate.run, token, lambda msg=str(err): self.status("已停  " + msg))

    def run_rehearsal(self):
        """Launch isolated one-click rehearsal script without hijacking user desktop."""
        script = Path(__file__).resolve().parent.parent / "scripts" / "v03_rehearsal.py"
        if not script.is_file():
            messagebox.showinfo("一键演练", f"未找到演练脚本：{script}", parent=self.root)
            return
        self.status("正在启动隔离一键演练…")
        def _run():
            try:
                proc = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", str(script), "--quick"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                )
                msg = "一键演练通过" if proc.returncode == 0 else f"演练返回码 {proc.returncode}"
                self.post(self.status, msg)
                tail = (proc.stdout or proc.stderr or "").strip()[-800:]
                self.post(lambda: messagebox.showinfo("Live Pilot v0.3 一键演练结果", f"{msg}\n\n{tail}", parent=self.root))
            except Exception as exc:
                self.post(self.status, f"演练失败：{exc}")
        spawn(_run)

    def demo(self):
        if self.gate.frozen or self.target:
            return
        if self.demo_stop:
            self.end_input()
            return
        self.end_input()
        stop = self.demo_stop = threading.Event()
        self.demo_btn.configure(text="结束演示")
        self.status("本地语音回放  ·  不开麦")
        self.demo_events = []
        spawn(self.replay, stop)

    def replay(self, stop):
        token = None
        t0 = time.perf_counter()
        try:
            speech = Speech()
            for i in (1, 2, 3):
                if stop.is_set():
                    return
                speech.vad.reset()
                with wave.open(str(Path(__file__).with_name("voice_samples") / f"{i}.wav")) as f:
                    pcm = f.readframes(f.getnframes()) + bytes(32000)
                found = None
                for off in range(0, len(pcm), 1024):
                    if stop.is_set():
                        return
                    for e in speech.vad.feed(pcm[off:off + 1024]):
                        if e.kind == "speech_start":
                            with self.gate.lock:
                                if stop.is_set() or self.gate.frozen:
                                    return
                                token = self.controller.bump_task_version()
                            snapshot = self.ui(token, self.draft.content)
                            self.demo_events.append(("voice_start", i, round(time.perf_counter() - t0, 3), len(snapshot)))
                        if e.kind == "speech_end":
                            found = e.pcm
                if not found or not token:
                    raise RuntimeError("语音样例未识别")
                raw = speech.decode(found)
                self.demo_events.append(("asr", i, raw))
                if i == 1:
                    wrote = threading.Event()
                    worker = spawn(self.process, token, None, raw, wrote)
                    while not wrote.wait(.05):
                        check(token)
                        if not worker.is_alive():
                            return
                    if stop.wait(.24):
                        return
                else:
                    self.process(token, None, raw)
                    if i == 2:
                        if stop.wait(.85):
                            return
                        if snapshot != self.ui(token, self.draft.content):
                            raise RuntimeError("停止后内容仍发生变化")
                        self.demo_events.append(("stopped", len(snapshot)))
            final = self.ui(token, self.draft.content)
            self.demo_events.append(("done", round(time.perf_counter() - t0, 3), len(final)))
            if "机器学习" in final and final != snapshot:
                self.ui(token, lambda: self.status("演示完成  ·  现在可以开麦试试"))
        except Cancelled:
            pass
        except Exception as err:
            self.post(self.status, "演示停止 " + str(err))
        finally:
            def finish():
                if self.demo_stop is stop:
                    self.demo_stop = None
                    self.demo_btn.configure(text="体验演示")
            self.post(finish)

    def close(self):
        if self.closing:
            return
        if self.pad.get("1.0", "end-1c").strip():
            self.freeze("close")
            if not messagebox.askokcancel("关闭 Live Pilot", "临时便笺不会保存。确定关闭吗？", parent=self.root):
                return
        self.shutdown()

    def shutdown(self):
        self.closing = True
        self.end_input()
        self.submitter.release_pilot_held_inputs()
        self.cursor_guard.close()
        self.input_monitor.stop()
        self._stop_preview_loop()
        self.overlay.destroy()
        self.root.withdraw()
        self.listener.stop()
        try:
            self.uia.close()
        finally:
            try:
                self.ocr.close()
            finally:
                self.model.close()
                self.root.destroy()


def main():
    mutex = NamedDesktopMutex()
    ok, reason = mutex.acquire()
    if not ok:
        messagebox.showwarning("Live Pilot", "已有一个程序正在控制桌面，请先关闭它。\n" + reason)
        return
    try:
        root = tk.Tk()
        app = App(root)
        try:
            root.mainloop()
        finally:
            if not app.closing:
                app.shutdown()
    finally:
        mutex.release()


if __name__ == "__main__":
    main()
