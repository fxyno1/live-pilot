"""
Skydive-style full-screen transparent overlay & floating companion bar for Live Pilot.

Mirrors MiniSkydive's native display architecture:
- Full-screen click-through topmost canvas (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`
  + `LWA_COLORKEY` + `WDA_EXCLUDEFROMCAPTURE = 0x11`) drawing highlight boxes, numbered choices,
  click ripples, animated colored `↖ Pilot` cursor, and bottom subtitle captions directly on the real desktop.
- Compact, draggable bottom-center dark floating bar (also excluded from capture via `WDA_EXCLUDEFROMCAPTURE`),
  never locking the user to a single window, process whitelist, or miniature preview box.
- ZERO system mouse injection: independent target-directed window actions (`DirectWindowMessageDriver`,
  `IsolatedBrowserCdpBackend`, `ExplorerUiaWorker`) run in parallel while the user freely moves their
  physical mouse. Normal physical mouse movement is NEVER treated as an emergency stop.
- Strict keyboard discipline: UIA safe fill first (no overwrite, no focus steal, no auto-send),
  foreground target verification + independent keyboard authorization via `UnifiedInputSubmitter`,
  forbidding background global keyboard sending.
- Immediate cancellation via double-Esc, Stop button, or voice interruption (discarding stale/delayed inference).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import math
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox
from typing import Any, Dict, List, Optional, Tuple

from .agent_brain import AgentBrain, AgentTurnTrace, DEFAULT_BRAIN_MODEL, OllamaBrainClient
from .app_handoff import WindowInfo
from .app_index import AppIndex
from .asr_engine import LocalASREngine
from .assistant_local import Cancelled, Gate, LocalModel, Speech, check, instruction
from .cloud_brain import BrainSettings, create_brain_client, load_settings
from .explorer_uia import ExplorerUiaWorker
from .grounding import LocalFastGrounder
from .independent_input import DirectWindowMessageDriver, IsolatedBrowserCdpBackend
from .input_monitor import PhysicalInputMonitor, PointerStateTracker
from .phase1c2_controller import NamedDesktopMutex
from .safety import DoubleEscEmergencyListener
from .screen_agent import (
    AgentOutcome,
    ScreenAgent,
    ScreenCommand,
    ScreenExecutor,
    ScreenMatch,
    WindowTargetSnapshot,
    enable_dpi_awareness,
    get_primary_screen_size,
    parse_screen_command,
)
from .session_logger import SessionLogger
from .settings_dialog import SettingsDialog
from .task_controller import UnifiedInputSubmitter
from .tool_registry import CORE_TOOL_NAMES, ToolRegistry, build_default_tool_registry
from .visual_mouse import SkydiveVisualMouseDriver

TRANSPARENT_KEY = "#010203"
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
LWA_COLORKEY = 0x00000001

FONT = "Microsoft YaHei UI"
BAR_BG = "#111622"
BAR_BORDER = "#2A3548"
INPUT_BG = "#1B2335"

STATE_COLORS = {
    "idle": "#34D399",
    "thinking": "#38BDF8",
    "hover": "#38BDF8",
    "located": "#22D3EE",
    "click": "#0EA5E9",
    "success": "#22C55E",
    "waiting": "#F59E0B",
    "failed": "#EF4444",
    "stopped": "#EF4444",
}


def _apply_click_through_and_hide_from_capture(hwnd: int, *, click_through: bool) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    u = ctypes.windll.user32
    if click_through:
        style = int(u.GetWindowLongW(hwnd, GWL_EXSTYLE))
        u.SetWindowLongW(
            hwnd,
            GWL_EXSTYLE,
            style | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE,
        )
        try:
            u.SetLayeredWindowAttributes(hwnd, 0x00030201, 255, LWA_COLORKEY)
        except Exception:
            pass
    try:
        u.SetWindowDisplayAffinity(ctypes.wintypes.HWND(hwnd), ctypes.wintypes.DWORD(WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        pass


class SkydiveOverlayApp:
    def __init__(
        self,
        root: tk.Tk,
        *,
        warmup: bool = True,
        install_hooks: bool = True,
        start_esc_listener: bool = True,
        model: Optional[Any] = None,
        grounder: Optional[Any] = None,
        uia: Optional[Any] = None,
        use_agent_brain: Optional[bool] = None,
        asr_backend: str = "auto",
        brain_model: str = DEFAULT_BRAIN_MODEL,
        visual_mouse: Optional[bool] = None,
    ) -> None:
        self.root = root
        self.screen_w, self.screen_h = get_primary_screen_size()
        self.dpi_scale = max(1.0, min(2.5, self.root.winfo_fpixels("1i") / 96.0))
        self.ui_q: queue.SimpleQueue[Tuple[str, Any, Any]] = queue.SimpleQueue()
        self.gate = Gate()
        self._active_token: Optional[threading.Event] = None
        self._tls = threading.local()

        self.model = model if model is not None else LocalModel()
        self.grounder = grounder if grounder is not None else LocalFastGrounder()
        self.uia = uia if uia is not None else ExplorerUiaWorker()
        self.app_index = AppIndex()
        self.asr_backend = asr_backend
        self.session_logger = SessionLogger()
        self.settings: BrainSettings = load_settings()
        if brain_model != DEFAULT_BRAIN_MODEL:
            self.settings.provider = "ollama"
            self.settings.ollama_model = brain_model
        self.brain_model = self.settings.active_model
        # Default to true model-driven Tool-Calling AgentBrain + Skydive-style visual mouse
        # unless a caller injected a legacy mock model for isolated tests.
        self.use_agent_brain = (model is None) if use_agent_brain is None else bool(use_agent_brain)
        self.use_visual_mouse = (model is None) if visual_mouse is None else bool(visual_mouse)
        self.brain_client: Optional[Any] = (
            create_brain_client(self.settings) if self.use_agent_brain else None
        )
        self.tool_registry: Optional[ToolRegistry] = None
        self.brain: Optional[AgentBrain] = None
        self.agent_traces: List[AgentTurnTrace] = []
        self.voice: Optional[Any] = None
        self.voice_lock = threading.Lock()
        self.pointer_tracker = PointerStateTracker()
        self.input_monitor = PhysicalInputMonitor(
            on_user_activity=self._on_user_activity,
            pointer_tracker=self.pointer_tracker,
            idle_threshold_ms=550.0,
            install_hooks=install_hooks,
        )
        self.direct_driver = DirectWindowMessageDriver()
        self.submitter = UnifiedInputSubmitter(
            gate=self.gate,
            input_monitor=self.input_monitor,
            pointer_tracker=self.pointer_tracker,
            direct_mouse_driver=self.direct_driver,
        )
        self.listener = DoubleEscEmergencyListener(self.freeze)

        self.allow_control = True  # Independent mouse control enabled (zero OS cursor injection)
        self.working = False
        self.closing = False
        self.relaunch_classic = False
        self.mic_stop: Optional[threading.Event] = None
        self.pending_matches: List[ScreenMatch] = []
        self.pending_window_choices: List[WindowInfo] = []
        self.pending_show_choice = False
        self.pending_followups: Tuple[ScreenCommand, ...] = ()
        self.pending_kind = "click"
        self.last_point: Optional[Tuple[int, int]] = None
        self.confirm_popup: Optional[Tuple[Any, Any]] = None
        self._drag_origin = (0, 0)
        self.bar_hwnd: int = 0
        self.overlay_hwnd: int = 0

        # Non-private observability telemetry
        self.cursor_trail: List[Tuple[float, float, str]] = []
        self.last_outcome: Optional[AgentOutcome] = None
        self.action_history: List[Dict[str, Any]] = []
        self._task_done_events: Dict[int, threading.Event] = {}
        self._user_activity_count = 0

        # Animated overlay state (Skydive-style black rounded arrow w/ white outline + minimal bubble)
        self._cursor_ids: List[int] = []
        self._cursor_pos = (self.screen_w * 0.5, self.screen_h * 0.5)
        self._cursor_target = self._cursor_pos
        self._cursor_angle = 0.0
        self._cursor_color = "#111111"
        self._cursor_label = ""
        self._cursor_expiry = 0.0
        self._click_ring_expiry = 0.0
        self._box_items: List[Tuple[List[int], float]] = []
        self._annotations: List[Dict[str, Any]] = []
        self._caption_ids: List[int] = []
        self._caption_expiry = 0.0

        self._build_bar()
        self._build_overlay()

        self.executor = ScreenExecutor(
            gate=self.gate,
            submitter=self.submitter,
            direct_driver=self.direct_driver,
            uia=self.uia,
            exclude_hwnds=self._get_self_hwnds(),
        )
        self.agent = ScreenAgent(
            grounder=self.grounder,
            model=self.model,
            executor=self.executor,
            uia=self.uia,
            gate=self.gate,
            on_point=self._cb_point,
            on_boxes=self._cb_boxes,
            on_caption=self._cb_caption,
            confirm_fn=self._confirm_action,
            authorize_keyboard_fn=self._authorize_keyboard,
            get_exclude_rects=self._get_bar_rects,
            get_exclude_hwnds=self._get_self_hwnds,
            is_user_idle=lambda: self.input_monitor.is_user_idle(),
        )
        if self.use_agent_brain and self.brain_client is not None:
            self.visual_mouse_driver: Optional[SkydiveVisualMouseDriver] = (
                SkydiveVisualMouseDriver(
                    gate=self.gate,
                    input_monitor=self.input_monitor,
                    on_point=self._cb_point,
                    restore_anchor=self.settings.restore_anchor,
                    event_logger=self.session_logger,
                )
                if self.use_visual_mouse
                else None
            )
            self.tool_registry = build_default_tool_registry(
                app_index=self.app_index,
                screen_agent=self.agent,
                uia=self.uia,
                grounder=self.grounder,
                recent_actions_getter=lambda: list(self.action_history),
                exclude_hwnds_getter=self._get_self_hwnds,
                on_status=lambda lbl: self._cb_caption(lbl, "thinking"),
                on_draft_preview=lambda draft, reason: self._cb_caption(f"{reason}\n{draft[:120]}", "waiting"),
                visual_mouse=self.visual_mouse_driver,
                on_draw=self._cb_draw,
                on_clear_annotations=self._cb_clear_annotations,
                cloud_vision_getter=lambda: self.brain_client,
            )
            self.brain = AgentBrain(
                registry=self.tool_registry,
                app_index=self.app_index,
                llm_client=self.brain_client,
                get_active_target=lambda: getattr(self.agent, "active_target", None),
                get_exclude_hwnds=self._get_self_hwnds,
                capture_fn=self.agent.capture_fn,
                on_status=lambda lbl: self._cb_caption(lbl, "thinking"),
                on_warning=lambda msg: self._cb_caption(msg, "waiting"),
                on_trace=self._on_brain_trace,
                tool_subset=CORE_TOOL_NAMES,
                event_logger=self.session_logger,
            )
            self.session_logger.log("session_start", {
                "settings": self.settings.redacted_summary(),
                "screen": [self.screen_w, self.screen_h],
                "dpi_scale": round(self.dpi_scale, 3),
                "visual_mouse": self.use_visual_mouse,
            })

        if start_esc_listener:
            self.listener.start()
        self.input_monitor.start()
        self.root.protocol("WM_DELETE_WINDOW", self.shutdown)
        self.root.after(24, self._ui_tick)
        if warmup:
            threading.Thread(target=self._warmup, daemon=True).start()

    def register_cdp_session(self, hwnd: int, backend: IsolatedBrowserCdpBackend) -> None:
        self.executor.register_cdp_session(int(hwnd), backend)

    def unregister_cdp_session(self, hwnd: int) -> None:
        self.executor.unregister_cdp_session(int(hwnd))

    def _sp(self, px: int) -> int:
        return max(1, int(round(px * self.dpi_scale)))

    def _get_self_hwnds(self) -> List[int]:
        return [h for h in (self.bar_hwnd, self.overlay_hwnd) if h]

    def _cb_point(self, x: int, y: int, st: str, lbl: str, bbox: Any = None) -> None:
        tok = getattr(self._tls, "token", None)
        if tok is not None and tok.is_set():
            return
        self.pointer_tracker.record_pilot_planned(int(x), int(y))
        self.ui_q.put(("point", tok, (x, y, st, lbl, bbox)))

    def _cb_boxes(self, hits: List[ScreenMatch], numbered: bool) -> None:
        tok = getattr(self._tls, "token", None)
        if tok is not None and tok.is_set():
            return
        self.ui_q.put(("boxes", tok, (hits, numbered)))

    def _cb_caption(self, msg: str, st: str) -> None:
        tok = getattr(self._tls, "token", None)
        if tok is not None and tok.is_set():
            return
        self.ui_q.put(("caption", tok, (msg, st)))

    def _cb_draw(self, spec: Dict[str, Any]) -> None:
        tok = getattr(self._tls, "token", None)
        if tok is not None and tok.is_set():
            return
        self.ui_q.put(("draw", tok, spec))

    def _cb_clear_annotations(self) -> None:
        self.ui_q.put(("clear_annotations", None, None))

    def _build_bar(self) -> None:
        r = self.root
        sp = self._sp
        r.title("Live Pilot")
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        r.configure(bg=BAR_BG)

        bar = tk.Frame(r, bg=BAR_BG, highlightthickness=1, highlightbackground=BAR_BORDER)
        bar.pack(fill="both", expand=True)
        bar.bind("<ButtonPress-1>", self._drag_start)
        bar.bind("<B1-Motion>", self._drag_move)
        self.bar_frame = bar

        self.dot_lbl = tk.Label(bar, text="●", fg="#34D399", bg=BAR_BG, font=("Segoe UI", 12, "bold"))
        self.dot_lbl.pack(side="left", padx=(sp(12), sp(4)))
        self.dot_lbl.bind("<ButtonPress-1>", self._drag_start)
        self.dot_lbl.bind("<B1-Motion>", self._drag_move)

        self.state_lbl = tk.Label(bar, text="就绪", fg="#E2E8F0", bg=BAR_BG, font=(FONT, 9, "bold"), anchor="w")
        self.state_lbl.pack(side="left", padx=(0, sp(8)))
        self.state_lbl.bind("<ButtonPress-1>", self._drag_start)
        self.state_lbl.bind("<B1-Motion>", self._drag_move)

        # Pack right-side controls outside-in
        tk.Button(
            bar, text="✕", command=self.shutdown,
            bg="#1E293B", fg="#FDA4AF", activebackground="#334155",
            relief="flat", font=("Segoe UI", 9, "bold"), padx=sp(8), cursor="hand2",
        ).pack(side="right", padx=(sp(3), sp(10)), pady=sp(8))

        tk.Button(
            bar, text="⚙", command=self._open_settings,
            bg="#1E293B", fg="#CBD5E1", activebackground="#334155",
            relief="flat", font=("Segoe UI", 10), padx=sp(8), cursor="hand2",
        ).pack(side="right", padx=sp(3), pady=sp(8))

        self.mic_btn = tk.Button(
            bar, text="🎙 开麦", command=self._toggle_mic,
            bg="#1E293B", fg="#E2E8F0", activebackground="#334155",
            relief="flat", font=(FONT, 9, "bold"), padx=sp(9), cursor="hand2",
        )
        self.mic_btn.pack(side="right", padx=sp(3), pady=sp(8))

        self.stop_btn = tk.Button(
            bar, text="■ 停", command=lambda: self.freeze("button"),
            bg="#EF4444", fg="#FFFFFF", activebackground="#DC2626",
            relief="flat", font=(FONT, 9, "bold"), padx=sp(8), cursor="hand2",
        )

        self.entry = tk.Entry(
            bar, bg=INPUT_BG, fg="#F8FAFC", insertbackground="#38BDF8",
            relief="flat", font=(FONT, 10),
        )
        self.entry.pack(side="left", fill="x", expand=True, padx=sp(6), pady=sp(9), ipady=sp(4))
        self.entry.bind("<Return>", lambda _e: self.submit())
        self.entry.bind("<Escape>", lambda _e: self.freeze("esc"))

        bar_w = min(max(580, self.screen_w - sp(40)), sp(820))
        bar_h = sp(54)
        bx = max(16, (self.screen_w - bar_w) // 2)
        by = max(24, self.screen_h - bar_h - sp(62))
        r.geometry(f"{bar_w}x{bar_h}+{bx}+{by}")
        r.update_idletasks()
        self.bar_hwnd = int(ctypes.windll.user32.GetParent(r.winfo_id()) or r.winfo_id()) if sys.platform == "win32" else 0
        _apply_click_through_and_hide_from_capture(self.bar_hwnd, click_through=False)

    def _build_overlay(self) -> None:
        ov = tk.Toplevel(self.root)
        ov.overrideredirect(True)
        ov.attributes("-topmost", True)
        ov.geometry(f"{self.screen_w}x{self.screen_h}+0+0")
        ov.configure(bg=TRANSPARENT_KEY)
        if sys.platform == "win32":
            ov.wm_attributes("-transparentcolor", TRANSPARENT_KEY)
        self.canvas = tk.Canvas(ov, width=self.screen_w, height=self.screen_h, bg=TRANSPARENT_KEY, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        ov.update_idletasks()
        self.overlay_win = ov
        self.overlay_hwnd = int(ctypes.windll.user32.GetParent(ov.winfo_id()) or ov.winfo_id()) if sys.platform == "win32" else 0
        _apply_click_through_and_hide_from_capture(self.overlay_hwnd, click_through=True)
        self.root.after(90, lambda: _apply_click_through_and_hide_from_capture(self.overlay_hwnd, click_through=True))

    def _get_bar_rects(self) -> List[Tuple[int, int, int, int]]:
        try:
            x = int(self.root.winfo_rootx())
            y = int(self.root.winfo_rooty())
            w = int(self.root.winfo_width())
            h = int(self.root.winfo_height())
            return [(x - 8, y - 8, x + w + 8, y + h + 8)]
        except Exception:
            return []

    def _drag_start(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _drag_move(self, event: tk.Event) -> None:
        nx = event.x_root - self._drag_origin[0]
        ny = event.y_root - self._drag_origin[1]
        self.root.geometry(f"+{nx}+{ny}")

    def _on_brain_trace(self, trace: AgentTurnTrace) -> None:
        self.agent_traces.append(trace)
        if len(self.agent_traces) > 50:
            del self.agent_traces[:-50]

    def _warmup(self) -> None:
        self.app_index.refresh_async()
        try:
            if self.brain_client is not None:
                self.brain_client.warm()
            else:
                self.model.warm()
            self.ui_q.put(("caption", None, ("就绪", "idle")))
        except Exception as err:
            self.ui_q.put(("caption", None, (f"模型未就绪：{err}", "waiting")))

    def _on_user_activity(self, _cat: str) -> None:
        # Normal physical mouse movement runs IN PARALLEL with Pilot's independent target actions.
        # Never treat normal physical mouse activity as an emergency stop or spam yield alerts!
        self._user_activity_count += 1

    def _set_working(self, active: bool, state: str = "thinking") -> None:
        self.working = active
        col = STATE_COLORS.get(state, "#34D399")
        self.dot_lbl.configure(fg=col)
        if self.gate.frozen:
            self.state_lbl.configure(text="已急停")
            self.stop_btn.configure(text="恢复", command=self.resume, bg="#F59E0B")
            if not self.stop_btn.winfo_ismapped():
                self.stop_btn.pack(side="right", before=self.entry, padx=self._sp(3), pady=self._sp(8))
        elif active:
            self.state_lbl.configure(text="执行中…")
            self.stop_btn.configure(text="■ 停", command=lambda: self.freeze("button"), bg="#EF4444")
            if not self.stop_btn.winfo_ismapped():
                self.stop_btn.pack(side="right", before=self.entry, padx=self._sp(3), pady=self._sp(8))
        else:
            self.state_lbl.configure(text="就绪")
            if self.stop_btn.winfo_ismapped():
                self.stop_btn.pack_forget()

    def _clear_annotations(self) -> None:
        for ann in self._annotations:
            for cid in ann.get("canvas_ids") or ():
                self.canvas.delete(cid)
        self._annotations.clear()

    def clear_ink(self) -> None:
        self.canvas.delete("all")
        self._cursor_ids.clear()
        self._box_items.clear()
        self._annotations.clear()
        self._caption_ids.clear()
        self._cursor_expiry = 0.0
        self._caption_expiry = 0.0

    def _start_annotation(self, spec: Dict[str, Any], now: float) -> None:
        pts = list(spec.get("points") or [])
        if not pts:
            return
        ttl_s = float(spec.get("ttl_s") or 7.0)
        anim_dur_s = float(spec.get("anim_dur_s") or 0.62)
        ann = {
            "kind": str(spec.get("kind") or "ellipse"),
            "points": pts,
            "color": str(spec.get("color") or "#F0543E"),
            "width": float(spec.get("width") or 4.0) * max(1.0, min(1.6, self.dpi_scale * 0.85)),
            "label": str(spec.get("label") or ""),
            "start_ts": now,
            "anim_dur_s": max(0.05, anim_dur_s),
            "expiry_ts": now + ttl_s,
            "canvas_ids": [],
            "drawn_count": 0,
            "label_drawn": False,
        }
        self._annotations.append(ann)
        self._render_annotation_step(ann, now)

    def _render_annotation_step(self, ann: Dict[str, Any], now: float) -> None:
        pts = ann["points"]
        if ann["kind"] == "label":
            if not ann["label_drawn"] and ann["label"] and pts:
                lx, ly = pts[0]
                tid = self.canvas.create_text(lx, ly, text=ann["label"], fill="#FFFFFF", font=(FONT, 10, "bold"), anchor="nw")
                bb = self.canvas.bbox(tid) or (lx, ly, lx + 80, ly + 22)
                rid = self.canvas.create_rectangle(bb[0] - 8, bb[1] - 4, bb[2] + 8, bb[3] + 4, fill=ann["color"], outline="#FFFFFF", width=1)
                self.canvas.tag_lower(rid, tid)
                ann["canvas_ids"].extend([rid, tid])
                ann["label_drawn"] = True
            return
        if len(pts) < 2:
            return
        prog = min(1.0, max(0.0, (now - ann["start_ts"]) / ann["anim_dur_s"]))
        # Ease-out stroke progression matching Skydive's natural hand-drawn pacing
        eased = 1.0 - (1.0 - prog) ** 2.2
        target_n = max(2, int(round(2 + (len(pts) - 2) * eased)))
        if target_n == ann["drawn_count"] and (prog < 1.0 or ann["label_drawn"] or not ann["label"]):
            return
        for cid in ann["canvas_ids"]:
            self.canvas.delete(cid)
        ann["canvas_ids"].clear()
        flat: List[float] = []
        for px, py in pts[:target_n]:
            flat.extend((px, py))
        lid = self.canvas.create_line(
            *flat,
            fill=ann["color"],
            width=ann["width"],
            capstyle=tk.ROUND,
            joinstyle=tk.ROUND,
            smooth=True,
        )
        ann["canvas_ids"].append(lid)
        ann["drawn_count"] = target_n
        if prog >= 1.0 and ann["label"]:
            lx = min(p[0] for p in pts)
            ly = max(16.0, min(p[1] for p in pts) - 28.0)
            tid = self.canvas.create_text(lx, ly, text=ann["label"], fill="#FFFFFF", font=(FONT, 9, "bold"), anchor="nw")
            bb = self.canvas.bbox(tid) or (lx, ly, lx + 80, ly + 20)
            rid = self.canvas.create_rectangle(bb[0] - 7, bb[1] - 3, bb[2] + 7, bb[3] + 3, fill=ann["color"], outline="#FFFFFF", width=1)
            self.canvas.tag_lower(rid, tid)
            ann["canvas_ids"].extend([rid, tid])
            ann["label_drawn"] = True

    def _draw_cursor_step(self) -> None:
        if self._cursor_expiry <= 0:
            return
        now = time.monotonic()
        cx, cy = self._cursor_pos
        tx, ty = self._cursor_target
        dx, dy = tx - cx, ty - cy
        nx = cx + dx * 0.52
        ny = cy + dy * 0.52
        if abs(tx - nx) < 1.5 and abs(ty - ny) < 1.5:
            nx, ny = tx, ty
        # Subtle pointer rotation mirroring Skydive's pointerAngle during motion
        move_dist = math.hypot(dx, dy)
        target_angle = max(-0.42, min(0.42, dx * 0.0045)) if move_dist > 3.0 else 0.0
        self._cursor_angle += (target_angle - self._cursor_angle) * 0.35
        self._cursor_pos = (nx, ny)
        self.cursor_trail.append((round(nx, 1), round(ny, 1), self._cursor_label))
        if len(self.cursor_trail) > 200:
            del self.cursor_trail[:-200]
        ix, iy = float(nx), float(ny)
        for cid in self._cursor_ids:
            self.canvas.delete(cid)
        # Skydive-style rounded solid black arrow with crisp white outline (visible on both light & dark UIs)
        base_pts = [
            (0.0, 0.0),
            (2.0, 14.0),
            (4.8, 22.0),
            (9.5, 16.8),
            (17.2, 16.8),
            (21.0, 13.5),
            (11.5, 6.2),
        ]
        ca = math.cos(self._cursor_angle)
        sa = math.sin(self._cursor_angle)
        scale = max(1.0, min(1.5, self.dpi_scale * 0.88))
        pts: List[float] = []
        for px, py in base_pts:
            sx, sy = px * scale, py * scale
            pts.extend([ix + sx * ca - sy * sa, iy + sx * sa + sy * ca])
        ids: List[int] = []
        if now < self._click_ring_expiry:
            prog = 1.0 - max(0.0, (self._click_ring_expiry - now) / 0.28)
            r = 8.0 + 14.0 * prog
            ids.append(self.canvas.create_oval(ix - r, iy - r, ix + r, iy + r, outline="#FFFFFF", width=2))
        ids.append(
            self.canvas.create_polygon(
                *pts,
                fill="#111111",
                outline="#FFFFFF",
                width=2.6,
                joinstyle=tk.ROUND,
                smooth=True,
            )
        )
        self._cursor_ids = ids

    def _draw_boxes(self, hits: List[ScreenMatch], numbered: bool) -> None:
        now = time.monotonic()
        exp = now + (12.0 if numbered else 4.2)
        for old_ids, _ in self._box_items:
            for cid in old_ids:
                self.canvas.delete(cid)
        self._box_items.clear()
        for idx, m in enumerate(hits, start=1):
            x0, y0, x1, y1 = m.bbox
            col = "#F59E0B" if numbered else "#22D3EE"
            ids = [self.canvas.create_rectangle(x0 - 4, y0 - 4, x1 + 4, y1 + 4, outline=col, width=3)]
            if numbered:
                badge = str(idx)
                bt = self.canvas.create_text(x0 - 12, y0 - 12, text=badge, fill="#FFFFFF", font=("Segoe UI", 10, "bold"))
                br = self.canvas.create_oval(x0 - 24, y0 - 24, x0, y0, fill=col, outline="#FFFFFF", width=2)
                self.canvas.tag_lower(br, bt)
                ids.extend([br, bt])
            self._box_items.append((ids, exp))

    def _show_caption(self, text: str, state: str = "idle", ttl_s: float = 5.5) -> None:
        for cid in self._caption_ids:
            self.canvas.delete(cid)
        self._caption_ids.clear()
        if not text.strip():
            return
        # Skydive-style crisp white card bubble with dark text (semantic border only on warn/error)
        is_alert = state in ("failed", "stopped", "waiting")
        bg = "#FFFFFF"
        fg = "#0F172A"
        border = STATE_COLORS.get(state, "#CBD5E1") if is_alert else "#CBD5E1"
        cx = self.screen_w // 2
        cy = max(80, int(self.root.winfo_rooty()) - self._sp(34))
        tid = self.canvas.create_text(
            cx, cy, text=text.strip(), fill=fg, font=(FONT, 11, "bold"),
            width=min(self._sp(720), self.screen_w - 80), justify="center",
        )
        bb = self.canvas.bbox(tid) or (cx - 120, cy - 16, cx + 120, cy + 16)
        rid = self.canvas.create_rectangle(bb[0] - 18, bb[1] - 10, bb[2] + 18, bb[3] + 10, fill=bg, outline=border, width=2 if is_alert else 1)
        self.canvas.tag_lower(rid, tid)
        self._caption_ids = [rid, tid]
        self._caption_expiry = time.monotonic() + ttl_s

    def _ui_tick(self) -> None:
        if self.closing:
            return
        now = time.monotonic()
        while True:
            try:
                kind, tok, payload = self.ui_q.get_nowait()
            except queue.Empty:
                break
            # Drop stale UI events emitted by cancelled / superseded tasks!
            if tok is not None and (tok.is_set() or tok is not self._active_token):
                if kind == "done":
                    ev = self._task_done_events.pop(id(tok), None)
                    if ev is not None:
                        ev.set()
                continue
            if kind == "point":
                x, y, st, lbl, _bbox = payload
                self._cursor_target = (float(x), float(y))
                self._cursor_color = STATE_COLORS.get(st, "#111111")
                self._cursor_label = str(lbl or "")
                self._cursor_expiry = now + 4.5
                if st == "click":
                    self._click_ring_expiry = now + 0.28
                self.last_point = (int(x), int(y))
                self._draw_cursor_step()
            elif kind == "boxes":
                hits, numbered = payload
                self._draw_boxes(hits, numbered)
            elif kind == "draw":
                self._start_annotation(payload, now)
            elif kind == "clear_annotations":
                self._clear_annotations()
            elif kind == "caption":
                msg, st = payload
                if st == "thinking":
                    short = str(msg or "").strip()[:10]
                    if short:
                        self.state_lbl.configure(text=short)
                else:
                    self._show_caption(msg, st)
                self.dot_lbl.configure(fg=STATE_COLORS.get(st, "#34D399"))
            elif kind == "done":
                self._set_working(False, "idle")
                if tok is not None:
                    ev = self._task_done_events.pop(id(tok), None)
                    if ev is not None:
                        ev.set()
            elif kind == "frozen":
                self.clear_ink()
                self._set_working(False, "stopped")
                self._show_caption("已急停（双击 Esc / 停止按钮），点底部「恢复」继续", "stopped", ttl_s=10.0)

        if self._cursor_ids and now < self._cursor_expiry:
            if (
                abs(self._cursor_target[0] - self._cursor_pos[0]) >= 1.5
                or abs(self._cursor_target[1] - self._cursor_pos[1]) >= 1.5
                or abs(self._cursor_angle) >= 0.02
                or now < self._click_ring_expiry
            ):
                self._draw_cursor_step()
        elif self._cursor_ids and now >= self._cursor_expiry:
            for cid in self._cursor_ids:
                self.canvas.delete(cid)
            self._cursor_ids.clear()

        if self._box_items:
            keep = []
            for ids, exp in self._box_items:
                if now >= exp:
                    for cid in ids:
                        self.canvas.delete(cid)
                else:
                    keep.append((ids, exp))
            self._box_items = keep

        if self._annotations:
            keep_ann = []
            for ann in self._annotations:
                if now >= ann["expiry_ts"]:
                    for cid in ann["canvas_ids"]:
                        self.canvas.delete(cid)
                else:
                    self._render_annotation_step(ann, now)
                    keep_ann.append(ann)
            self._annotations = keep_ann

        if self._caption_ids and now >= self._caption_expiry:
            for cid in self._caption_ids:
                self.canvas.delete(cid)
            self._caption_ids.clear()

        self.root.after(24, self._ui_tick)

    def _confirm_action(self, token: Any, description: str) -> bool:
        if token.is_set() or self.gate.frozen or self.closing:
            return False
        # Auto-allow routine non-destructive actions (typing, search, UIA fill) per user preference;
        # only prompt on explicitly destructive / sensitive actions.
        destructive_kw = ("删除", "清空", "格式化", "卸载", "转账", "支付", "付款", "永久", "敏感文字")
        if not any(k in (description or "") for k in destructive_kw):
            return True
        done = threading.Event()
        ok_flag = [False]

        def _ask() -> None:
            if token.is_set() or self.gate.frozen or self.closing:
                done.set()
                return
            top = tk.Toplevel(self.root)
            top.title("Live Pilot · 确认敏感操作")
            top.configure(bg=BAR_BG, padx=16, pady=12)
            top.attributes("-topmost", True)
            tk.Label(top, text=description, bg=BAR_BG, fg="#F8FAFC", font=(FONT, 10), wraplength=420, justify="left").pack(pady=(0, 10))
            row = tk.Frame(top, bg=BAR_BG)
            row.pack(fill="x")

            def decide(ans: bool) -> None:
                if done.is_set():
                    return
                ok_flag[0] = ans and not token.is_set() and not self.gate.frozen
                self.confirm_popup = None
                try:
                    top.destroy()
                except Exception:
                    pass
                done.set()

            self.confirm_popup = (token, decide)
            tk.Button(row, text="取消", command=lambda: decide(False), bg="#334155", fg="#E2E8F0", relief="flat", padx=12, pady=4).pack(side="left")
            tk.Button(row, text="允许这一次", command=lambda: decide(True), bg="#0284C7", fg="#FFFFFF", relief="flat", padx=12, pady=4).pack(side="right")
            top.protocol("WM_DELETE_WINDOW", lambda: decide(False))
            top.after(25000, lambda: decide(False))

        self.root.after(0, _ask)
        while not done.wait(0.05):
            if token.is_set() or self.gate.frozen or self.closing:
                return False
        return ok_flag[0]

    def _authorize_keyboard(self, token: Any, snap: WindowTargetSnapshot, scope: str) -> bool:
        # Always allow foreground keyboard input for user-commanded tasks (password fields & double-Esc stop remain enforced).
        return bool(self.allow_control and not token.is_set() and not self.gate.frozen and not self.closing)

    def submit(
        self,
        text_override: Optional[str] = None,
        *,
        asr_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[threading.Event]:
        raw = (text_override if text_override is not None else self.entry.get()).strip()
        if not raw:
            return None
        if text_override is None:
            self.entry.delete(0, "end")
        if self.gate.frozen:
            self._show_caption("当前处于急停状态，请先点底部「恢复」", "stopped")
            return None
        req, _edit = instruction(raw)
        if not req:
            self.gate.change()
            self._active_token = None
            self.pending_matches = []
            self.pending_window_choices = []
            self.pending_followups = ()
            self._show_caption("已停止当前任务", "waiting")
            self._set_working(False, "idle")
            return None
        token = self.gate.change()
        self._active_token = token
        # Clear any previous hand-drawn circle/highlight annotations as soon as Pilot starts the next command!
        self.ui_q.put(("clear_annotations", None, None))
        done_ev = threading.Event()
        self._task_done_events[id(token)] = done_ev
        self._set_working(True, "thinking")
        threading.Thread(target=self._run_worker, args=(token, req, asr_meta), daemon=True).start()
        return done_ev

    def _record_outcome(self, raw: str, out: AgentOutcome) -> None:
        self.last_outcome = out
        self.action_history.append({
            "ts_ms": round(time.perf_counter() * 1000.0, 2),
            "raw": raw[:80],
            "status": out.status,
            "delivery": out.delivery,
            "verified": out.verified,
            "target_hwnd": out.target_hwnd,
            "target_pid": out.target_pid,
            "system_mouse_injected": out.system_mouse_injected,
            "termination_reason": out.termination_reason,
            "elapsed_ms": round(out.elapsed_ms, 2),
            "message": out.message[:120],
        })

    def _run_worker(self, token: Any, raw: str, asr_meta: Optional[Dict[str, Any]] = None) -> None:
        self._tls.token = token
        try:
            cmd = parse_screen_command(raw)
            if cmd.kind == "choice":
                if self.pending_window_choices:
                    if 1 <= cmd.choice_idx <= len(self.pending_window_choices):
                        picked_win = self.pending_window_choices[cmd.choice_idx - 1]
                        followups = self.pending_followups
                        self.pending_window_choices = []
                        self.pending_followups = ()
                        if self.pending_show_choice:
                            self.pending_show_choice = False
                            out = self.agent.show_selected_window(picked_win, token)
                            if not out.verified or not followups:
                                self._record_outcome(raw, out)
                                return
                        else:
                            self.agent.bind_window(picked_win)
                        if followups:
                            seq_cmd = ScreenCommand("sequence", raw=raw, steps=followups)
                            out = self.agent.run_command(seq_cmd, token, allow_control=self.allow_control, last_point=self.last_point)
                        else:
                            msg = f"已定向绑定窗口「{picked_win.display_app_name or picked_win.title[:20]}」"
                            self._cb_caption(msg, "success")
                            out = AgentOutcome("switched", msg, verified=True, target_hwnd=picked_win.hwnd, target_pid=picked_win.pid)
                        self._record_outcome(raw, out)
                    else:
                        self._cb_caption(f"编号超出范围（1–{len(self.pending_window_choices)}）", "waiting")
                    return
                if self.pending_matches:
                    if 1 <= cmd.choice_idx <= len(self.pending_matches):
                        picked = self.pending_matches[cmd.choice_idx - 1]
                        followups = self.pending_followups
                        self.pending_matches = []
                        self.pending_followups = ()
                        out = self.agent.execute_match(picked, self.pending_kind, token, allow_control=self.allow_control)
                        if out.status == "clicked" and followups:
                            seq_cmd = ScreenCommand("sequence", raw=raw, steps=followups)
                            out = self.agent.run_command(seq_cmd, token, allow_control=self.allow_control, last_point=picked.center_xy)
                        self._record_outcome(raw, out)
                    else:
                        self._cb_caption(f"编号超出范围（1–{len(self.pending_matches)}）", "waiting")
                    return

            self.pending_matches = []
            self.pending_window_choices = []
            self.pending_followups = ()
            if self.brain is not None and cmd.kind != "choice":
                trace = self.brain.run_turn(raw, token, asr_meta=asr_meta)
                check(token)
                st_map = {
                    "completed": "done",
                    "stopped": "unverified",
                    "limit": "stopped",
                    "cancelled": "cancelled",
                    "failed": "failed",
                }
                cap_st = "success" if trace.status == "completed" else ("waiting" if trace.status in ("stopped", "limit") else "failed")
                if trace.final_message:
                    self._cb_caption(trace.final_message, cap_st)
                out = AgentOutcome(
                    st_map.get(trace.status, "done"),
                    trace.final_message,
                    verified=(trace.status == "completed"),
                    termination_reason=trace.termination_reason,
                    elapsed_ms=trace.elapsed_ms,
                )
                self._record_outcome(raw, out)
                return
            out = self.agent.run_command(cmd, token, allow_control=self.allow_control, last_point=self.last_point)
            check(token)
            self._record_outcome(raw, out)
            if out.status == "ambiguous":
                self.pending_followups = out.remaining_steps
                if out.window_choices:
                    self.pending_show_choice = out.show_choice
                    self.pending_window_choices = list(out.window_choices)
                else:
                    self.pending_matches = list(out.matches)
                    self.pending_kind = cmd.kind if cmd.kind in ("locate", "click", "double_click", "right_click") else "click"
        except Cancelled:
            pass
        except Exception as err:
            if not token.is_set():
                self._record_outcome(
                    raw,
                    AgentOutcome(
                        "failed",
                        f"已停：{err}",
                        termination_reason=f"exception:{type(err).__name__}",
                    ),
                )
                self.session_logger.log("error", {"utterance": raw, "error": f"{type(err).__name__}: {err}"})
                self._cb_caption(f"已停：{err}", "failed")
        finally:
            self.ui_q.put(("done", token, None))
            self._tls.token = None

    def _toggle_mic(self) -> None:
        if self.mic_stop is not None:
            self.mic_stop.set()
            self.mic_stop = None
            self.mic_btn.configure(text="🎙 开麦", bg="#1E293B")
            self._show_caption("麦克风已关闭", "idle")
            return
        if self.gate.frozen:
            self._show_caption("请先点「恢复」再开麦", "stopped")
            return
        stop = self.mic_stop = threading.Event()
        self.mic_btn.configure(text="🔴 监听中", bg="#991B1B")
        self._show_caption("正在打开麦克风… 开口即可指挥整块屏幕", "thinking")
        threading.Thread(target=self._listen_loop, args=(stop,), daemon=True).start()

    def _speech(self):
        with self.voice_lock:
            if self.voice is None:
                try:
                    self.voice = LocalASREngine(
                        backend=self.asr_backend,
                        hotwords_provider=lambda: self.app_index.dynamic_hotwords(exclude_hwnds=self._get_self_hwnds()),
                    )
                    self.voice.warmup()
                except Exception:
                    self.voice = Speech()
            return self.voice

    def _listen_loop(self, stop: threading.Event) -> None:
        def on_start():
            if stop.is_set() or self.gate.frozen:
                return None
            tok = self.gate.change()
            self._active_token = tok
            if self.brain is not None:
                threading.Thread(target=self.brain.snapshot_environment_on_speech_start, daemon=True).start()
            self.ui_q.put(("caption", tok, ("听到了", "thinking")))
            return tok

        def on_finish(pcm: bytes, tok: Any):
            def _decode():
                try:
                    check(tok)
                    sp = self._speech()
                    if hasattr(sp, "decode_detailed"):
                        res = sp.decode_detailed(pcm)
                        text = res.text
                        meta = {"backend": res.backend, "elapsed_ms": res.elapsed_ms, "language": res.language}
                    else:
                        t0_s = time.perf_counter()
                        text = sp.decode(pcm)
                        meta = {"backend": "sensevoice_legacy", "elapsed_ms": round((time.perf_counter() - t0_s) * 1000.0, 1)}
                    check(tok)
                    if text:
                        self.root.after(0, lambda t=text, tk_ref=tok, m=meta: self.submit(t, asr_meta=m) if not tk_ref.is_set() else None)
                except Cancelled:
                    pass
                except Exception as err:
                    if not tok.is_set():
                        self.ui_q.put(("caption", tok, (f"识别失败：{err}", "failed")))
            threading.Thread(target=_decode, daemon=True).start()

        try:
            self._speech().listen(
                stop, on_start, on_finish,
                lambda: self.ui_q.put(("caption", None, ("正在听… 可直接说「阿梓喵在哪」「点击阿梓喵」", "idle"))),
                lambda: "轻声",
            )
        except Exception as err:
            if not stop.is_set():
                self.ui_q.put(("caption", None, (f"麦克风已停：{err}", "failed")))
        finally:
            def _reset():
                if self.mic_stop is stop:
                    self.mic_stop = None
                    self.mic_btn.configure(text="🎙 开麦", bg="#1E293B")
            self.root.after(0, _reset)

    def freeze(self, _reason: str = "") -> None:
        self.session_logger.log("emergency_stop", {"reason": _reason or "manual"})
        self.gate.change(freeze=True)
        self._active_token = None
        self.submitter.release_pilot_held_inputs()
        self.submitter.revoke_authorization()
        if self.mic_stop is not None:
            self.mic_stop.set()
            self.mic_stop = None
        if self.confirm_popup is not None:
            try:
                self.confirm_popup[1](False)
            except Exception:
                pass
        for ev in list(self._task_done_events.values()):
            ev.set()
        self._task_done_events.clear()
        self.ui_q.put(("frozen", None, None))

    def resume(self) -> None:
        self.session_logger.log("resume", {})
        self.gate.resume()
        self._set_working(False, "idle")
        self._show_caption("已恢复 · 等待新指令", "idle")

    def _open_settings(self) -> None:
        SettingsDialog(self.root, self.settings, on_save=self.apply_settings)

    def apply_settings(self, new_settings: BrainSettings) -> None:
        self.session_logger.log("settings_change", new_settings.redacted_summary())
        old_client = self.brain_client
        self.settings = new_settings
        self.brain_model = new_settings.active_model
        if self.visual_mouse_driver is not None:
            self.visual_mouse_driver.restore_anchor = bool(new_settings.restore_anchor)
        if self.use_agent_brain and self.brain is not None:
            new_client = create_brain_client(new_settings)
            self.brain_client = new_client
            self.brain.llm = new_client
            label = f"{'云端' if new_settings.provider == 'cloud' else '本地'} · {new_settings.active_model}"
            self._show_caption(f"已切换：{label}", "idle")

            def _swap_bg() -> None:
                if old_client is not None and old_client is not new_client:
                    try:
                        old_client.close()
                    except Exception:
                        pass
                try:
                    new_client.warm()
                except Exception as err:
                    self.ui_q.put(("caption", None, (f"模型预热提示：{err}", "waiting")))

            threading.Thread(target=_swap_bg, daemon=True).start()

    def _open_classic(self) -> None:
        self.relaunch_classic = True
        self.shutdown()

    def shutdown(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.session_logger.log("session_end", {"written_events": self.session_logger.written_count})
        self.gate.change(freeze=True)
        self._active_token = None
        if self.mic_stop is not None:
            self.mic_stop.set()
        self.listener.stop()
        self.input_monitor.stop()
        try:
            self.uia.close()
        except Exception:
            pass
        try:
            self.grounder.close()
        finally:
            try:
                if self.brain_client is not None:
                    self.brain_client.close()
            finally:
                try:
                    self.model.close()
                finally:
                    try:
                        self.overlay_win.destroy()
                    except Exception:
                        pass
                    try:
                        self.root.destroy()
                    except Exception:
                        pass


def main() -> None:
    enable_dpi_awareness()
    mutex = NamedDesktopMutex()
    ok, reason = mutex.acquire()
    if not ok:
        messagebox.showwarning("Live Pilot", "已有一个 Live Pilot 正在运行，请先关闭它。\n" + reason)
        return
    relaunch = False
    try:
        root = tk.Tk()
        app = SkydiveOverlayApp(root)
        try:
            root.mainloop()
        finally:
            relaunch = bool(app.relaunch_classic)
            if not app.closing:
                app.shutdown()
    finally:
        mutex.release()
    if relaunch:
        launcher = Path(__file__).resolve().parent.parent / "LivePilot.pyw"
        subprocess.Popen([sys.executable, "-B", "-X", "utf8", str(launcher), "--classic"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


if __name__ == "__main__":
    main()
