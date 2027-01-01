"""
Windows 11 Fluent Design Settings dialog for Live Pilot (local Ollama vs Cloud OpenAI-compatible API).

Features:
- Follows Windows 11 Light/Dark theme + system Accent Color + native DWM titlebar integration.
- Anti-aliased rounded FluentButton controls across presets, segmented toggles, and action buttons.
- One-click presets: DeepSeek, Qwen-VL, Gemini, OpenAI, Custom (with active-pill feedback).
- API Key masked input (leave blank to keep existing saved key, explicit clear action).
- Async "测试连接" button so the UI never freezes.
- Hot-applies settings without restarting the overlay while preserving `asr_backend`.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import tkinter as tk
from tkinter import ttk
from typing import Any, Callable, Dict, Optional, Tuple

from PIL import ImageTk

from .cloud_brain import (
    CLOUD_PRESETS,
    SETTINGS_PATH,
    BrainSettings,
    OpenAICompatBrainClient,
    list_local_ollama_models,
    save_settings,
)
from .session_logger import LOG_DIR, open_log_dir
from .win11_fluent import (
    FluentButton,
    FluentTheme,
    apply_win11_dialog_style,
    build_fluent_theme,
    make_pilot_app_icon_rgba,
    render_rounded_surface_image,
)

FONT = "Microsoft YaHei UI"
MONO_FONT = "Consolas"


class SettingsDialog:
    def __init__(
        self,
        parent: tk.Misc,
        current: BrainSettings,
        *,
        on_save: Callable[[BrainSettings], None],
    ) -> None:
        self.current = current
        self.on_save = on_save
        self._clear_key = False
        self._testing = False
        self._theme: FluentTheme = build_fluent_theme(mode="auto")
        self._icon_photo: Optional[ImageTk.PhotoImage] = None
        self._bg_photos: list[ImageTk.PhotoImage] = []
        self._provider_btns: Dict[str, FluentButton] = {}
        self._preset_btns: Dict[str, FluentButton] = {}
        self._thinking_btns: Dict[str, FluentButton] = {}
        self._active_preset_id: str = ""

        th = self._theme
        self._page_bg = "#202022" if th.dark else "#F3F3F5"
        self._card_bg = "#2B2B2E" if th.dark else "#FFFFFF"
        self._card_border = "#3A3A3F" if th.dark else "#E5E5E9"
        self._divider = "#36363B" if th.dark else "#ECECF0"
        self._subtle_btn_bg = "#323236" if th.dark else "#F6F6F8"
        self._subtle_btn_hover = "#3C3C42" if th.dark else "#EAEAEF"
        self._subtle_btn_border = "#44444A" if th.dark else "#DCDCE2"
        self._subtle_btn_bottom = "#4C4C52" if th.dark else "#C8C8D0"
        self._disabled_bg = "#29292C" if th.dark else "#F3F3F5"
        self._disabled_fg = "#6A6A72" if th.dark else "#A6A6AE"
        self._accent_fg = "#000000" if th.dark else "#FFFFFF"
        self._accent_hover = "#4CC2FF" if th.dark else "#005A9E"
        self._accent_soft_bg = "#223647" if th.dark else "#E8F2FC"
        self._ok_fg = th.state_colors["success"]
        self._err_fg = th.state_colors["failed"]

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Live Pilot 设置")
        win.configure(bg=self._page_bg)
        win.resizable(True, True)
        win.attributes("-topmost", True)
        win.grab_set()

        try:
            self._icon_photo = ImageTk.PhotoImage(make_pilot_app_icon_rgba(th, size=32))
            win.iconphoto(False, self._icon_photo)
        except Exception:
            pass

        self.dpi_scale = max(1.0, min(2.5, win.winfo_fpixels("1i") / 96.0))

        self.provider_var = tk.StringVar(value=current.provider)
        self.ollama_model_var = tk.StringVar(value=current.ollama_model)
        self.api_base_var = tk.StringVar(value=current.api_base)
        self.cloud_model_var = tk.StringVar(value=current.cloud_model)
        self.api_key_var = tk.StringVar(value="")
        self.vision_var = tk.BooleanVar(value=current.vision_enabled)
        self.anchor_var = tk.BooleanVar(value=current.restore_anchor)
        self.auto_obs_var = tk.BooleanVar(value=current.auto_observe_after_action)
        self.thinking_var = tk.StringVar(value=current.thinking_mode or "low")
        self.note_var = tk.StringVar(value="选择预设一键填入，或填自定义 OpenAI 兼容接口")
        self.status_var = tk.StringVar(value=f"配置保存于：{SETTINGS_PATH}")

        # Detect initially matching preset (ignoring optional /v1 suffix)
        cur_base = (current.api_base or "").strip().rstrip("/").lower().removesuffix("/v1")
        for p in CLOUD_PRESETS:
            pb = str(p.get("api_base") or "").strip().rstrip("/").lower().removesuffix("/v1")
            if pb and cur_base and cur_base == pb:
                self._active_preset_id = str(p["id"])
                break

        self._build_ui()
        self._sync_mode()
        self._refresh_segmented_styles()
        self._fit_window()
        self._apply_dwm()
        win.protocol("WM_DELETE_WINDOW", win.destroy)

    def _sp(self, px: float) -> int:
        return max(1, int(round(px * self.dpi_scale)))

    def _apply_dwm(self) -> None:
        if sys.platform != "win32":
            return
        try:
            self.win.update_idletasks()
            hwnd = int(ctypes.windll.user32.GetParent(self.win.winfo_id()) or self.win.winfo_id())
            apply_win11_dialog_style(hwnd, self._theme, caption_bg_hex=self._page_bg)
        except Exception:
            pass

    def _fit_window(self) -> None:
        self.win.update_idletasks()
        min_w = self._sp(536)
        req_w = max(min_w, self.win.winfo_reqwidth() + self._sp(8))
        req_h = self.win.winfo_reqheight() + self._sp(8)
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        req_w = min(req_w, sw - self._sp(40))
        req_h = min(req_h, sh - self._sp(60))
        self.win.geometry(f"{req_w}x{req_h}+{(sw - req_w) // 2}+{(sh - req_h) // 2}")
        self.win.minsize(min_w, min(req_h, self._sp(460)))

    def _make_card(self, parent: tk.Misc) -> tk.Frame:
        return tk.Frame(
            parent,
            bg=self._card_bg,
            highlightthickness=1,
            highlightbackground=self._card_border,
            bd=0,
        )

    def _make_fluent_entry(
        self,
        parent: tk.Frame,
        var: tk.StringVar,
        *,
        show: str = "",
        font_family: str = MONO_FONT,
    ) -> tk.Entry:
        sp = self._sp
        th = self._theme
        box_h = sp(34)
        canvas = tk.Canvas(parent, height=box_h, bg=self._card_bg, bd=0, highlightthickness=0)
        canvas.pack(fill="x", padx=sp(14), pady=(0, sp(8)))

        entry = tk.Entry(
            canvas,
            textvariable=var,
            show=show,
            bg=th.input_bg,
            fg=th.text_primary,
            insertbackground=th.accent,
            relief="flat",
            bd=0,
            highlightthickness=0,
            font=(font_family, 10),
        )
        win_id = canvas.create_window(sp(10), box_h // 2, anchor="w", window=entry)
        bg_id = canvas.create_image(0, 0, anchor="nw")
        canvas.tag_lower(bg_id)
        focused = {"v": False}
        photo_ref: Dict[str, Any] = {"p": None}

        def _render_bg(w: int, h: int) -> None:
            if w < 12 or h < 12:
                return
            img = render_rounded_surface_image(
                w,
                h,
                bg_hex=th.input_bg,
                parent_bg_hex=self._card_bg,
                border_hex=th.input_border,
                accent_bottom_hex=th.input_underline_focus if focused["v"] else th.input_underline_idle,
                accent_bottom_px=max(2, sp(2)) if focused["v"] else 1,
                radius=sp(6),
                ss=2,
            )
            photo_ref["p"] = ImageTk.PhotoImage(img)
            canvas.itemconfigure(bg_id, image=photo_ref["p"])
            canvas.coords(win_id, sp(10), h // 2 - 1)
            canvas.itemconfigure(win_id, width=max(40, w - sp(20)))

        canvas.bind("<Configure>", lambda e: _render_bg(e.width, e.height))

        def _on_focus(val: bool) -> None:
            focused["v"] = val
            _render_bg(canvas.winfo_width(), canvas.winfo_height())

        entry.bind("<FocusIn>", lambda _e: _on_focus(True))
        entry.bind("<FocusOut>", lambda _e: _on_focus(False))
        return entry

    def _make_fluent_checkbox(
        self,
        parent: tk.Frame,
        text: str,
        var: tk.BooleanVar,
        *,
        wrap_w: int,
        pady: Tuple[int, int] = (6, 6),
    ) -> tk.Frame:
        sp = self._sp
        th = self._theme
        row = tk.Frame(parent, bg=self._card_bg, cursor="hand2")
        row.pack(fill="x", padx=sp(14), pady=(sp(pady[0]), sp(pady[1])))

        icon_lbl = tk.Label(
            row,
            text=th.glyph("checked") if var.get() else th.glyph("unchecked"),
            bg=self._card_bg,
            fg=th.accent if var.get() else th.text_secondary,
            font=(th.icon_font, 12),
            cursor="hand2",
        )
        icon_lbl.pack(side="left", anchor="n", padx=(0, sp(9)), pady=(sp(1), 0))

        txt_lbl = tk.Label(
            row,
            text=text,
            bg=self._card_bg,
            fg=th.text_primary,
            font=(FONT, 9),
            anchor="w",
            justify="left",
            wraplength=wrap_w - sp(36),
            cursor="hand2",
        )
        txt_lbl.pack(side="left", fill="x", expand=True)

        def _sync(*_a: Any) -> None:
            checked = bool(var.get())
            icon_lbl.configure(
                text=th.glyph("checked") if checked else th.glyph("unchecked"),
                fg=th.accent if checked else th.text_secondary,
            )

        def _toggle(_e: Any = None) -> None:
            var.set(not bool(var.get()))
            _sync()

        var.trace_add("write", _sync)
        for w in (row, icon_lbl, txt_lbl):
            w.bind("<Button-1>", _toggle)
        return row

    def _build_ui(self) -> None:
        sp = self._sp
        th = self._theme
        pad = {"padx": sp(20)}
        wrap_w = sp(480)
        f_btn = sp(12.5)
        f_sm = sp(11.5)

        # Win11 Settings Page Header
        tk.Label(
            self.win,
            text="大脑模型与光标设置",
            bg=self._page_bg,
            fg=th.text_primary,
            font=(FONT, 14, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(sp(12), sp(2)), **pad)
        tk.Label(
            self.win,
            text="API Key 仅保存在本机用户目录，不会进入 Git 仓库",
            bg=self._page_bg,
            fg=th.text_secondary,
            font=(FONT, 9),
            anchor="w",
        ).pack(fill="x", pady=(0, sp(12)), **pad)

        # Card 1: Inference Provider (Win11 SettingsCard + Rounded Segmented Pills)
        mode_card = self._make_card(self.win)
        mode_card.pack(fill="x", pady=(0, sp(10)), **pad)
        tk.Label(
            mode_card,
            text="推理模式",
            bg=self._card_bg,
            fg=th.text_primary,
            font=(FONT, 10),
        ).pack(side="left", padx=(sp(14), sp(12)), pady=sp(11))

        seg_holder = tk.Frame(mode_card, bg=self._card_bg, bd=0)
        seg_holder.pack(side="right", padx=sp(14), pady=sp(8))
        for val, lbl in (("ollama", "本地 Ollama"), ("cloud", "云端 API")):
            b = FluentButton(
                seg_holder,
                text=lbl,
                command=lambda v=val: self._select_provider(v),
                bg=self._subtle_btn_bg,
                hover_bg=self._subtle_btn_hover,
                fg=th.text_secondary,
                hover_fg=th.text_primary,
                border=self._subtle_btn_border,
                parent_bg=self._card_bg,
                radius=sp(6),
                padx=sp(14),
                pady=sp(6),
                font_size_px=f_btn,
            )
            b.pack(side="left", padx=(sp(6), 0))
            self._provider_btns[val] = b

        # Card 2A: Local Ollama panel
        self.ollama_frame = self._make_card(self.win)
        tk.Label(
            self.ollama_frame,
            text="本地模型（Ollama 模型目录）",
            bg=self._card_bg,
            fg=th.text_primary,
            font=(FONT, 9),
            anchor="w",
        ).pack(fill="x", padx=sp(14), pady=(sp(12), sp(6)))
        local_models = list_local_ollama_models()
        style = ttk.Style(self.win)
        style.configure(
            "LPFluent.TCombobox",
            fieldbackground=th.input_bg,
            background=th.input_bg,
            foreground=th.text_primary,
        )
        self.ollama_combo = ttk.Combobox(
            self.ollama_frame,
            textvariable=self.ollama_model_var,
            values=local_models,
            state="normal",
            style="LPFluent.TCombobox",
            font=(MONO_FONT, 10),
        )
        self.ollama_combo.pack(fill="x", padx=sp(14), pady=(0, sp(8)))
        tk.Label(
            self.ollama_frame,
            text="gemma4:e2b 响应快但推理较弱；qwen3-vl:8b 能力更强但占满 8GB 显存且较慢。",
            bg=self._card_bg,
            fg=th.text_secondary,
            font=(FONT, 8),
            anchor="w",
            wraplength=wrap_w,
            justify="left",
        ).pack(fill="x", padx=sp(14), pady=(0, sp(12)))

        # Card 2B: Cloud API panel
        self.cloud_frame = self._make_card(self.win)
        tk.Label(
            self.cloud_frame,
            text="快捷预设",
            bg=self._card_bg,
            fg=th.text_secondary,
            font=(FONT, 9),
            anchor="w",
        ).pack(fill="x", padx=sp(14), pady=(sp(12), sp(6)))

        preset_bar = tk.Frame(self.cloud_frame, bg=self._card_bg)
        preset_bar.pack(fill="x", padx=sp(14), pady=(0, sp(6)))
        short_labels = {"qwen_vl": "Qwen-VL"}
        for p in CLOUD_PRESETS:
            pid = str(p["id"])
            pb = FluentButton(
                preset_bar,
                text=short_labels.get(pid, p["label"]),
                command=lambda pr=p: self._apply_preset(pr),
                bg=self._subtle_btn_bg,
                hover_bg=self._subtle_btn_hover,
                fg=th.text_primary,
                border=self._subtle_btn_border,
                parent_bg=self._card_bg,
                radius=sp(6),
                padx=sp(12),
                pady=sp(5),
                font_size_px=f_btn,
            )
            pb.pack(side="left", padx=(0, sp(6)))
            self._preset_btns[pid] = pb

        tk.Label(
            self.cloud_frame,
            textvariable=self.note_var,
            bg=self._card_bg,
            fg=th.accent,
            font=(FONT, 8),
            anchor="w",
            wraplength=wrap_w,
            justify="left",
        ).pack(fill="x", padx=sp(14), pady=(0, sp(10)))

        # Rounded Fluent Inputs
        tk.Label(
            self.cloud_frame, text="API Base URL", bg=self._card_bg, fg=th.text_secondary, font=(FONT, 9), anchor="w"
        ).pack(fill="x", padx=sp(14), pady=(0, sp(4)))
        self._make_fluent_entry(self.cloud_frame, self.api_base_var)

        tk.Label(
            self.cloud_frame, text="模型名称（Model ID）", bg=self._card_bg, fg=th.text_secondary, font=(FONT, 9), anchor="w"
        ).pack(fill="x", padx=sp(14), pady=(sp(2), sp(4)))
        self._make_fluent_entry(self.cloud_frame, self.cloud_model_var)

        key_hdr = tk.Frame(self.cloud_frame, bg=self._card_bg)
        key_hdr.pack(fill="x", padx=sp(14), pady=(sp(2), sp(4)))
        has_key_txt = "API Key（已保存，留空则保持不变）" if self.current.api_key else "API Key"
        self.key_lbl = tk.Label(key_hdr, text=has_key_txt, bg=self._card_bg, fg=th.text_secondary, font=(FONT, 9), anchor="w")
        self.key_lbl.pack(side="left")
        if self.current.api_key:
            clear_btn = FluentButton(
                key_hdr,
                text="清除 Key",
                command=self._mark_clear_key,
                bg=self._card_bg,
                hover_bg=th.stop_bg,
                fg=self._err_fg,
                hover_fg=self._err_fg,
                parent_bg=self._card_bg,
                radius=sp(5),
                padx=sp(8),
                pady=sp(2),
                font_size_px=f_sm,
            )
            clear_btn.pack(side="right")

        self.key_entry = self._make_fluent_entry(self.cloud_frame, self.api_key_var, show="•")

        # Divider inside cloud card
        tk.Frame(self.cloud_frame, bg=self._divider, height=1).pack(fill="x", padx=sp(14), pady=(sp(4), sp(4)))

        self._make_fluent_checkbox(
            self.cloud_frame,
            "云端模型支持看截图（DeepSeek 文本模型勿勾；Qwen-VL / Gemini / GPT 可勾）",
            self.vision_var,
            wrap_w=wrap_w,
            pady=(4, 6),
        )

        # Thinking effort rounded pills
        think_row = tk.Frame(self.cloud_frame, bg=self._card_bg)
        think_row.pack(fill="x", padx=sp(14), pady=(sp(2), sp(12)))
        tk.Label(
            think_row, text="思考强度", bg=self._card_bg, fg=th.text_primary, font=(FONT, 9)
        ).pack(side="left", padx=(0, sp(10)))
        for val, lbl in (("disabled", "关闭"), ("low", "低"), ("medium", "中"), ("high", "高"), ("default", "默认")):
            tb = FluentButton(
                think_row,
                text=lbl,
                command=lambda v=val: self._select_thinking(v),
                bg=self._subtle_btn_bg,
                hover_bg=self._subtle_btn_hover,
                fg=th.text_secondary,
                hover_fg=th.text_primary,
                border=self._subtle_btn_border,
                parent_bg=self._card_bg,
                radius=sp(6),
                padx=sp(12),
                pady=sp(5),
                font_size_px=f_btn,
            )
            tb.pack(side="left", padx=(0, sp(6)))
            self._thinking_btns[val] = tb

        # Card 3: Cursor & speed options
        opts = self._make_card(self.win)
        opts.pack(fill="x", pady=(sp(10), sp(8)), **pad)
        self.opts_frame = opts
        self._make_fluent_checkbox(
            opts,
            "点击 / 滚动后将系统鼠标归位到原位置（Skydive 打标让位注入，动鼠标立即归还控制权）",
            self.anchor_var,
            wrap_w=wrap_w,
            pady=(10, 6),
        )
        tk.Frame(opts, bg=self._divider, height=1).pack(fill="x", padx=sp(14))
        self._make_fluent_checkbox(
            opts,
            "动作后自动回传新画面（减少重复看屏、明显提速）",
            self.auto_obs_var,
            wrap_w=wrap_w,
            pady=(6, 10),
        )

        # Status line
        self.status_lbl = tk.Label(
            self.win,
            textvariable=self.status_var,
            bg=self._page_bg,
            fg=th.text_secondary,
            font=(FONT, 8),
            anchor="w",
            wraplength=wrap_w,
            justify="left",
        )
        self.status_lbl.pack(fill="x", pady=(sp(2), sp(10)), **pad)

        # Bottom Fluent rounded action bar
        btns = tk.Frame(self.win, bg=self._page_bg)
        btns.pack(fill="x", pady=(0, sp(16)), **pad)

        self.test_btn = FluentButton(
            btns,
            text="测试连接",
            command=self._test_conn,
            bg=self._card_bg,
            hover_bg=self._subtle_btn_hover,
            fg=th.text_primary,
            disabled_bg=self._disabled_bg,
            disabled_fg=self._disabled_fg,
            border=self._subtle_btn_border,
            bottom_border=self._subtle_btn_bottom,
            parent_bg=self._page_bg,
            radius=sp(6),
            padx=sp(16),
            pady=sp(7),
            font_size_px=f_btn,
        )
        self.test_btn.pack(side="left")

        log_btn = FluentButton(
            btns,
            text="打开日志",
            command=lambda: open_log_dir(LOG_DIR),
            bg=self._card_bg,
            hover_bg=self._subtle_btn_hover,
            fg=th.text_secondary,
            hover_fg=th.text_primary,
            border=self._subtle_btn_border,
            bottom_border=self._subtle_btn_bottom,
            parent_bg=self._page_bg,
            radius=sp(6),
            padx=sp(16),
            pady=sp(7),
            font_size_px=f_btn,
        )
        log_btn.pack(side="left", padx=(sp(8), 0))

        save_btn = FluentButton(
            btns,
            text="保存并应用",
            command=self._save_and_close,
            bg=th.accent,
            hover_bg=self._accent_hover,
            fg=self._accent_fg,
            hover_fg=self._accent_fg,
            parent_bg=self._page_bg,
            radius=sp(6),
            padx=sp(20),
            pady=sp(7),
            font_size_px=f_btn,
            bold=True,
        )
        save_btn.pack(side="right", padx=(sp(8), 0))

        cancel_btn = FluentButton(
            btns,
            text="取消",
            command=self.win.destroy,
            bg=self._card_bg,
            hover_bg=self._subtle_btn_hover,
            fg=th.text_primary,
            border=self._subtle_btn_border,
            bottom_border=self._subtle_btn_bottom,
            parent_bg=self._page_bg,
            radius=sp(6),
            padx=sp(16),
            pady=sp(7),
            font_size_px=f_btn,
        )
        cancel_btn.pack(side="right")

    def _select_provider(self, val: str) -> None:
        self.provider_var.set(val)
        self._sync_mode()
        self._refresh_segmented_styles()

    def _select_thinking(self, val: str) -> None:
        self.thinking_var.set(val)
        self._refresh_segmented_styles()

    def _refresh_segmented_styles(self) -> None:
        th = self._theme
        cur_prov = self.provider_var.get()
        for val, b in self._provider_btns.items():
            if val == cur_prov:
                b.configure(
                    bg=th.accent,
                    hover_bg=self._accent_hover,
                    fg=self._accent_fg,
                    hover_fg=self._accent_fg,
                    border=th.accent,
                    bold=True,
                )
            else:
                b.configure(
                    bg=self._subtle_btn_bg,
                    hover_bg=self._subtle_btn_hover,
                    fg=th.text_secondary,
                    hover_fg=th.text_primary,
                    border=self._subtle_btn_border,
                    bold=False,
                )

        cur_think = self.thinking_var.get() or "low"
        for val, b in self._thinking_btns.items():
            if val == cur_think:
                b.configure(
                    bg=th.accent,
                    hover_bg=self._accent_hover,
                    fg=self._accent_fg,
                    hover_fg=self._accent_fg,
                    border=th.accent,
                    bold=True,
                )
            else:
                b.configure(
                    bg=self._subtle_btn_bg,
                    hover_bg=self._subtle_btn_hover,
                    fg=th.text_secondary,
                    hover_fg=th.text_primary,
                    border=self._subtle_btn_border,
                    bold=False,
                )

        for pid, b in self._preset_btns.items():
            if pid == self._active_preset_id:
                b.configure(
                    bg=self._accent_soft_bg,
                    hover_bg=self._accent_soft_bg,
                    fg=th.accent,
                    hover_fg=th.accent,
                    border=th.accent,
                    bold=True,
                )
            else:
                b.configure(
                    bg=self._subtle_btn_bg,
                    hover_bg=self._subtle_btn_hover,
                    fg=th.text_primary,
                    hover_fg=th.text_primary,
                    border=self._subtle_btn_border,
                    bold=False,
                )

    def _sync_mode(self) -> None:
        is_cloud = self.provider_var.get() == "cloud"
        self.ollama_frame.pack_forget()
        self.cloud_frame.pack_forget()
        if is_cloud:
            self.cloud_frame.pack(fill="x", before=self.opts_frame, padx=self._sp(20), pady=(0, 0))
            self.test_btn.configure(state="normal")
        else:
            self.ollama_frame.pack(fill="x", before=self.opts_frame, padx=self._sp(20), pady=(0, 0))
            self.test_btn.configure(state="disabled")
        self._fit_window()

    def _apply_preset(self, preset: dict) -> None:
        self._active_preset_id = str(preset.get("id") or "")
        if preset.get("api_base"):
            self.api_base_var.set(preset["api_base"])
        if preset.get("model"):
            self.cloud_model_var.set(preset["model"])
        self.vision_var.set(bool(preset.get("vision_enabled", False)))
        self.note_var.set(str(preset.get("note") or ""))
        self._refresh_segmented_styles()

    def _mark_clear_key(self) -> None:
        self._clear_key = True
        self.api_key_var.set("")
        self.key_lbl.configure(text="API Key（保存后将清除原 Key）", fg=self._err_fg)

    def _collect_settings(self) -> BrainSettings:
        typed_key = self.api_key_var.get().strip()
        if typed_key:
            final_key = typed_key
        elif self._clear_key:
            final_key = ""
        else:
            final_key = self.current.api_key
        return BrainSettings(
            provider=self.provider_var.get(),
            ollama_model=self.ollama_model_var.get().strip() or "gemma4:e2b",
            api_base=self.api_base_var.get().strip(),
            api_key=final_key,
            cloud_model=self.cloud_model_var.get().strip(),
            vision_enabled=bool(self.vision_var.get()),
            restore_anchor=bool(self.anchor_var.get()),
            thinking_mode=self.thinking_var.get() or "low",
            auto_observe_after_action=bool(self.auto_obs_var.get()),
            asr_backend=self.current.asr_backend,
        )

    def _test_conn(self) -> None:
        if self._testing:
            return
        s = self._collect_settings()
        if not s.api_base or not s.cloud_model:
            self._set_status("请先填写 API Base URL 和模型名称", self._err_fg)
            return
        self._testing = True
        self.test_btn.configure(state="disabled", text="测试中…")
        self._set_status(f"正在测试 {s.cloud_model} ...", self._theme.accent)

        def _bg() -> None:
            cli = OpenAICompatBrainClient(
                api_base=s.api_base,
                api_key=s.api_key,
                model=s.cloud_model,
                vision_enabled=s.vision_enabled,
            )
            ok, ms, msg = cli.test_connection()

            def _done() -> None:
                self._testing = False
                try:
                    self.test_btn.configure(state="normal", text="测试连接")
                    if ok:
                        self._set_status(f"连接成功！延迟 {ms:.0f} ms（回复：{msg[:24]}）", self._ok_fg)
                    else:
                        self._set_status(f"连接失败：{msg}", self._err_fg)
                except tk.TclError:
                    pass

            try:
                self.win.after(0, _done)
            except tk.TclError:
                pass

        threading.Thread(target=_bg, daemon=True).start()

    def _set_status(self, text: str, color: str) -> None:
        self.status_var.set(text)
        self.status_lbl.configure(fg=color)

    def _save_and_close(self) -> None:
        s = self._collect_settings()
        if s.provider == "cloud" and (not s.api_base or not s.cloud_model):
            self._set_status("云端模式下 API Base URL 和模型名称不能为空", self._err_fg)
            return
        save_settings(s)
        self.on_save(s)
        self.win.destroy()
