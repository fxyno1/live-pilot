"""
Dark-themed Settings dialog for Live Pilot (local Ollama vs Cloud OpenAI-compatible API).

Features:
- One-click presets: DeepSeek, Qwen-VL, Gemini, OpenAI, Custom.
- API Key masked input (leave blank to keep existing saved key, explicit clear button).
- Async "测试连接" button so the UI never freezes.
- Toggle for cloud vision (multimodal screenshots) and Skydive dual-cursor anchor restore.
- Hot-applies settings without restarting the overlay.
"""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

from .cloud_brain import (
    CLOUD_PRESETS,
    SETTINGS_PATH,
    BrainSettings,
    OpenAICompatBrainClient,
    list_local_ollama_models,
    save_settings,
)
from .session_logger import LOG_DIR, open_log_dir

BG = "#0F172A"
CARD_BG = "#162033"
INPUT_BG = "#1E293B"
BORDER = "#334155"
FG = "#F8FAFC"
MUTED = "#94A3B8"
ACCENT = "#0EA5E9"
ACCENT_HOVER = "#0284C7"
OK_GREEN = "#22C55E"
ERR_RED = "#EF4444"
FONT = "Microsoft YaHei UI"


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

        win = tk.Toplevel(parent)
        self.win = win
        win.title("Live Pilot 设置")
        win.configure(bg=BG)
        win.resizable(True, True)
        win.attributes("-topmost", True)
        win.grab_set()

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

        self._build_ui()
        self._sync_mode()
        self._fit_window()
        win.protocol("WM_DELETE_WINDOW", win.destroy)

    def _sp(self, px: float) -> int:
        return int(round(px * self.dpi_scale))

    def _fit_window(self) -> None:
        self.win.update_idletasks()
        min_w = self._sp(520)
        req_w = max(min_w, self.win.winfo_reqwidth() + self._sp(8))
        req_h = self.win.winfo_reqheight() + self._sp(8)
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        req_w = min(req_w, sw - self._sp(40))
        req_h = min(req_h, sh - self._sp(60))
        self.win.geometry(f"{req_w}x{req_h}+{(sw - req_w) // 2}+{(sh - req_h) // 2}")
        self.win.minsize(min_w, min(req_h, self._sp(460)))

    def _build_ui(self) -> None:
        sp = self._sp
        pad = {"padx": sp(18)}
        wrap_w = sp(460)

        # Header
        tk.Label(self.win, text="大脑模型与光标设置", bg=BG, fg=FG, font=(FONT, 12, "bold"), anchor="w").pack(fill="x", pady=(sp(14), sp(2)), **pad)
        tk.Label(self.win, text="Key 仅保存在本机用户目录，不进 Git 仓库", bg=BG, fg=MUTED, font=(FONT, 8), anchor="w").pack(fill="x", pady=(0, sp(10)), **pad)

        # Provider radio bar
        mode_row = tk.Frame(self.win, bg=CARD_BG, highlightthickness=1, highlightbackground=BORDER)
        mode_row.pack(fill="x", pady=(0, sp(10)), **pad)
        tk.Label(mode_row, text="推理模式", bg=CARD_BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(sp(12), sp(8)), pady=sp(8))
        for val, lbl in (("ollama", "本地 Ollama"), ("cloud", "云端 API")):
            tk.Radiobutton(
                mode_row, text=lbl, value=val, variable=self.provider_var,
                command=self._sync_mode,
                bg=CARD_BG, fg=FG, selectcolor=INPUT_BG, activebackground=CARD_BG, activeforeground=FG,
                font=(FONT, 9, "bold"), cursor="hand2",
            ).pack(side="left", padx=sp(8), pady=sp(6))

        # Local Ollama panel
        self.ollama_frame = tk.Frame(self.win, bg=CARD_BG, highlightthickness=1, highlightbackground=BORDER)
        tk.Label(self.ollama_frame, text="本地模型（Ollama 模型目录）", bg=CARD_BG, fg=MUTED, font=(FONT, 9), anchor="w").pack(fill="x", padx=sp(12), pady=(sp(10), sp(4)))
        local_models = list_local_ollama_models()
        style = ttk.Style(self.win)
        style.configure("LP.TCombobox", fieldbackground=INPUT_BG, background=INPUT_BG, foreground=FG)
        self.ollama_combo = ttk.Combobox(self.ollama_frame, textvariable=self.ollama_model_var, values=local_models, state="normal", font=("Consolas", 10))
        self.ollama_combo.pack(fill="x", padx=sp(12), pady=(0, sp(8)))
        tk.Label(self.ollama_frame, text="gemma4:e2b 快但推理弱；qwen3-vl:8b 更聪明但占满 8GB 显存且较慢。", bg=CARD_BG, fg=MUTED, font=(FONT, 8), anchor="w", wraplength=wrap_w, justify="left").pack(fill="x", padx=sp(12), pady=(0, sp(10)))

        # Cloud API panel
        self.cloud_frame = tk.Frame(self.win, bg=CARD_BG, highlightthickness=1, highlightbackground=BORDER)
        tk.Label(self.cloud_frame, text="快捷预设", bg=CARD_BG, fg=MUTED, font=(FONT, 9), anchor="w").pack(fill="x", padx=sp(12), pady=(sp(8), sp(4)))
        preset_bar = tk.Frame(self.cloud_frame, bg=CARD_BG)
        preset_bar.pack(fill="x", padx=sp(12), pady=(0, sp(4)))
        short_labels = {"qwen_vl": "Qwen-VL"}
        for p in CLOUD_PRESETS:
            tk.Button(
                preset_bar, text=short_labels.get(p["id"], p["label"]),
                command=lambda pr=p: self._apply_preset(pr),
                bg=INPUT_BG, fg=FG, activebackground=ACCENT, activeforeground="#FFFFFF",
                relief="flat", font=(FONT, 8, "bold"), padx=sp(8), pady=sp(4), cursor="hand2",
            ).pack(side="left", padx=(0, sp(6)))
        tk.Label(self.cloud_frame, textvariable=self.note_var, bg=CARD_BG, fg="#38BDF8", font=(FONT, 8), anchor="w", wraplength=wrap_w, justify="left").pack(fill="x", padx=sp(12), pady=(sp(2), sp(6)))

        def _labeled_entry(parent: tk.Frame, title: str, var: tk.StringVar, show: str = "") -> tk.Entry:
            tk.Label(parent, text=title, bg=CARD_BG, fg=MUTED, font=(FONT, 9), anchor="w").pack(fill="x", padx=sp(12), pady=(sp(3), sp(2)))
            e = tk.Entry(parent, textvariable=var, show=show, bg=INPUT_BG, fg=FG, insertbackground="#38BDF8", relief="flat", font=("Consolas", 10))
            e.pack(fill="x", padx=sp(12), pady=(0, sp(4)), ipady=sp(4))
            return e

        _labeled_entry(self.cloud_frame, "API Base URL", self.api_base_var)
        _labeled_entry(self.cloud_frame, "模型名称（Model ID）", self.cloud_model_var)

        key_hdr = tk.Frame(self.cloud_frame, bg=CARD_BG)
        key_hdr.pack(fill="x", padx=sp(12), pady=(sp(3), sp(2)))
        has_key_txt = "API Key（已保存，留空则保持不变）" if self.current.api_key else "API Key"
        self.key_lbl = tk.Label(key_hdr, text=has_key_txt, bg=CARD_BG, fg=MUTED, font=(FONT, 9), anchor="w")
        self.key_lbl.pack(side="left")
        if self.current.api_key:
            tk.Button(
                key_hdr, text="清除 Key", command=self._mark_clear_key,
                bg=CARD_BG, fg="#FDA4AF", activebackground=INPUT_BG, relief="flat", font=(FONT, 8), cursor="hand2",
            ).pack(side="right")
        self.key_entry = tk.Entry(self.cloud_frame, textvariable=self.api_key_var, show="•", bg=INPUT_BG, fg=FG, insertbackground="#38BDF8", relief="flat", font=("Consolas", 10))
        self.key_entry.pack(fill="x", padx=sp(12), pady=(0, sp(6)), ipady=sp(4))

        tk.Checkbutton(
            self.cloud_frame,
            text="云端模型支持看截图（DeepSeek 文本勿勾；Qwen-VL/Gemini/GPT 可勾）",
            variable=self.vision_var,
            bg=CARD_BG, fg=FG, selectcolor=INPUT_BG, activebackground=CARD_BG, activeforeground=FG,
            font=(FONT, 8), anchor="w", wraplength=wrap_w, justify="left",
        ).pack(fill="x", padx=sp(10), pady=(sp(2), sp(4)))

        # Thinking / reasoning effort selector
        think_row = tk.Frame(self.cloud_frame, bg=CARD_BG)
        think_row.pack(fill="x", padx=sp(12), pady=(sp(2), sp(10)))
        tk.Label(think_row, text="思考强度", bg=CARD_BG, fg=MUTED, font=(FONT, 9)).pack(side="left", padx=(0, sp(8)))
        for val, lbl in (("disabled", "关闭"), ("low", "低"), ("medium", "中"), ("high", "高"), ("default", "默认")):
            tk.Radiobutton(
                think_row, text=lbl, value=val, variable=self.thinking_var,
                bg=CARD_BG, fg=FG, selectcolor=INPUT_BG, activebackground=CARD_BG, activeforeground=FG,
                font=(FONT, 8, "bold"), cursor="hand2",
            ).pack(side="left", padx=sp(4))

        # Common cursor option
        opts = tk.Frame(self.win, bg=CARD_BG, highlightthickness=1, highlightbackground=BORDER)
        opts.pack(fill="x", pady=(sp(8), sp(6)), **pad)
        self.opts_frame = opts
        tk.Checkbutton(
            opts,
            text="点击/滚动后将系统鼠标归位到原位置（Skydive 打标让位注入，动鼠标立即归还控制权）",
            variable=self.anchor_var,
            bg=CARD_BG, fg=FG, selectcolor=INPUT_BG, activebackground=CARD_BG, activeforeground=FG,
            font=(FONT, 8), anchor="w", wraplength=wrap_w, justify="left",
        ).pack(fill="x", padx=sp(10), pady=(sp(7), sp(2)))
        tk.Checkbutton(
            opts,
            text="动作后自动回传新画面（减少重复看屏、明显提速）",
            variable=self.auto_obs_var,
            bg=CARD_BG, fg=FG, selectcolor=INPUT_BG, activebackground=CARD_BG, activeforeground=FG,
            font=(FONT, 8), anchor="w", wraplength=wrap_w, justify="left",
        ).pack(fill="x", padx=sp(10), pady=(sp(2), sp(7)))

        # Status line
        self.status_lbl = tk.Label(self.win, textvariable=self.status_var, bg=BG, fg=MUTED, font=(FONT, 8), anchor="w", wraplength=wrap_w, justify="left")
        self.status_lbl.pack(fill="x", pady=(sp(2), sp(8)), **pad)

        # Bottom action buttons
        btns = tk.Frame(self.win, bg=BG)
        btns.pack(fill="x", pady=(0, sp(14)), **pad)
        self.test_btn = tk.Button(
            btns, text="测试连接", command=self._test_conn,
            bg=INPUT_BG, fg=FG, activebackground="#334155", relief="flat",
            font=(FONT, 9, "bold"), padx=sp(12), pady=sp(6), cursor="hand2",
        )
        self.test_btn.pack(side="left")

        tk.Button(
            btns, text="打开日志", command=lambda: open_log_dir(LOG_DIR),
            bg=INPUT_BG, fg=MUTED, activebackground="#334155", relief="flat",
            font=(FONT, 9), padx=sp(12), pady=sp(6), cursor="hand2",
        ).pack(side="left", padx=(sp(8), 0))

        tk.Button(
            btns, text="保存并应用", command=self._save_and_close,
            bg=ACCENT, fg="#FFFFFF", activebackground=ACCENT_HOVER, relief="flat",
            font=(FONT, 9, "bold"), padx=sp(16), pady=sp(6), cursor="hand2",
        ).pack(side="right", padx=(sp(8), 0))
        tk.Button(
            btns, text="取消", command=self.win.destroy,
            bg=INPUT_BG, fg=MUTED, activebackground="#334155", relief="flat",
            font=(FONT, 9), padx=sp(12), pady=sp(6), cursor="hand2",
        ).pack(side="right")

    def _sync_mode(self) -> None:
        is_cloud = self.provider_var.get() == "cloud"
        self.ollama_frame.pack_forget()
        self.cloud_frame.pack_forget()
        if is_cloud:
            self.cloud_frame.pack(fill="x", before=self.opts_frame, padx=self._sp(18), pady=(0, 0))
            self.test_btn.configure(state="normal")
        else:
            self.ollama_frame.pack(fill="x", before=self.opts_frame, padx=self._sp(18), pady=(0, 0))
            self.test_btn.configure(state="disabled")
        self._fit_window()

    def _apply_preset(self, preset: dict) -> None:
        if preset.get("api_base"):
            self.api_base_var.set(preset["api_base"])
        if preset.get("model"):
            self.cloud_model_var.set(preset["model"])
        self.vision_var.set(bool(preset.get("vision_enabled", False)))
        self.note_var.set(str(preset.get("note") or ""))

    def _mark_clear_key(self) -> None:
        self._clear_key = True
        self.api_key_var.set("")
        self.key_lbl.configure(text="API Key（保存后将清除原 Key）", fg="#FDA4AF")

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
            self._set_status("请先填写 API Base URL 和模型名称", ERR_RED)
            return
        self._testing = True
        self.test_btn.configure(state="disabled", text="测试中…")
        self._set_status(f"正在测试 {s.cloud_model} ...", "#38BDF8")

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
                        self._set_status(f"连接成功！延迟 {ms:.0f} ms（回复：{msg[:24]}）", OK_GREEN)
                    else:
                        self._set_status(f"连接失败：{msg}", ERR_RED)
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
            self._set_status("云端模式下 API Base URL 和模型名称不能为空", ERR_RED)
            return
        save_settings(s)
        self.on_save(s)
        self.win.destroy()
