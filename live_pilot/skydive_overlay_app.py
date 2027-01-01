# Portions of the Windows overlay are adapted from MiG-NJU/MiniSkydive
# (windows/miniskydive_win.py, Apache-2.0). Live Pilot contributors modified
# the overlay to render an independent pointer and integrate task feedback.
# See THIRD_PARTY_NOTICES.md for the upstream reference and LICENSE for terms.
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
import os
import queue
import re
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
from .assistant_local import Cancelled, Gate, LocalModel, check, instruction
from .cloud_brain import BrainSettings, create_brain_client, load_settings
from .desktop_state import DesktopStateTracker
from .explorer_uia import ExplorerUiaWorker
from .grounding import LocalFastGrounder
from .independent_input import DirectWindowMessageDriver, IsolatedBrowserCdpBackend
from .input_monitor import PhysicalInputMonitor, PointerStateTracker
from .phase1c2_controller import NamedDesktopMutex
from .pilot_cursor_engine import PilotCursorMotion, POINTER_TRIANGLE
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
    register_overlay_hwnd,
    unregister_overlay_hwnd,
)
from .session_logger import SessionLogger
from .settings_dialog import SettingsDialog
from .task_controller import UnifiedInputSubmitter
from .tool_registry import CORE_TOOL_NAMES, ToolRegistry, build_default_tool_registry
from .visual_mouse import SkydiveVisualMouseDriver
from .win11_fluent import (
    FluentButton,
    FluentTheme,
    apply_win11_window_style,
    build_fluent_theme,
    render_fluent_caption_rgba,
    render_rounded_surface_image,
)

TRANSPARENT_KEY = "#010203"
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
LWA_COLORKEY = 0x00000001

FONT = "Microsoft YaHei UI"
_DEFAULT_THEME = build_fluent_theme(mode="auto")
BAR_BG = _DEFAULT_THEME.surface
BAR_BORDER = _DEFAULT_THEME.surface_border
INPUT_BG = _DEFAULT_THEME.input_bg

STATE_COLORS = dict(_DEFAULT_THEME.state_colors)


def _apply_click_through_and_hide_from_capture(hwnd: int, *, click_through: bool) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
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
        # Keep overlay visible to user screenshots/recordings (WDA_NONE);
        # screen_agent.capture_screen() temporarily applies WDA_EXCLUDEFROMCAPTURE during its own grab.
        return register_overlay_hwnd(hwnd, default_visible=True)
    except Exception:
        return False


def is_process_elevated() -> bool:
    """Return True if the current Windows process already runs with Administrator privileges."""
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def build_elevated_restart_command(
    argv: Optional[List[str]] = None,
    *,
    executable: Optional[str] = None,
    script_path: Optional[Path] = None,
) -> Tuple[str, str, str]:
    """Build `(exe, params, cwd)` for UAC `ShellExecuteW(..., 'runas', ...)` restart."""
    launcher = Path(script_path) if script_path is not None else (Path(__file__).resolve().parent.parent / "LivePilot.pyw")
    exe_path = Path(executable or sys.executable)
    if exe_path.name.lower() == "python.exe":
        pyw = exe_path.with_name("pythonw.exe")
        if pyw.exists():
            exe_path = pyw
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    extra_args = [str(a) for a in raw_argv if str(a) and str(a) != "--wait-mutex"]
    extra_args.append("--wait-mutex")
    if getattr(sys, "frozen", False) and executable is None:
        params = subprocess.list2cmdline(extra_args)
        cwd = str(exe_path.parent)
    else:
        cmd_args = ["-B", "-X", "utf8", str(launcher), *extra_args]
        params = subprocess.list2cmdline(cmd_args)
        cwd = str(launcher.parent)
    return str(exe_path), params, cwd


def launch_elevated_restart(
    shell_execute_fn: Optional[Any] = None,
    *,
    argv: Optional[List[str]] = None,
    executable: Optional[str] = None,
    script_path: Optional[Path] = None,
) -> bool:
    """Request UAC elevation via `ShellExecuteW(..., 'runas', ...)`. Returns True iff launch succeeded (> 32)."""
    if sys.platform != "win32" and shell_execute_fn is None:
        return False
    exe, params, cwd = build_elevated_restart_command(argv=argv, executable=executable, script_path=script_path)
    try:
        fn = shell_execute_fn if shell_execute_fn is not None else ctypes.windll.shell32.ShellExecuteW
        ret = fn(None, "runas", exe, params, cwd, 1)
        return int(ret or 0) > 32
    except Exception:
        return False


def _trace_has_elevated_blocked(trace: Any) -> bool:
    if trace is None:
        return False
    if "elevated_blocked" in str(getattr(trace, "termination_reason", "") or ""):
        return True
    for st in getattr(trace, "steps", None) or ():
        if isinstance(st, dict) and str(st.get("status") or "") == "elevated_blocked":
            return True
    return False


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
        instance_mode: str = "desktop",
        log_dir: Optional[Path] = None,
        instance_guard: Optional[Any] = None,
    ) -> None:
        self.root = root
        self.instance_mode = str(instance_mode or "desktop")
        self.instance_guard = instance_guard
        if self.instance_mode == "isolated_test":
            install_hooks = False
            start_esc_listener = False
            if log_dir is None:
                import tempfile
                log_dir = Path(tempfile.gettempdir()) / "live_pilot_isolated_test_logs"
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
        self.settings: BrainSettings = load_settings()
        if asr_backend == "auto" and getattr(self.settings, "asr_backend", ""):
            self.asr_backend = str(self.settings.asr_backend)
        else:
            self.asr_backend = asr_backend
        self.session_logger = SessionLogger(log_dir=log_dir, instance_mode=self.instance_mode)
        if self.instance_guard is not None and hasattr(self.instance_guard, "update_state"):
            self.instance_guard.update_state(session_id=self.session_logger.session_id)
        from .conversation_state import ConversationStateManager
        self.conversation_state = ConversationStateManager()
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
        self._popup_hwnds: set[int] = set()

        # Non-private observability telemetry
        self.cursor_trail: List[Tuple[float, float, str]] = []
        self.last_outcome: Optional[AgentOutcome] = None
        self.action_history: List[Dict[str, Any]] = []
        self._task_done_events: Dict[int, threading.Event] = {}
        self._user_activity_count = 0

        # Animated overlay state (Pilot refined dart cursor + real-time velocity-aware motion)
        self._cursor_ids: List[int] = []
        self._aa_cursor_win: Optional[Any] = None
        self._aa_cursor_ok: bool = False
        self._aa_cursor_cache_key: Any = None
        self._cursor_last_render_key: Any = None
        self._cursor_pos = (self.screen_w * 0.5, self.screen_h * 0.5)
        self._cursor_target = self._cursor_pos
        self._cursor_angle = 0.0
        self._cursor_motion = PilotCursorMotion(*self._cursor_pos)
        self._cursor_color = "#111111"
        self._cursor_label = ""
        self._cursor_expiry = 0.0
        self._click_ring_expiry = 0.0
        self._box_items: List[Tuple[List[int], float]] = []
        self._annotations: List[Dict[str, Any]] = []
        self._caption_ids: List[int] = []
        self._caption_expiry = 0.0
        self._aa_caption_win: Optional[Any] = None
        self._aa_caption_state: Optional[Dict[str, Any]] = None
        self._theme: FluentTheme = build_fluent_theme(mode="auto")
        self._bar_collapsed: bool = False
        self._placeholder_text: str = "说点什么，或直接输入指令…"
        self._entry_has_placeholder: bool = False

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
            self.state_tracker = DesktopStateTracker()
            self.visual_mouse_driver: Optional[SkydiveVisualMouseDriver] = (
                SkydiveVisualMouseDriver(
                    gate=self.gate,
                    input_monitor=self.input_monitor,
                    on_point=self._cb_point,
                    idle_wait_s=0.75,
                    restore_anchor=bool(self.settings.restore_anchor),
                    event_logger=self.session_logger,
                    get_exclude_hwnds=self._get_self_hwnds,
                    get_expected_target=self._get_expected_pointer_target,
                    on_self_occlusion=self._dodge_bar_from_point,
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
                state_tracker=self.state_tracker,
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
                state_tracker=self.state_tracker,
                auto_observe_after_action=self.settings.auto_observe_after_action,
                conversation_state=self.conversation_state,
                gate=self.gate,
            )
            self.session_logger.log("session_start", {
                "settings": self.settings.redacted_summary(),
                "screen": [self.screen_w, self.screen_h],
                "dpi_scale": round(self.dpi_scale, 3),
                "visual_mouse": self.use_visual_mouse,
                "pointer_driver": "skydive_sendinput" if self.use_visual_mouse else "none",
                "restore_anchor": bool(self.settings.restore_anchor),
            })

        if start_esc_listener:
            self.listener.start()
        self.input_monitor.start()
        self.root.protocol("WM_DELETE_WINDOW", self.shutdown)
        self.root.after(16, self._ui_tick)
        if warmup:
            threading.Thread(target=self._warmup, daemon=True).start()

    def register_cdp_session(self, hwnd: int, backend: IsolatedBrowserCdpBackend) -> None:
        self.executor.register_cdp_session(int(hwnd), backend)

    def unregister_cdp_session(self, hwnd: int) -> None:
        self.executor.unregister_cdp_session(int(hwnd))

    def _sp(self, px: int) -> int:
        return max(1, int(round(px * self.dpi_scale)))

    def _get_self_hwnds(self) -> List[int]:
        hwnds: List[int] = []
        for h in (getattr(self, "bar_hwnd", 0), getattr(self, "overlay_hwnd", 0)):
            if h:
                hwnds.append(int(h))
        aa_cur = getattr(self, "_aa_cursor_win", None)
        if aa_cur is not None:
            ah = int(getattr(aa_cur, "hwnd", 0) or 0)
            if ah:
                hwnds.append(ah)
        aa_cap = getattr(self, "_aa_caption_win", None)
        if aa_cap is not None:
            ch = int(getattr(aa_cap, "hwnd", 0) or 0)
            if ch:
                hwnds.append(ch)
        for ann in getattr(self, "_annotations", ()) or ():
            for k in ("aa_stroke_win", "aa_label_win"):
                w = ann.get(k)
                wh = int(getattr(w, "hwnd", 0) or 0) if w is not None else 0
                if wh:
                    hwnds.append(wh)
        for ph in getattr(self, "_popup_hwnds", ()) or ():
            if ph:
                hwnds.append(int(ph))
        return list(dict.fromkeys(hwnds))

    def _get_expected_pointer_target(self, x: Optional[int] = None, y: Optional[int] = None) -> Tuple[int, int]:
        """Return `(expected_hwnd, expected_pid)` bound to `(x, y)` in the current decision frame (excluding Pilot).

        Uses capture-time Z-order window ownership at `(x, y)` so clicking a visible non-foreground window
        (e.g. freshly opened browser when Desktop Shell holds focus, or split-screen collaboration) succeeds
        while still strictly blocking third-party popups that appeared AFTER frame capture!
        """
        excl = set(self._get_self_hwnds())
        tracker = getattr(self, "state_tracker", None)
        obs = getattr(tracker, "last_observed", None) if tracker is not None else None
        if obs is not None:
            if x is not None and y is not None and hasattr(obs, "expected_window_at"):
                eh, ep = obs.expected_window_at(int(x), int(y), exclude_hwnds=excl, exclude_pid=os.getpid())
                if eh > 0:
                    return (eh, ep)
            oh = int(getattr(obs, "fg_hwnd", 0) or 0)
            op = int(getattr(obs, "fg_pid", 0) or 0)
            if oh > 0 and oh not in excl:
                return (oh, op)
        active = getattr(getattr(self, "agent", None), "active_target", None)
        if active is not None:
            ah = int(getattr(active, "hwnd", 0) or 0)
            ap = int(getattr(active, "pid", 0) or 0)
            if ah > 0 and ah not in excl:
                return (ah, ap)
        return (0, 0)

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

    def _bind_fluent_hover(
        self,
        widget: tk.Widget,
        *,
        bg_idle: str,
        bg_hover: str,
        fg_idle: Optional[str] = None,
        fg_hover: Optional[str] = None,
        state_fn: Optional[Any] = None,
    ) -> None:
        def _enter(_e: Any) -> None:
            if state_fn is not None:
                bi, bh, fi, fh = state_fn()
            else:
                bi, bh, fi, fh = bg_idle, bg_hover, fg_idle, fg_hover
            kw: Dict[str, Any] = {"bg": bh}
            if fh is not None:
                kw["fg"] = fh
            try:
                widget.configure(**kw)
            except Exception:
                pass

        def _leave(_e: Any) -> None:
            if state_fn is not None:
                bi, bh, fi, fh = state_fn()
            else:
                bi, bh, fi, fh = bg_idle, bg_hover, fg_idle, fg_hover
            kw: Dict[str, Any] = {"bg": bi}
            if fi is not None:
                kw["fg"] = fi
            try:
                widget.configure(**kw)
            except Exception:
                pass

        widget.bind("<Enter>", _enter)
        widget.bind("<Leave>", _leave)

    def _set_entry_placeholder(self) -> None:
        try:
            if self.entry.get():
                return
            self._entry_has_placeholder = True
            self.entry.configure(fg=self._theme.text_placeholder)
            self.entry.insert(0, self._placeholder_text)
        except Exception:
            pass

    def _clear_entry_placeholder(self) -> None:
        try:
            if self._entry_has_placeholder:
                self._entry_has_placeholder = False
                self.entry.delete(0, "end")
                self.entry.configure(fg=self._theme.text_primary)
        except Exception:
            pass

    def _on_entry_focus_in(self, _e: Any = None) -> None:
        self._clear_entry_placeholder()
        self._entry_focused = True
        redraw = getattr(self, "_redraw_entry_box", None)
        if callable(redraw):
            redraw()

    def _on_entry_focus_out(self, _e: Any = None) -> None:
        self._entry_focused = False
        redraw = getattr(self, "_redraw_entry_box", None)
        if callable(redraw):
            redraw()
        self._set_entry_placeholder()

    def _toggle_bar_collapse(self) -> None:
        self._bar_collapsed = not bool(getattr(self, "_bar_collapsed", False))
        sp = self._sp
        th = self._theme
        try:
            cx = int(self.root.winfo_x()) + int(self.root.winfo_width()) // 2
            bottom_y = int(self.root.winfo_y()) + int(self.root.winfo_height())
        except Exception:
            cx = self.screen_w // 2
            bottom_y = self.screen_h - sp(60)
        if self._bar_collapsed:
            if self.entry_wrap.winfo_ismapped():
                self.entry_wrap.pack_forget()
            if self.settings_btn.winfo_ismapped():
                self.settings_btn.pack_forget()
            self.collapse_btn.configure(text=th.glyph("expand"))
            new_w = min(sp(272), self.screen_w - sp(32))
            new_h = sp(44)
        else:
            self.collapse_btn.configure(text=th.glyph("collapse"))
            if not self.settings_btn.winfo_ismapped():
                self.settings_btn.pack(side="right", before=self.collapse_btn, padx=sp(2), pady=sp(7))
            if not self.entry_wrap.winfo_ismapped():
                self.entry_wrap.pack(side="left", fill="x", expand=True, padx=(sp(6), sp(6)), pady=sp(7))
            new_w = min(max(sp(460), min(sp(610), self.screen_w - sp(40))), sp(640))
            new_h = sp(48)
        nx = max(12, min(self.screen_w - new_w - 12, cx - new_w // 2))
        ny = max(12, min(self.screen_h - new_h - 12, bottom_y - new_h))
        self.root.geometry(f"{new_w}x{new_h}+{nx}+{ny}")
        self._reposition_aa_caption()

    def _build_bar(self) -> None:
        r = self.root
        sp = self._sp
        th = self._theme
        r.title("Live Pilot")
        r.overrideredirect(True)
        r.attributes("-topmost", True)
        try:
            r.attributes("-alpha", th.window_alpha)
        except Exception:
            pass
        r.configure(bg=th.surface)

        bar = tk.Frame(r, bg=th.surface, highlightthickness=0, bd=0)
        bar.pack(fill="both", expand=True)
        bar.bind("<ButtonPress-1>", self._drag_start)
        bar.bind("<B1-Motion>", self._drag_move)
        self.bar_frame = bar

        self.dot_lbl = tk.Label(
            bar, text="●", fg=th.state_colors["idle"], bg=th.surface, font=("Segoe UI", 9),
        )
        self.dot_lbl.pack(side="left", padx=(sp(13), sp(4)))
        self.dot_lbl.bind("<ButtonPress-1>", self._drag_start)
        self.dot_lbl.bind("<B1-Motion>", self._drag_move)

        self.state_lbl = tk.Label(
            bar, text="就绪", fg=th.text_secondary, bg=th.surface, font=(th.ui_font, 9), anchor="w",
        )
        self.state_lbl.pack(side="left", padx=(0, sp(4)))
        self.state_lbl.bind("<ButtonPress-1>", self._drag_start)
        self.state_lbl.bind("<B1-Motion>", self._drag_move)

        # Right-side Win11 Fluent rounded chrome buttons (outside-in)
        btn_h = sp(32)
        btn_r = sp(6)
        icon_px = sp(13)
        icon_px_sm = sp(11.5)
        txt_px = sp(12)

        self.close_btn = FluentButton(
            bar, text=th.glyph("close"), command=self.shutdown,
            bg=th.btn_bg, hover_bg=th.close_hover_bg, active_bg=th.close_hover_bg,
            fg=th.btn_muted_fg, hover_fg=th.close_hover_fg,
            parent_bg=th.surface, radius=btn_r, padx=sp(10), pady=sp(6),
            min_w=sp(32), min_h=btn_h, font_size_px=icon_px_sm,
            icon_font_path=th.icon_font_path, is_icon=True,
        )
        self.close_btn.pack(side="right", padx=(sp(2), sp(8)), pady=sp(7))

        self.collapse_btn = FluentButton(
            bar, text=th.glyph("collapse"), command=self._toggle_bar_collapse,
            bg=th.btn_bg, hover_bg=th.btn_hover, active_bg=th.btn_active,
            fg=th.btn_muted_fg, hover_fg=th.btn_fg,
            parent_bg=th.surface, radius=btn_r, padx=sp(9), pady=sp(6),
            min_w=sp(30), min_h=btn_h, font_size_px=icon_px_sm,
            icon_font_path=th.icon_font_path, is_icon=True,
        )
        self.collapse_btn.pack(side="right", padx=sp(1), pady=sp(7))

        self.settings_btn = FluentButton(
            bar, text=th.glyph("settings"), command=self._open_settings,
            bg=th.btn_bg, hover_bg=th.btn_hover, active_bg=th.btn_active,
            fg=th.btn_muted_fg, hover_fg=th.btn_fg,
            parent_bg=th.surface, radius=btn_r, padx=sp(9), pady=sp(6),
            min_w=sp(32), min_h=btn_h, font_size_px=icon_px,
            icon_font_path=th.icon_font_path, is_icon=True,
        )
        self.settings_btn.pack(side="right", padx=sp(1), pady=sp(7))

        self.mic_btn = FluentButton(
            bar, text=th.glyph("mic"), command=self._toggle_mic,
            bg=th.btn_bg, hover_bg=th.btn_hover, active_bg=th.btn_active,
            fg=th.btn_fg, hover_fg=th.accent,
            parent_bg=th.surface, radius=btn_r, padx=sp(10), pady=sp(6),
            min_w=sp(32), min_h=btn_h, font_size_px=icon_px,
            icon_font_path=th.icon_font_path, is_icon=True,
            state_fn=lambda: (
                (th.mic_active_bg, th.mic_active_hover, th.mic_active_fg, th.mic_active_fg)
                if self.mic_stop is not None
                else (th.btn_bg, th.btn_hover, th.btn_fg, th.accent)
            ),
        )
        self.mic_btn.pack(side="right", padx=sp(2), pady=sp(7))

        self.stop_btn = FluentButton(
            bar, text="■ 停止", command=lambda: self.freeze("button"),
            bg=th.stop_bg, hover_bg=th.stop_hover, active_bg=th.stop_hover,
            fg=th.stop_fg, hover_fg=th.stop_hover_fg,
            parent_bg=th.surface, radius=btn_r, padx=sp(11), pady=sp(5),
            min_h=btn_h, font_size_px=txt_px,
            state_fn=lambda: (
                (th.resume_bg, th.resume_hover, th.resume_fg, th.resume_fg)
                if self.gate.frozen
                else (th.stop_bg, th.stop_hover, th.stop_fg, th.stop_hover_fg)
            ),
        )

        # Shown ONLY when Windows UIPI blocks interaction with an elevated (Administrator) window.
        self.admin_btn = FluentButton(
            bar, text="提权重启", command=self._restart_as_admin,
            bg=th.admin_bg, hover_bg=th.admin_hover, active_bg=th.admin_hover,
            fg=th.admin_fg, hover_fg=th.admin_fg,
            parent_bg=th.surface, radius=btn_r, padx=sp(11), pady=sp(5),
            min_h=btn_h, font_size_px=txt_px,
        )

        # Center Win11 Fluent rounded input box with 2px bottom focus accent bar + inline rounded send icon
        self._entry_focused = False
        box_h = sp(34)
        entry_canvas = tk.Canvas(bar, height=box_h, bg=th.surface, bd=0, highlightthickness=0)
        entry_canvas.pack(side="left", fill="x", expand=True, padx=(sp(6), sp(6)), pady=sp(7))
        self.entry_wrap = entry_canvas

        entry_row = tk.Frame(entry_canvas, bg=th.input_bg, bd=0)
        self.send_btn = FluentButton(
            entry_row, text=th.glyph("send"), command=self.submit,
            bg=th.input_bg, hover_bg=th.btn_hover, active_bg=th.btn_active,
            fg=th.btn_muted_fg, hover_fg=th.accent,
            parent_bg=th.input_bg, radius=sp(5), padx=sp(7), pady=sp(4),
            min_w=sp(26), min_h=sp(24), font_size_px=icon_px_sm,
            icon_font_path=th.icon_font_path, is_icon=True,
        )
        self.send_btn.pack(side="right", padx=(sp(2), 0))

        self.entry = tk.Entry(
            entry_row, bg=th.input_bg, fg=th.text_primary, insertbackground=th.accent,
            relief="flat", bd=0, highlightthickness=0, font=(th.ui_font, 10),
        )
        self.entry.pack(side="left", fill="x", expand=True, padx=(sp(4), sp(2)))
        self.entry.bind("<Return>", lambda _e: self.submit())
        self.entry.bind("<Escape>", lambda _e: self.freeze("esc"))
        self.entry.bind("<FocusIn>", self._on_entry_focus_in)
        self.entry.bind("<FocusOut>", self._on_entry_focus_out)
        self.entry.bind("<KeyPress>", lambda _e: self._clear_entry_placeholder())
        self._set_entry_placeholder()

        _ebg_id = entry_canvas.create_image(0, 0, anchor="nw")
        _erow_id = entry_canvas.create_window(sp(6), box_h // 2 - 1, anchor="w", window=entry_row)
        self._entry_bg_photo: Any = None

        def _redraw_entry_box(_e: Any = None) -> None:
            from PIL import ImageTk as _ImgTk
            cw = entry_canvas.winfo_width()
            ch = entry_canvas.winfo_height()
            if cw < 24 or ch < 12:
                return
            img = render_rounded_surface_image(
                cw, ch,
                bg_hex=th.input_bg,
                parent_bg_hex=th.surface,
                border_hex=th.input_border,
                accent_bottom_hex=th.input_underline_focus if self._entry_focused else th.input_underline_idle,
                accent_bottom_px=max(2, sp(2)) if self._entry_focused else 1,
                radius=sp(6),
                ss=2,
            )
            self._entry_bg_photo = _ImgTk.PhotoImage(img)
            entry_canvas.itemconfigure(_ebg_id, image=self._entry_bg_photo)
            entry_canvas.coords(_erow_id, sp(6), ch // 2 - 1)
            entry_canvas.itemconfigure(_erow_id, width=max(40, cw - sp(12)), height=max(16, ch - sp(8)))

        self._redraw_entry_box = _redraw_entry_box
        entry_canvas.bind("<Configure>", _redraw_entry_box)

        bar_w = min(max(sp(460), min(sp(610), self.screen_w - sp(40))), sp(640))
        bar_h = sp(48)
        bx = max(16, (self.screen_w - bar_w) // 2)
        by = max(24, self.screen_h - bar_h - sp(60))
        r.geometry(f"{bar_w}x{bar_h}+{bx}+{by}")
        r.update_idletasks()
        self.bar_hwnd = int(ctypes.windll.user32.GetParent(r.winfo_id()) or r.winfo_id()) if sys.platform == "win32" else 0
        _apply_click_through_and_hide_from_capture(self.bar_hwnd, click_through=False)
        apply_win11_window_style(self.bar_hwnd, th)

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
        # P2 Path A: Initialize per-pixel alpha AA cursor sprite window (graceful fallback to Tk Canvas on failure)
        if sys.platform == "win32":
            try:
                from .aa_overlay import LayeredAlphaSpriteWindow, render_aa_cursor_bgra_cached
                aa_win = LayeredAlphaSpriteWindow(self.overlay_hwnd)
                if aa_win.available:
                    self._aa_cursor_win = aa_win
                    self._aa_cursor_ok = True
                    # Prewarm neutral pose cache once at init so first live motion frame has zero 4x SS hitch
                    try:
                        scale0 = max(1.25, min(1.85, self.dpi_scale * 1.2))
                        render_aa_cursor_bgra_cached(angle_rad=0.0, scale=scale0, click_ring_prog=None, ss=4)
                    except Exception:
                        pass
                aa_cap = LayeredAlphaSpriteWindow(self.overlay_hwnd)
                if aa_cap.available:
                    self._aa_caption_win = aa_cap
            except Exception:
                self._aa_cursor_win = None
                self._aa_cursor_ok = False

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
        self._reposition_aa_caption()

    def _on_brain_trace(self, trace: AgentTurnTrace) -> None:
        self.agent_traces.append(trace)
        if len(self.agent_traces) > 50:
            del self.agent_traces[:-50]

    def _warmup(self) -> None:
        self.app_index.refresh_async()
        if not self.closing:
            try:
                self.uia.warmup()
            except Exception:
                pass  # Retry lazily on the first tool call.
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
        th = getattr(self, "_theme", _DEFAULT_THEME)
        col = th.state_colors.get(state, th.accent)
        self.dot_lbl.configure(fg=col)
        anchor = getattr(self, "entry_wrap", None) if not getattr(self, "_bar_collapsed", False) else None
        if anchor is None and not getattr(self, "_bar_collapsed", False):
            anchor = getattr(self, "entry", None)
        pack_kw: Dict[str, Any] = {"side": "right", "padx": self._sp(3), "pady": self._sp(7)}
        if anchor is not None and anchor.winfo_ismapped():
            pack_kw["before"] = anchor
        if self.gate.frozen:
            self.state_lbl.configure(text="已急停")
            self.stop_btn.configure(
                text="▶ 恢复", command=self.resume,
                bg=th.resume_bg, fg=th.resume_fg,
                activebackground=th.resume_hover, activeforeground=th.resume_fg,
            )
            if not self.stop_btn.winfo_ismapped():
                self.stop_btn.pack(**pack_kw)
        elif active:
            self.state_lbl.configure(text="执行中…")
            self.stop_btn.configure(
                text="■ 停止", command=lambda: self.freeze("button"),
                bg=th.stop_bg, fg=th.stop_fg,
                activebackground=th.stop_hover, activeforeground=th.stop_hover_fg,
            )
            if not self.stop_btn.winfo_ismapped():
                self.stop_btn.pack(**pack_kw)
        else:
            self.state_lbl.configure(text="就绪")
            if self.stop_btn.winfo_ismapped():
                self.stop_btn.pack_forget()

    def _destroy_annotation_visuals(self, ann: Dict[str, Any]) -> None:
        for cid in ann.get("canvas_ids") or ():
            try:
                self.canvas.delete(cid)
            except Exception:
                pass
        if isinstance(ann.get("canvas_ids"), list):
            ann["canvas_ids"].clear()
        for key in ("aa_stroke_win", "aa_label_win"):
            w = ann.pop(key, None)
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass

    def _clear_annotations(self) -> None:
        for ann in self._annotations:
            self._destroy_annotation_visuals(ann)
        self._annotations.clear()

    def clear_ink(self) -> None:
        self._clear_annotations()
        self.canvas.delete("all")
        self._hide_cursor()
        self._box_items.clear()
        self._caption_ids.clear()
        self._caption_expiry = 0.0
        self._hide_aa_caption()

    def _start_annotation(self, spec: Dict[str, Any], now: float) -> None:
        pts = list(spec.get("points") or [])
        if not pts:
            return
        ttl_s = float(spec.get("ttl_s") or 7.0)
        anim_dur_s = float(spec.get("anim_dur_s") or 0.62)
        aa_stroke_win = None
        aa_label_win = None
        if self._aa_cursor_ok:
            try:
                from .aa_overlay import LayeredAlphaSpriteWindow
                if str(spec.get("kind") or "ellipse") != "label":
                    w = LayeredAlphaSpriteWindow()
                    if w.available:
                        aa_stroke_win = w
                    else:
                        w.close()
                if str(spec.get("label") or ""):
                    wl = LayeredAlphaSpriteWindow()
                    if wl.available:
                        aa_label_win = wl
                    else:
                        wl.close()
            except Exception:
                aa_stroke_win = None
                aa_label_win = None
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
            "aa_stroke_win": aa_stroke_win,
            "aa_label_win": aa_label_win,
            "render_backend": "ulw_alpha" if (aa_stroke_win is not None or aa_label_win is not None) else "tk_canvas",
            "drawn_count": 0,
            "label_drawn": False,
        }
        self._annotations.append(ann)
        self._render_annotation_step(ann, now)

    def _render_annotation_step(self, ann: Dict[str, Any], now: float) -> None:
        pts = ann["points"]
        if ann["kind"] == "label":
            if not ann["label_drawn"] and ann["label"] and pts:
                lx, ly = int(round(pts[0][0])), int(round(pts[0][1]))
                aa_lbl = ann.get("aa_label_win")
                if aa_lbl is not None and aa_lbl.available:
                    try:
                        from .aa_overlay import render_aa_pill_label_rgba
                        limg, _ = render_aa_pill_label_rgba(ann["label"], bg_hex=ann["color"])
                        if limg is not None and aa_lbl.update(limg, lx, ly):
                            ann["label_drawn"] = True
                            ann["render_backend"] = "ulw_alpha"
                            return
                    except Exception:
                        pass
                tid = self.canvas.create_text(lx, ly, text=ann["label"], fill="#FFFFFF", font=(FONT, 10, "bold"), anchor="nw")
                bb = self.canvas.bbox(tid) or (lx, ly, lx + 80, ly + 22)
                rid = self.canvas.create_rectangle(bb[0] - 8, bb[1] - 4, bb[2] + 8, bb[3] + 4, fill=ann["color"], outline="#FFFFFF", width=1)
                self.canvas.tag_lower(rid, tid)
                ann["canvas_ids"].extend([rid, tid])
                ann["label_drawn"] = True
                ann["render_backend"] = "tk_canvas"
            return
        if len(pts) < 2:
            return
        prog = min(1.0, max(0.0, (now - ann["start_ts"]) / ann["anim_dur_s"]))
        # Ease-out stroke progression matching Skydive's natural hand-drawn pacing
        eased = 1.0 - (1.0 - prog) ** 2.2
        target_n = max(2, int(round(2 + (len(pts) - 2) * eased)))
        if target_n == ann["drawn_count"] and (prog < 1.0 or ann.get("final_rendered")):
            return
        rendered_aa = False
        aa_win = ann.get("aa_stroke_win")
        if aa_win is not None and aa_win.available:
            try:
                from .aa_overlay import render_aa_annotation_rgba, _rgba_to_premultiplied_bgra
                if prog >= 1.0 and ann.get("final_bgra") is not None:
                    fb_bytes, (fw, fh), (ox, oy) = ann["final_bgra"]
                    ok_push = aa_win.update_bgra(fb_bytes, fw, fh, int(ox), int(oy))
                else:
                    simg, (ox, oy) = render_aa_annotation_rgba(
                        pts[:target_n],
                        color_hex=ann["color"],
                        width=ann["width"],
                        ss=2,
                        fast_anim=(prog < 1.0),
                    )
                    if simg is not None:
                        bgra_bytes = _rgba_to_premultiplied_bgra(simg)
                        ok_push = aa_win.update_bgra(bgra_bytes, simg.size[0], simg.size[1], int(ox), int(oy))
                        if ok_push and prog >= 1.0:
                            ann["final_bgra"] = (bgra_bytes, simg.size, (ox, oy))
                    else:
                        ok_push = False
                if ok_push:
                    for cid in ann["canvas_ids"]:
                        self.canvas.delete(cid)
                    ann["canvas_ids"].clear()
                    ann["drawn_count"] = target_n
                    ann["render_backend"] = "ulw_alpha"
                    rendered_aa = True
            except Exception:
                rendered_aa = False
        if not rendered_aa:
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
            ann["render_backend"] = "tk_canvas"
        ann["final_rendered"] = prog >= 1.0
        if prog >= 1.0 and ann["label"] and not ann["label_drawn"]:
            lx = int(round(min(p[0] for p in pts)))
            ly = int(round(max(16.0, min(p[1] for p in pts) - 32.0)))
            aa_lbl = ann.get("aa_label_win")
            if aa_lbl is not None and aa_lbl.available:
                try:
                    from .aa_overlay import render_aa_pill_label_rgba
                    limg, _ = render_aa_pill_label_rgba(ann["label"], bg_hex=ann["color"])
                    if limg is not None and aa_lbl.update(limg, lx, ly):
                        ann["label_drawn"] = True
                        return
                except Exception:
                    pass
            tid = self.canvas.create_text(lx, ly, text=ann["label"], fill="#FFFFFF", font=(FONT, 9, "bold"), anchor="nw")
            bb = self.canvas.bbox(tid) or (lx, ly, lx + 80, ly + 20)
            rid = self.canvas.create_rectangle(bb[0] - 7, bb[1] - 3, bb[2] + 7, bb[3] + 3, fill=ann["color"], outline="#FFFFFF", width=1)
            self.canvas.tag_lower(rid, tid)
            ann["canvas_ids"].extend([rid, tid])
            ann["label_drawn"] = True

    def _ensure_cursor_motion(self) -> PilotCursorMotion:
        motion = getattr(self, "_cursor_motion", None)
        if motion is None:
            cx, cy = getattr(self, "_cursor_pos", (0.0, 0.0))
            ang = getattr(self, "_cursor_angle", 0.0)
            motion = PilotCursorMotion(float(cx), float(cy), float(ang))
            self._cursor_motion = motion
        else:
            cx, cy = getattr(self, "_cursor_pos", (motion.pos_x, motion.pos_y))
            ang = getattr(self, "_cursor_angle", motion.angle_rad)
            motion.sync_external_state(float(cx), float(cy), float(ang))
        return motion

    def _draw_cursor_step(self, now: Optional[float] = None) -> None:
        if getattr(self, "_cursor_expiry", 0.0) <= 0:
            return
        ts = time.monotonic() if now is None else float(now)
        motion = self._ensure_cursor_motion()
        frame = motion.step(ts)
        nx, ny = frame.x, frame.y
        self._cursor_pos = (nx, ny)
        self._cursor_angle = frame.angle_rad
        if frame.click_ring_prog is None:
            self._click_ring_expiry = 0.0
        ix, iy = float(nx), float(ny)
        scale = max(1.25, min(1.85, self.dpi_scale * 1.2))
        ring_prog = frame.click_ring_prog

        def _record_perf(render_ms: float, cache_hit: Optional[bool]) -> None:
            # Zero-I/O in-memory telemetry for active movement frames only (excludes idle gaps & dedup skips)
            seg = getattr(self, "_cursor_perf_active", None)
            now_pc = time.perf_counter()
            if seg is None:
                seg = {
                    "dts": [],
                    "render_ms": [],
                    "cache_hits": 0,
                    "cache_total": 0,
                    "peak_turn_deg": 0.0,
                    "last_present_pc": None,
                    "was_animating": False,
                    "landing_error_px": None,
                    "landing_round_error_px": None,
                    "target_xy": None,
                    "seg_id": int(getattr(self, "_cursor_perf_seq", 0)) + 1,
                }
                self._cursor_perf_seq = seg["seg_id"]
                self._cursor_perf_active = seg
            if seg["was_animating"] and seg["last_present_pc"] is not None:
                dt_ms = (now_pc - seg["last_present_pc"]) * 1000.0
                if 0.1 < dt_ms < 250.0:
                    seg["dts"].append(round(dt_ms, 2))
            seg["last_present_pc"] = now_pc
            seg["was_animating"] = bool(frame.animating)
            seg["render_ms"].append(round(render_ms, 3))
            if cache_hit is not None:
                seg["cache_total"] += 1
                if cache_hit:
                    seg["cache_hits"] += 1
            turn_deg = abs(math.degrees(frame.angle_rad))
            if turn_deg > seg["peak_turn_deg"]:
                seg["peak_turn_deg"] = round(turn_deg, 2)
            tgt = getattr(self, "_cursor_target", None)
            if tgt is not None:
                seg["target_xy"] = [round(float(tgt[0]), 1), round(float(tgt[1]), 1)]
                if frame.at_target and seg["landing_error_px"] is None:
                    seg["landing_error_px"] = round(math.hypot(nx - tgt[0], ny - tgt[1]), 3)
                    seg["landing_round_error_px"] = round(math.hypot(round(nx) - tgt[0], round(ny) - tgt[1]), 3)
            if not frame.animating:
                self._flush_cursor_perf()

        def _append_trail() -> None:
            self.cursor_trail.append((round(nx, 1), round(ny, 1), getattr(self, "_cursor_label", "")))
            if len(self.cursor_trail) > 200:
                del self.cursor_trail[:-200]

        # P2 Path A: Prefer 4x-supersampled per-pixel alpha AA layered sprite window; fall back cleanly to Tk Canvas.
        if getattr(self, "_aa_cursor_ok", False) and getattr(self, "_aa_cursor_win", None) is not None:
            try:
                from .aa_overlay import _CURSOR_BGRA_CACHE, render_aa_cursor_bgra_cached
                q_key = (
                    round(round(float(frame.angle_rad) / 0.02) * 0.02, 3),
                    round(round(float(scale) / 0.02) * 0.02, 3),
                    None if ring_prog is None else round(round(max(0.0, min(1.0, float(ring_prog))) / 0.04) * 0.04, 3),
                    0.0,
                    4,
                )
                cache_hit = q_key in _CURSOR_BGRA_CACHE
                t_r0 = time.perf_counter()
                bgra_bytes, (cw, ch), hot = render_aa_cursor_bgra_cached(
                    angle_rad=frame.angle_rad,
                    scale=scale,
                    click_ring_prog=ring_prog,
                    ss=4,
                )
                sx = int(round(ix - hot[0]))
                sy = int(round(iy - hot[1]))
                render_key = (q_key, sx, sy)
                if render_key == getattr(self, "_cursor_last_render_key", None) and not self._cursor_ids:
                    if not frame.animating:
                        self._flush_cursor_perf()
                    return
                if self._aa_cursor_win.update_bgra(bgra_bytes, cw, ch, sx, sy):
                    render_ms = (time.perf_counter() - t_r0) * 1000.0
                    self._cursor_last_render_key = render_key
                    _append_trail()
                    _record_perf(render_ms, cache_hit)
                    if self._cursor_ids:
                        for cid in self._cursor_ids:
                            self.canvas.delete(cid)
                        self._cursor_ids = []
                    return
                self._aa_cursor_ok = False
                self._cursor_last_render_key = None
            except Exception:
                self._aa_cursor_ok = False
                self._cursor_last_render_key = None
            try:
                self._aa_cursor_win.hide()
            except Exception:
                pass

        t_tk0 = time.perf_counter()
        _append_trail()
        for cid in self._cursor_ids:
            self.canvas.delete(cid)
        ca = math.cos(frame.angle_rad)
        sa = math.sin(frame.angle_rad)
        body_scale = scale * frame.press_scale

        def _xform(poly: Any) -> List[float]:
            out: List[float] = []
            for px, py in poly:
                sx_p, sy_p = px * body_scale, py * body_scale
                out.extend((ix + sx_p * ca - sy_p * sa, iy + sx_p * sa + sy_p * ca))
            return out

        ids: List[int] = []
        if ring_prog is not None:
            eased_r = 1.0 - (1.0 - ring_prog) ** 2.35
            r = (4.0 + 13.0 * eased_r) * scale
            ids.append(self.canvas.create_oval(ix-r, iy-r, ix+r, iy+r, outline="#DAD8D5", width=1))
        points = _xform(POINTER_TRIANGLE)
        shadow = [v + (0.45 if i % 2 == 0 else 1.0) * scale for i, v in enumerate(points)]
        ids.append(self.canvas.create_polygon(*shadow, fill="#524E49", outline=""))
        ids.append(self.canvas.create_polygon(*points, fill="#FFFDF8", outline="#777470", width=1))
        self._cursor_ids = ids
        _record_perf((time.perf_counter() - t_tk0) * 1000.0, None)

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

    def _hide_aa_caption(self) -> None:
        self._aa_caption_state = None
        cap_win = getattr(self, "_aa_caption_win", None)
        if cap_win is not None:
            try:
                cap_win.hide()
            except Exception:
                pass

    def _compute_caption_pos(self, img_w: int, img_h: int) -> Tuple[int, int]:
        try:
            bx = int(self.root.winfo_rootx())
            by = int(self.root.winfo_rooty())
            bw = max(1, int(self.root.winfo_width()))
            cx = bx + bw // 2
        except Exception:
            cx = self.screen_w // 2
            by = self.screen_h - self._sp(110)
        # Compensate for the baked bottom shadow padding (~22 * dpi_scale) so visual card floats ~10px above bar
        shadow_b = self._sp(22)
        gap = self._sp(8)
        x = max(8, min(self.screen_w - img_w - 8, cx - img_w // 2))
        y = max(8, by - img_h + shadow_b - gap)
        return x, y

    def _reposition_aa_caption(self) -> None:
        st = getattr(self, "_aa_caption_state", None)
        cap_win = getattr(self, "_aa_caption_win", None)
        if not st or cap_win is None or not cap_win.available:
            return
        tx, ty = self._compute_caption_pos(st["w"], st["h"])
        st["x"] = tx
        st["y"] = ty
        cap_win.update_bgra(st["bgra"], st["w"], st["h"], tx, ty, alpha=st.get("last_alpha", 255))

    def _step_aa_caption(self, now: float) -> bool:
        """Drive smooth fade-in / rise / fade-out of the Win11 Fluent Flyout caption card. Returns True if animating."""
        st = getattr(self, "_aa_caption_state", None)
        cap_win = getattr(self, "_aa_caption_win", None)
        if not st or cap_win is None or not cap_win.available:
            return False
        expiry = float(st["expiry"])
        if now >= expiry:
            self._hide_aa_caption()
            return False
        t_in = now - float(st["show_ts"])
        fade_in_s = 0.14
        fade_out_s = 0.22
        rem = expiry - now
        if t_in < fade_in_s:
            p = max(0.0, min(1.0, t_in / fade_in_s))
            eased = 1.0 - (1.0 - p) ** 3
            alpha = max(12, int(round(255 * eased)))
            dy = int(round(self._sp(8) * (1.0 - eased)))
            anim = True
        elif rem < fade_out_s:
            p = max(0.0, min(1.0, rem / fade_out_s))
            alpha = max(0, int(round(255 * p * p)))
            dy = int(round(self._sp(4) * (1.0 - p)))
            anim = True
        else:
            alpha = 255
            dy = 0
            anim = False
        if alpha != st.get("last_alpha") or dy != st.get("last_dy"):
            st["last_alpha"] = alpha
            st["last_dy"] = dy
            cap_win.update_bgra(st["bgra"], st["w"], st["h"], st["x"], st["y"] + dy, alpha=alpha)
        return anim

    def _show_caption(self, text: str, state: str = "idle", ttl_s: float = 5.5) -> None:
        for cid in self._caption_ids:
            self.canvas.delete(cid)
        self._caption_ids.clear()
        txt = str(text or "").strip()
        if not txt:
            self._hide_aa_caption()
            return

        # Primary path: Win11 Fluent 2x-supersampled per-pixel-alpha Flyout card
        cap_win = getattr(self, "_aa_caption_win", None)
        if cap_win is not None and cap_win.available:
            try:
                from .aa_overlay import _rgba_to_premultiplied_bgra
                th = getattr(self, "_theme", _DEFAULT_THEME)
                img = render_fluent_caption_rgba(
                    txt, state=state, theme=th, dpi_scale=self.dpi_scale,
                    max_width_logical=min(560, max(320, int(self.screen_w / max(1.0, self.dpi_scale)) - 80)),
                    ss=2,
                )
                if img is not None:
                    w, h = img.size
                    bgra = _rgba_to_premultiplied_bgra(img)
                    tx, ty = self._compute_caption_pos(w, h)
                    now_m = time.monotonic()
                    self._aa_caption_state = {
                        "bgra": bgra,
                        "w": w,
                        "h": h,
                        "x": tx,
                        "y": ty,
                        "show_ts": now_m,
                        "expiry": now_m + float(ttl_s),
                        "last_alpha": -1,
                        "last_dy": -1,
                    }
                    self._caption_expiry = now_m + float(ttl_s)
                    self._step_aa_caption(now_m)
                    return
            except Exception:
                self._hide_aa_caption()

        # Graceful fallback for non-Windows / headless environments
        th = getattr(self, "_theme", _DEFAULT_THEME)
        is_alert = state in ("failed", "stopped", "waiting")
        bg = th.input_bg
        fg = th.text_primary
        border = th.state_colors.get(state, th.surface_border) if is_alert else th.surface_border
        cx = self.screen_w // 2
        cy = max(80, int(self.root.winfo_rooty()) - self._sp(34))
        tid = self.canvas.create_text(
            cx, cy, text=txt, fill=fg, font=(FONT, 10),
            width=min(self._sp(560), self.screen_w - 80), justify="left",
        )
        bb = self.canvas.bbox(tid) or (cx - 120, cy - 16, cx + 120, cy + 16)
        rid = self.canvas.create_rectangle(
            bb[0] - 16, bb[1] - 10, bb[2] + 16, bb[3] + 10,
            fill=bg, outline=border, width=1,
        )
        self.canvas.tag_lower(rid, tid)
        self._caption_ids = [rid, tid]
        self._caption_expiry = time.monotonic() + ttl_s

    def _flush_cursor_perf(self) -> None:
        seg = getattr(self, "_cursor_perf_active", None)
        self._cursor_perf_active = None
        if not seg or (not seg.get("dts") and not seg.get("render_ms")):
            return
        dts = sorted(seg["dts"])
        rms = sorted(seg["render_ms"])
        summary = {
            "segment_id": seg["seg_id"],
            "active_intervals": len(dts),
            "frames": len(rms),
            "gt_16_67ms": sum(1 for d in dts if d > 16.67),
            "gt_33_3ms": sum(1 for d in dts if d > 33.3),
            "p50_dt_ms": dts[len(dts) // 2] if dts else 0.0,
            "p95_dt_ms": dts[min(len(dts) - 1, int(len(dts) * 0.95))] if dts else 0.0,
            "max_dt_ms": dts[-1] if dts else 0.0,
            "p50_render_ms": rms[len(rms) // 2] if rms else 0.0,
            "cache_hits": seg["cache_hits"],
            "cache_total": seg["cache_total"],
            "peak_turn_deg": seg["peak_turn_deg"],
            "target_xy": seg["target_xy"],
            "landing_error_px": seg["landing_error_px"],
            "landing_round_error_px": seg["landing_round_error_px"],
        }
        buf = getattr(self, "cursor_perf_segments", None)
        if buf is None:
            buf = []
            self.cursor_perf_segments = buf
        buf.append(summary)
        if len(buf) > 64:
            del buf[:-64]
        logger = getattr(self, "session_logger", None)
        if logger is not None:
            try:
                logger.log("cursor_move_perf", summary)
            except Exception:
                pass

    def _hide_cursor(self) -> None:
        self._flush_cursor_perf()
        if getattr(self, "_aa_cursor_win", None) is not None:
            try:
                self._aa_cursor_win.hide()
            except Exception:
                pass
        for cid in self._cursor_ids:
            self.canvas.delete(cid)
        self._cursor_ids.clear()
        self._cursor_expiry = self._click_ring_expiry = 0.0
        self._cursor_last_render_key = None
        motion = getattr(self, "_cursor_motion", None)
        if motion is not None:
            cx, cy = getattr(self, "_cursor_pos", (motion.pos_x, motion.pos_y))
            motion.reset(x=float(cx), y=float(cy))
            self._cursor_angle = 0.0

    def _cursor_animating(self, now: Optional[float] = None) -> bool:
        if getattr(self, "_cursor_expiry", 0.0) <= 0:
            return False
        motion = getattr(self, "_cursor_motion", None)
        if motion is None:
            return False
        ts = time.monotonic() if now is None else float(now)
        return motion.is_animating(ts)

    def _ui_tick(self) -> None:
        if self.closing:
            return
        now = time.monotonic()
        cursor_dirty = False
        pending_point: Optional[Tuple[float, float, str, str, bool]] = None
        while True:
            try:
                kind, tok, payload = self.ui_q.get_nowait()
            except queue.Empty:
                break
            # Drop stale UI events emitted by cancelled / superseded tasks (atomic via Gate.lock)!
            if tok is not None and not self._gate_is_current(tok):
                if kind == "done":
                    ev = self._task_done_events.pop(id(tok), None)
                    if ev is not None:
                        ev.set()
                continue
            if kind == "point":
                x, y, st, lbl, _bbox = payload
                was_click = bool(pending_point[4]) if pending_point is not None else False
                pending_point = (float(x), float(y), str(st), str(lbl or ""), was_click or (st == "click"))
                cursor_dirty = True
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
                self.dot_lbl.configure(fg=self._theme.state_colors.get(st, self._theme.accent))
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
            elif kind == "show_admin_restart":
                self._show_admin_restart_button()

        if pending_point is not None:
            px, py, pst, plbl, pclick = pending_point
            self._cursor_target = (px, py)
            self._cursor_label = plbl
            self._cursor_expiry = now + 4.5
            motion = self._ensure_cursor_motion()
            motion.set_target(px, py, now=now, click=pclick)
            self._cursor_pos = (motion.pos_x, motion.pos_y)
            self._cursor_angle = motion.angle_rad
            self.last_point = (int(px), int(py))

        cursor_exp = getattr(self, "_cursor_expiry", 0.0)
        if 0 < cursor_exp <= now:
            self._hide_cursor()
        elif cursor_exp > 0 and (cursor_dirty or self._cursor_animating(now)):
            self._draw_cursor_step(now)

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
                    self._destroy_annotation_visuals(ann)
                else:
                    self._render_annotation_step(ann, now)
                    keep_ann.append(ann)
            self._annotations = keep_ann

        if self._caption_ids and now >= self._caption_expiry:
            for cid in self._caption_ids:
                self.canvas.delete(cid)
            self._caption_ids.clear()

        cap_animating = self._step_aa_caption(now)
        animating = self._cursor_animating(now) or cap_animating or any(
            not a.get("final_rendered") for a in self._annotations
        )
        self._set_high_res_timer(animating)
        elapsed_ms = (time.monotonic() - now) * 1000
        delay = max(1, round(1000 / 60 - elapsed_ms)) if animating else 40
        self.root.after(delay, self._ui_tick)

    def _show_admin_restart_button(self) -> None:
        if is_process_elevated():
            return
        btn = getattr(self, "admin_btn", None)
        entry = getattr(self, "entry_wrap", None) or getattr(self, "entry", None)
        if btn is None:
            return
        try:
            if not btn.winfo_ismapped():
                pack_kw: Dict[str, Any] = {
                    "side": "right",
                    "padx": self._sp(3) if hasattr(self, "_sp") else 3,
                    "pady": self._sp(7) if hasattr(self, "_sp") else 7,
                }
                if entry is not None:
                    pack_kw["before"] = entry
                btn.pack(**pack_kw)
        except Exception:
            pass

    def _restart_as_admin(self) -> bool:
        if is_process_elevated():
            btn = getattr(self, "admin_btn", None)
            if btn is not None:
                try:
                    if btn.winfo_ismapped():
                        btn.pack_forget()
                except Exception:
                    pass
            if hasattr(self, "_show_caption"):
                try:
                    self._show_caption("当前已处于管理员权限运行", "idle", ttl_s=4.0)
                except Exception:
                    pass
            return False
        ok = launch_elevated_restart()
        logger = getattr(self, "session_logger", None)
        if logger is not None:
            try:
                logger.log("admin_restart", {"ok": bool(ok)})
            except Exception:
                pass
        if ok:
            self.shutdown()
            return True
        if hasattr(self, "_show_caption"):
            try:
                self._show_caption("已取消管理员提权，继续以普通权限运行", "waiting", ttl_s=5.0)
            except Exception:
                pass
        return False

    def _set_high_res_timer(self, active: bool) -> None:
        """Enable Windows 1ms multimedia timer granularity ONLY while cursor/ink is actively animating."""
        if sys.platform != "win32":
            return
        cur = bool(getattr(self, "_hi_res_timer_on", False))
        if active == cur:
            return
        try:
            winmm = ctypes.windll.winmm
            if active:
                if winmm.timeBeginPeriod(1) == 0:
                    self._hi_res_timer_on = True
            else:
                winmm.timeEndPeriod(1)
                self._hi_res_timer_on = False
        except Exception:
            self._hi_res_timer_on = False

    def _dodge_bar_from_point(self, xy: Tuple[int, int]) -> None:
        """Move the floating bar away from an occluded target point onto the opposite screen edge."""
        def _move() -> None:
            try:
                if getattr(self, "closing", False):
                    return
                rx = int(self.root.winfo_x())
                ry = int(self.root.winfo_y())
                rw = max(1, int(self.root.winfo_width()))
                rh = max(1, int(self.root.winfo_height()))
                px, py = int(xy[0]), int(xy[1])
                if not (rx - 12 <= px <= rx + rw + 12 and ry - 12 <= py <= ry + rh + 12):
                    return
                sh = int(getattr(self, "screen_h", 1080) or 1080)
                new_y = self._sp(24) if py > sh // 2 else max(24, sh - rh - self._sp(62))
                self.root.geometry(f"+{rx}+{new_y}")
            except Exception:
                pass
        try:
            self.root.after(0, _move)
        except Exception:
            pass

    def _confirm_action(self, token: Any, description: str) -> bool:
        if token.is_set() or self.gate.frozen or self.closing:
            return False
        # Auto-allow routine non-destructive actions (typing, search, UIA fill) per user preference;
        # only prompt on explicitly destructive / sensitive actions.
        destructive_kw = ("删除", "清空", "格式化", "卸载", "转账", "支付", "付款", "永久", "敏感文字", "alt+f4", "ctrl+w", "shift+delete")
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
            top.update_idletasks()
            top_hwnd = int(ctypes.windll.user32.GetParent(top.winfo_id()) or top.winfo_id()) if sys.platform == "win32" else 0
            if top_hwnd:
                getattr(self, "_popup_hwnds", set()).add(top_hwnd)
            tk.Label(top, text=description, bg=BAR_BG, fg="#F8FAFC", font=(FONT, 10), wraplength=420, justify="left").pack(pady=(0, 10))
            row = tk.Frame(top, bg=BAR_BG)
            row.pack(fill="x")

            def decide(ans: bool) -> None:
                if done.is_set():
                    return
                ok_flag[0] = ans and not token.is_set() and not self.gate.frozen
                self.confirm_popup = None
                if top_hwnd:
                    getattr(self, "_popup_hwnds", set()).discard(top_hwnd)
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

    def _gate_change(self, *, freeze: bool = False, clear_active: bool = False) -> Any:
        lock = getattr(self.gate, "lock", None)
        if lock is not None and hasattr(lock, "__enter__"):
            with lock:
                tok = self.gate.change(freeze=freeze) if freeze else self.gate.change()
                self._active_token = None if clear_active else tok
                return tok
        tok = self.gate.change(freeze=freeze) if freeze else self.gate.change()
        self._active_token = None if clear_active else tok
        return tok

    def _gate_is_current(self, token: Any) -> bool:
        if isinstance(self.gate, Gate):
            return self.gate.is_current(token)
        return token is not None and (not token.is_set()) and (token is self._active_token)

    def submit(
        self,
        text_override: Optional[str] = None,
        *,
        asr_meta: Optional[Dict[str, Any]] = None,
    ) -> Optional[threading.Event]:
        if text_override is None and getattr(self, "_entry_has_placeholder", False):
            cur_val = self.entry.get().strip()
            if cur_val == getattr(self, "_placeholder_text", ""):
                return None
        raw = (text_override if text_override is not None else self.entry.get()).strip()
        if not raw:
            return None
        if text_override is None:
            self._entry_has_placeholder = False
            self.entry.delete(0, "end")
            try:
                self.entry.configure(fg=self._theme.text_primary)
            except Exception:
                pass
        if self.gate.frozen:
            self._show_caption("当前处于急停状态，请先点底部「恢复」", "stopped")
            return None
        if self.brain is not None:
            # Preserve full raw utterance for AgentBrain so mid-sentence self-corrections
            # (e.g. "等一下，不是 Edge，改成 Chrome" or "算了，打开 Chrome") are never truncated!
            req = raw
            if asr_meta is not None:
                asr_meta = {**asr_meta, "raw_transcript": raw}
        else:
            req, _edit = instruction(raw)
        if not req or (self.brain is not None and re.fullmatch(r"(?:请|先|快|帮我|好了)*[，,\s]*(?:停|暂停|停止|取消|急停|算了|打住|到此为止)[，,。！!]*", raw)):
            bc = getattr(self, "brain_client", None)
            if bc is not None and hasattr(bc, "cancel_inflight"):
                bc.cancel_inflight()
            self._gate_change(clear_active=True)
            cs = getattr(self, "conversation_state", None)
            if cs is not None:
                cs.on_double_esc_emergency_stop()
            self.pending_matches = []
            self.pending_window_choices = []
            self.pending_followups = ()
            self._show_caption("已停止当前任务", "waiting")
            self._set_working(False, "idle")
            ig = getattr(self, "instance_guard", None)
            if ig is not None and hasattr(ig, "update_state"):
                ig.update_state(active_turn=False)
            return None
        bc = getattr(self, "brain_client", None)
        if bc is not None and hasattr(bc, "cancel_inflight"):
            bc.cancel_inflight()
        token = self._gate_change()
        # Clear any previous hand-drawn circle/highlight annotations as soon as Pilot starts the next command!
        self.ui_q.put(("clear_annotations", None, None))
        done_ev = threading.Event()
        self._task_done_events[id(token)] = done_ev
        self._set_working(True, "thinking")
        ig = getattr(self, "instance_guard", None)
        if ig is not None and hasattr(ig, "update_state"):
            ig.update_state(active_turn=True)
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
                    "stopped": "stopped",
                    "unverified": "unverified",
                    "limit": "limit",
                    "cancelled": "cancelled",
                    "failed": "failed",
                }
                cap_st = "success" if trace.status == "completed" else ("waiting" if trace.status in ("stopped", "limit", "unverified") else "failed")
                final_cap = trace.final_message
                if _trace_has_elevated_blocked(trace) and not is_process_elevated():
                    self.ui_q.put(("show_admin_restart", None, None))
                    if final_cap and "提权重启" not in final_cap:
                        final_cap = final_cap + "（可点底部「🛡 提权重启」以管理员身份重新启动）"
                    elif not final_cap:
                        final_cap = "目标窗口为管理员权限，可点底部「🛡 提权重启」以管理员身份重新启动"
                if final_cap:
                    self._cb_caption(final_cap, cap_st)
                out = AgentOutcome(
                    st_map.get(trace.status, "unverified"),
                    trace.final_message,
                    verified=(trace.status == "completed"),
                    termination_reason=trace.termination_reason,
                    elapsed_ms=trace.elapsed_ms,
                )
                if self._gate_is_current(token):
                    self._record_outcome(raw, out)
                return
            out = self.agent.run_command(cmd, token, allow_control=self.allow_control, last_point=self.last_point)
            check(token)
            if out.status == "elevated_blocked" and not is_process_elevated():
                self.ui_q.put(("show_admin_restart", None, None))
            if tok_is_active := self._gate_is_current(token):
                self._record_outcome(raw, out)
            if tok_is_active and out.status == "ambiguous":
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
            if self.instance_guard is not None and hasattr(self.instance_guard, "update_state"):
                self.instance_guard.update_state(active_turn=False)
            self.ui_q.put(("done", token, None))
            self._tls.token = None

    def _toggle_mic(self) -> None:
        th = self._theme
        if self.mic_stop is not None:
            self.mic_stop.set()
            self.mic_stop = None
            self.mic_btn.configure(
                text=th.glyph("mic"), bg=th.btn_bg, fg=th.btn_fg,
                is_icon=True, font_size_px=self._sp(13),
            )
            self._show_caption("麦克风已关闭", "idle")
            return
        if self.gate.frozen:
            self._show_caption("请先点「恢复」再开麦", "stopped")
            return
        stop = self.mic_stop = threading.Event()
        self.mic_btn.configure(
            text="● 聆听中", bg=th.mic_active_bg, fg=th.mic_active_fg,
            is_icon=False, font_size_px=self._sp(12),
        )
        self._show_caption("正在打开麦克风… 开口即可指挥整块屏幕", "thinking")
        threading.Thread(target=self._listen_loop, args=(stop,), daemon=True).start()

    def _collect_dynamic_hotwords(self) -> List[str]:
        """Dynamically gather bounded context hotwords (apps + recent dialogue entities + passive screen OCR tokens)."""
        words: List[str] = []
        try:
            words.extend(self.conversation_state.recent_entities_for_hotwords(limit=12))
        except Exception:
            pass
        try:
            obs = getattr(getattr(self, "state_tracker", None), "last_observed", None)
            ocr_lines = getattr(obs, "ocr_lines", None) or []
            screen_toks = [str(t).strip() for t in ocr_lines[:16] if 2 <= len(str(t).strip()) <= 20]
        except Exception:
            screen_toks = []
        try:
            words.extend(self.app_index.dynamic_hotwords(screen_words=screen_toks, exclude_hwnds=self._get_self_hwnds(), limit=32))
        except Exception:
            pass
        return words[:36]

    def _speech(self):
        with self.voice_lock:
            if self.voice is None:
                engine = LocalASREngine(
                    backend=self.asr_backend,
                    hotwords_provider=self._collect_dynamic_hotwords,
                )
                engine.warmup()
                self.voice = engine
            return self.voice

    def _listen_loop(self, stop: threading.Event) -> None:
        from .conversation_state import is_explicit_cancel
        if self.instance_guard is not None and hasattr(self.instance_guard, "update_state"):
            self.instance_guard.update_state(voice_active=True)

        def on_start():
            if stop.is_set() or self.gate.frozen:
                return None
            # Decoupled voice onset: SOFT-PAUSE upcoming side-effect dispatches WITHOUT wiping task context!
            seg_id = self.conversation_state.on_speech_start()
            self.gate.pause_dispatch()
            if self.brain is not None:
                threading.Thread(target=self.brain.snapshot_environment_on_speech_start, daemon=True).start()
            self.ui_q.put(("caption", None, ("正在听…", "thinking")))
            return seg_id

        def on_partial(pcm: bytes, seg_id: Any):
            def _decode_part():
                if stop.is_set() or self.gate.frozen:
                    return
                sp = self._speech()
                if not hasattr(sp, "decode_partial"):
                    return
                pres = sp.decode_partial(pcm)
                ptxt = pres.text.strip()
                if not ptxt:
                    return
                self.conversation_state.on_partial_transcript(
                    ptxt, segment_id=str(seg_id or ""), backend=pres.backend, elapsed_ms=pres.elapsed_ms
                )
                self.session_logger.log("asr_partial", {
                    "segment_id": str(seg_id or ""),
                    "text": ptxt[:120],
                    "backend": pres.backend,
                    "elapsed_ms": pres.elapsed_ms,
                })
                # Zero-latency hard cancel ONLY when partial explicitly says stop/cancel!
                if is_explicit_cancel(ptxt):
                    bc = getattr(self, "brain_client", None)
                    if bc is not None and hasattr(bc, "cancel_inflight"):
                        bc.cancel_inflight()
                    self._gate_change(clear_active=True)
                    self.ui_q.put(("caption", None, ("收到停止指令", "waiting")))
                    return
                self.ui_q.put(("caption", None, (f"听写中：{ptxt[:52]}", "thinking")))
            threading.Thread(target=_decode_part, daemon=True).start()

        def on_finish(pcm: bytes, seg_id: Any):
            def _decode():
                try:
                    if stop.is_set() or self.gate.frozen:
                        self.gate.resume_dispatch()
                        return
                    sp = self._speech()
                    if hasattr(sp, "decode_detailed"):
                        res = sp.decode_detailed(pcm)
                        text = res.text
                        meta = {
                            "segment_id": str(seg_id or ""),
                            "backend": res.backend,
                            "elapsed_ms": res.elapsed_ms,
                            "language": res.language,
                            "hotwords_count": getattr(res, "hotwords_count", 0),
                            "avg_logprob": getattr(res, "avg_logprob", None),
                            "raw_transcript": text,
                        }
                    else:
                        t0_s = time.perf_counter()
                        text = sp.decode(pcm)
                        meta = {
                            "segment_id": str(seg_id or ""),
                            "backend": "sensevoice_legacy",
                            "elapsed_ms": round((time.perf_counter() - t0_s) * 1000.0, 1),
                            "raw_transcript": text,
                        }
                    decision = self.conversation_state.ingest_final_transcript(
                        text,
                        segment_id=str(seg_id or ""),
                        backend=str(meta.get("backend") or ""),
                        elapsed_ms=float(meta.get("elapsed_ms") or 0.0),
                        language=str(meta.get("language") or ""),
                    )
                    self.session_logger.log("asr_final", {
                        **meta,
                        "decision": decision.action,
                        "decision_reason": decision.reason,
                        "task_id": decision.task_id,
                        "task_revision": decision.task_revision,
                        "merged_count": len(decision.merged_fragments),
                    })
                    if decision.action == "ignore_noise_or_backchannel":
                        self.gate.resume_dispatch()
                        if not self.working:
                            self.ui_q.put(("caption", None, ("正在听…", "idle")))
                        return
                    if decision.action == "explicit_cancel":
                        self.root.after(0, lambda t=decision.effective_utterance, m=meta: self.submit(t, asr_meta=m))
                        return
                    eff_text = decision.effective_utterance or text
                    meta["task_id"] = decision.task_id
                    meta["task_revision"] = decision.task_revision
                    meta["interruption_action"] = decision.action
                    meta["merged_fragments"] = list(decision.merged_fragments)
                    self.ui_q.put(("caption", None, (f"听到：{text[:60]}", "thinking")))
                    self.root.after(0, lambda t=eff_text, m=meta: self.submit(t, asr_meta=m))
                except Cancelled:
                    self.gate.resume_dispatch()
                except Exception as err:
                    self.gate.resume_dispatch()
                    self.ui_q.put(("caption", None, (f"识别失败：{err}", "failed")))
            threading.Thread(target=_decode, daemon=True).start()

        try:
            sp_eng = self._speech()
            sp_eng.listen(
                stop, on_start, on_finish,
                lambda: self.ui_q.put(("caption", None, ("正在听… 请直接说出你的指令", "idle"))),
                lambda: "轻声",
                on_partial=on_partial,
            )
        except Exception as err:
            if not stop.is_set():
                self.ui_q.put(("caption", None, (f"麦克风已停：{err}", "failed")))
        finally:
            self.gate.resume_dispatch()
            if self.instance_guard is not None and hasattr(self.instance_guard, "update_state"):
                self.instance_guard.update_state(voice_active=False)
            def _reset():
                if self.mic_stop is stop:
                    self.mic_stop = None
                    th = self._theme
                    self.mic_btn.configure(
                        text=th.glyph("mic"), bg=th.btn_bg, fg=th.btn_fg,
                        is_icon=True, font_size_px=self._sp(13),
                    )
            self.root.after(0, _reset)

    def freeze(self, _reason: str = "") -> None:
        self.session_logger.log("emergency_stop", {"reason": _reason or "manual"})
        bc = getattr(self, "brain_client", None)
        if bc is not None and hasattr(bc, "cancel_inflight"):
            bc.cancel_inflight()
        self._gate_change(freeze=True, clear_active=True)
        cs = getattr(self, "conversation_state", None)
        if cs is not None:
            cs.on_double_esc_emergency_stop()
        ig = getattr(self, "instance_guard", None)
        if ig is not None and hasattr(ig, "update_state"):
            ig.update_state(voice_active=False, active_turn=False)
        self.submitter.release_pilot_held_inputs()
        vm = getattr(self, "visual_mouse_driver", None)
        if vm is not None and hasattr(vm, "release_held"):
            try:
                vm.release_held()
            except Exception:
                pass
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
        vm = getattr(self, "visual_mouse_driver", None)
        if vm is not None and hasattr(vm, "restore_anchor"):
            vm.restore_anchor = bool(new_settings.restore_anchor)
        if self.use_agent_brain and self.brain is not None:
            new_client = create_brain_client(new_settings)
            self.brain_client = new_client
            self.brain.llm = new_client
            self.brain.auto_observe_after_action = bool(new_settings.auto_observe_after_action)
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
        self._set_high_res_timer(False)
        self._flush_cursor_perf()
        self.session_logger.log("session_end", {"written_events": self.session_logger.written_count})
        self.gate.change(freeze=True)
        self._active_token = None
        if self.mic_stop is not None:
            self.mic_stop.set()
        self.listener.stop()
        self.input_monitor.stop()
        if getattr(self, "state_tracker", None) is not None:
            try:
                self.state_tracker.close()
            except Exception:
                pass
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
                    if getattr(self, "_aa_cursor_win", None) is not None:
                        try:
                            self._aa_cursor_win.close()
                        except Exception:
                            pass
                    if getattr(self, "_aa_caption_win", None) is not None:
                        try:
                            self._aa_caption_win.close()
                        except Exception:
                            pass
                    try:
                        unregister_overlay_hwnd(getattr(self, "overlay_hwnd", 0))
                        self.overlay_win.destroy()
                    except Exception:
                        pass
                    try:
                        unregister_overlay_hwnd(getattr(self, "bar_hwnd", 0))
                        self.root.destroy()
                    except Exception:
                        pass


def main() -> None:
    from .instance_guard import DesktopInstanceGuard
    enable_dpi_awareness()
    guard = DesktopInstanceGuard(instance_mode="desktop")
    ok, reason = guard.acquire()
    if not ok and "--wait-mutex" in sys.argv[1:]:
        deadline_m = time.monotonic() + 5.0
        while not ok and time.monotonic() < deadline_m:
            time.sleep(0.2)
            ok, reason = guard.acquire()
    if not ok:
        messagebox.showwarning("Live Pilot", "已有一个 Live Pilot 正在运行，请先关闭它。\n" + reason)
        return
    relaunch = False
    try:
        root = tk.Tk()
        app = SkydiveOverlayApp(root, instance_mode="desktop", instance_guard=guard)
        try:
            root.mainloop()
        finally:
            relaunch = bool(app.relaunch_classic)
            if not app.closing:
                app.shutdown()
    finally:
        guard.release()
    if relaunch:
        launcher = Path(__file__).resolve().parent.parent / "LivePilot.pyw"
        subprocess.Popen([sys.executable, "-B", "-X", "utf8", str(launcher), "--classic"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


if __name__ == "__main__":
    main()
