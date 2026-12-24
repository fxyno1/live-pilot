"""
Unified Tool Registry, JSON Schema validator, and 5-domain desktop tool suite (Live Pilot v0.5).

Design guarantees:
- Zero hardcoded application names or regex intent routing.
- Every tool has a formal JSON Schema, structured `ToolResult`, explicit `side_effect` / `sensitive`
  flags, and deterministic validation before execution.
- ZERO system mouse injection (`SendInput` mouse, `SetCursorPos`, `mouse_event`, cursor hiding).
  Window activation (`activate_window`, `restore_window`, `launch_application`) is cleanly
  separated from moving the user's physical mouse.
- Reuses all battle-tested Live Pilot execution backends (`ScreenAgent` / `ScreenExecutor`,
  `ExplorerUiaWorker`, `DirectWindowMessageDriver`, `IsolatedBrowserCdpBackend`, `doc_actions`,
  `LocalFastGrounder`, `AppIndex`).
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .app_handoff import WindowInfo
from .app_index import (
    AppIndex,
    activate_window_hwnd,
    close_window_hwnd,
    get_foreground_focus_info,
    get_ms_since_last_user_input,
    get_window_rect,
    is_window_elevated,
    minimize_window_hwnd,
)

# Streamlined high-separation Skydive-style visual-first tool subset (default for AgentBrain).
CORE_TOOL_NAMES: Tuple[str, ...] = (
    "observe_screen",
    "list_windows",
    "inspect_window",
    "locate_element",
    "locate_icon",
    "get_recent_actions",
    "search_apps",
    "launch_application",
    "activate_window",
    "minimize_window",
    "close_window",
    "click_at",
    "click",
    "double_click",
    "right_click",
    "drag",
    "scroll_at",
    "draw_annotation",
    "clear_annotations",
    "type_text",
    "press_key",
    "hotkey",
    "search_files",
    "read_document",
    "reply_user",
)
from .assistant_local import check
from .doc_actions import READABLE_EXTS, read_document_safe, validate_safe_path
from .observers.pure_visual_pilot import get_window_pid
from .screen_agent import (
    ScreenAgent,
    ScreenCommand,
    ScreenMatch,
    capture_screen,
    capture_window_frame,
    find_text_on_screen,
    is_sensitive_action,
    snapshot_window,
)


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    status: str
    verified: bool = False
    data: Dict[str, Any] = field(default_factory=dict)
    error: str = ""
    side_effect: bool = False
    outcome_unknown: bool = False
    user_label: str = ""

    def to_model_payload(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "ok": self.ok,
            "status": self.status,
            "verified": self.verified,
        }
        if self.data:
            out["data"] = self.data
        if self.error:
            out["error"] = self.error
        if self.outcome_unknown:
            out["outcome_unknown"] = True
        return out


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: Dict[str, Any]
    handler: Callable[[Dict[str, Any], Any], ToolResult]
    side_effect: bool = False
    sensitive: bool = False
    progress_label: str = ""

    def to_ollama_tool(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _validate_args(schema: Dict[str, Any], args: Any) -> Tuple[bool, str, Dict[str, Any]]:
    if args is None:
        args = {}
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip() else {}
        except Exception:
            return False, "工具参数不是有效 JSON 对象", {}
    if not isinstance(args, dict):
        return False, "工具参数必须是对象", {}
    req = schema.get("required") or []
    for k in req:
        if k not in args or args[k] is None:
            return False, f"缺少必需参数：{k}", {}
    props = schema.get("properties") or {}
    clean: Dict[str, Any] = {}
    for k, v in args.items():
        if k not in props:
            continue
        spec = props[k]
        t = spec.get("type")
        if t == "string" and not isinstance(v, str):
            v = str(v)
        elif t == "integer":
            try:
                v = int(v)
            except Exception:
                return False, f"参数 {k} 必须是整数", {}
        elif t == "boolean" and not isinstance(v, bool):
            v = str(v).strip().lower() in ("1", "true", "yes")
        enum = spec.get("enum")
        if enum and v not in enum:
            return False, f"参数 {k} 必须在 {enum} 中", {}
        clean[k] = v
    return True, "", clean


class ToolRegistry:
    """Formal registry supporting validation, Ollama native tool export, and uniform receipts."""

    def __init__(self) -> None:
        self._tools: Dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.name] = spec

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._tools.get(name)

    def names(self) -> List[str]:
        return list(self._tools.keys())

    def specs(self) -> List[ToolSpec]:
        return list(self._tools.values())

    def to_ollama_tools(self, allowed_names: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        if allowed_names is None:
            return [t.to_ollama_tool() for t in self._tools.values()]
        allow = set(allowed_names)
        return [t.to_ollama_tool() for name, t in self._tools.items() if name in allow]

    def execute(self, name: str, raw_args: Any, token: Any) -> ToolResult:
        check(token)
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(False, "unknown_tool", error=f"未知工具：{name}")
        ok, err, args = _validate_args(spec.parameters, raw_args)
        if not ok:
            return ToolResult(False, "invalid_args", error=err)
        try:
            res = spec.handler(args, token)
            return res
        except Exception as exc:
            # Propagate cancellation directly so the agent aborts immediately!
            if type(exc).__name__ == "Cancelled":
                raise
            return ToolResult(
                False,
                "error",
                error=str(exc)[:240],
                side_effect=spec.side_effect,
                outcome_unknown=spec.side_effect,
            )


def _allowed_user_roots() -> List[Path]:
    home = Path.home()
    roots = [home / "Desktop", home / "Downloads", home / "Documents"]
    return [r for r in roots if r.is_dir()]


def _pick_safe_root(path_str: str, extra_roots: Sequence[str] = ()) -> Optional[str]:
    p = Path(path_str)
    if not p.is_absolute():
        return None
    try:
        resolved = p.resolve(strict=False)
    except OSError:
        return None
    cands = [Path(r) for r in extra_roots if r] + _allowed_user_roots()
    for r in cands:
        try:
            rr = r.resolve(strict=True)
            resolved.relative_to(rr)
            return str(rr)
        except Exception:
            continue
    return None


def build_default_tool_registry(
    *,
    app_index: AppIndex,
    screen_agent: ScreenAgent,
    uia: Any,
    grounder: Any,
    recent_actions_getter: Callable[[], List[Dict[str, Any]]],
    exclude_hwnds_getter: Callable[[], Sequence[int]] = lambda: (),
    on_status: Callable[[str], None] = lambda _s: None,
    on_document_preview: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_draft_preview: Optional[Callable[[str, str], None]] = None,
    extra_file_roots: Sequence[str] = (),
    visual_mouse: Optional[Any] = None,
    on_draw: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_clear_annotations: Optional[Callable[[], None]] = None,
    cloud_vision_getter: Optional[Callable[[], Any]] = None,
) -> ToolRegistry:
    """Register all 5 general desktop-control domains into a unified `ToolRegistry`."""
    reg = ToolRegistry()

    def _locate_icon_norm_xy(desc: str, jpeg_bytes: bytes, token: Any) -> Tuple[Tuple[int, int], str]:
        """Prefer active cloud VLM (`supports_vision=True`) for fast zero-VRAM icon grounding; fall back to local qwen3-vl."""
        cli = cloud_vision_getter() if callable(cloud_vision_getter) else None
        if cli is not None and bool(getattr(cli, "supports_vision", False)) and hasattr(cli, "locate_icon"):
            try:
                xy = cli.locate_icon(desc, jpeg_bytes, token)
                return xy, "cloud_vlm"
            except Exception as exc:
                if type(exc).__name__ == "Cancelled":
                    raise
        xy_local = screen_agent.model.icon(desc, jpeg_bytes, token)
        return xy_local, "local_vlm"

    def _active_hwnd() -> int:
        t = getattr(screen_agent, "active_target", None)
        if t is not None and int(getattr(t, "hwnd", 0)):
            return int(t.hwnd)
        return 0

    def _active_pid(hwnd: int) -> int:
        t = getattr(screen_agent, "active_target", None)
        if t is not None and int(getattr(t, "hwnd", 0)) == hwnd:
            return int(getattr(t, "pid", 0))
        return get_window_pid(hwnd)

    def _resolve_win_arg(hwnd_arg: int, query_arg: str = "") -> Tuple[Optional[WindowInfo], str]:
        wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        q = (query_arg or "").strip()
        if q:
            from .app_handoff import resolve_open_window
            res = resolve_open_window(q, wins, exclude_hwnds=exclude_hwnds_getter())
            if res.status == "matched" and res.window is not None:
                return res.window, ""
            if res.status == "ambiguous":
                return None, f"匹配到多个名为「{q}」的窗口，请指定编号：{[(c.hwnd, c.title[:30]) for c in res.choices[:4]]}"
            # Also try exact substring match on raw title (e.g., arbitrary custom window titles!)
            sub_hits = [w for w in wins if q.casefold() in w.title.casefold() or q.casefold() in (w.display_app_name or "").casefold()]
            if len(sub_hits) == 1:
                return sub_hits[0], ""
            if len(sub_hits) > 1:
                return None, f"匹配到多个窗口：{[(c.hwnd, c.title[:30]) for c in sub_hits[:4]]}"
            return None, f"未找到名为「{q}」的打开窗口"
        if hwnd_arg:
            for w in wins:
                if int(w.hwnd) == int(hwnd_arg):
                    return w, ""
            return None, f"窗口 HWND={hwnd_arg} 已关闭或不可见"
        cur = getattr(screen_agent, "active_target", None)
        if cur is not None:
            for w in wins:
                if int(w.hwnd) == int(cur.hwnd):
                    return w, ""
        return (wins[0], "") if wins else (None, "当前没有可用的工作窗口")

    # ── 1. Environment Observation ──────────────────────────────────────────

    def _h_observe_screen(args: Dict[str, Any], token: Any) -> ToolResult:
        on_status("正在查看屏幕")
        wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        frame = screen_agent.capture_fn()
        lines_txt: List[str] = []
        elements: List[Dict[str, Any]] = []
        if args.get("include_ocr", True):
            ocr_res = grounder.ocr.recognize(frame.jpeg_bytes)
            if ocr_res.get("ok"):
                from .visual_mouse import extract_ocr_elements_with_xy
                elements = extract_ocr_elements_with_xy(
                    ocr_res,
                    origin_x=getattr(frame, "origin_x", 0),
                    origin_y=getattr(frame, "origin_y", 0),
                    limit=42,
                    frame_width=frame.width,
                    frame_height=frame.height,
                )
                lines_txt = [e["text"] for e in elements[:36]]
        fg = get_foreground_focus_info()
        fg_win = next((w for w in wins if int(w.hwnd) == int(fg.get("fg_hwnd") or 0)), None)
        cur = getattr(screen_agent, "active_target", None)
        return ToolResult(
            True,
            "observed",
            verified=True,
            data={
                "screen_size": [frame.width, frame.height],
                "foreground": {"hwnd": fg_win.hwnd, "app": fg_win.display_app_name, "title": fg_win.title[:56]} if fg_win else {"hwnd": fg.get("fg_hwnd", 0)},
                "active_target": {"hwnd": cur.hwnd, "title": cur.title[:56], "app": cur.display_app_name} if cur else None,
                "elements": elements,
                "text_preview": lines_txt[:24],
                "windows": [
                    {
                        "hwnd": w.hwnd,
                        "title": w.title[:56],
                        "app": w.display_app_name or w.exe_name,
                        "exe": w.exe_name,
                        "minimized": w.is_minimized,
                    }
                    for w in wins[:18]
                ],
                "ocr_sample": lines_txt[:30],
            },
        )

    def _h_capture_region(args: Dict[str, Any], token: Any) -> ToolResult:
        frame = screen_agent.capture_fn()
        x0 = max(0, min(frame.width - 1, int(args["x0"])))
        y0 = max(0, min(frame.height - 1, int(args["y0"])))
        x1 = max(x0 + 1, min(frame.width, int(args["x1"])))
        y1 = max(y0 + 1, min(frame.height, int(args["y1"])))
        crop = frame.image.crop((x0, y0, x1, y1))
        import io
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=85)
        ocr_res = grounder.ocr.recognize(buf.getvalue())
        texts = [str(ln.get("text") or "").strip() for ln in (ocr_res.get("lines") or [])[:30] if str(ln.get("text") or "").strip()]
        return ToolResult(True, "captured", verified=True, data={"rect": [x0, y0, x1, y1], "texts": texts})

    def _h_get_active_window(_args: Dict[str, Any], _token: Any) -> ToolResult:
        import ctypes
        fg = int(ctypes.windll.user32.GetForegroundWindow() or 0) if hasattr(ctypes, "windll") else 0
        wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        hit = next((w for w in wins if int(w.hwnd) == fg), None)
        cur = getattr(screen_agent, "active_target", None)
        return ToolResult(
            True,
            "ok",
            verified=True,
            data={
                "foreground": {"hwnd": hit.hwnd, "pid": hit.pid, "app": hit.display_app_name, "title": hit.title[:60], "exe": hit.exe_name} if hit else {"hwnd": fg},
                "bound_target": {"hwnd": cur.hwnd, "pid": cur.pid, "app": cur.display_app_name, "title": cur.title[:60]} if cur else None,
            },
        )

    def _h_list_windows(args: Dict[str, Any], _token: Any) -> ToolResult:
        wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        total_open = len(wins)
        flt = str(args.get("query") or "").strip().casefold()
        if flt:
            wins = [w for w in wins if flt in w.title.casefold() or flt in (w.display_app_name or "").casefold() or flt in (w.exe_name or "").casefold()]
        return ToolResult(
            True,
            "ok",
            verified=True,
            data={
                "total_open_windows": total_open,
                "count": len(wins),
                "windows": [
                    {
                        "hwnd": w.hwnd,
                        "pid": w.pid,
                        "app": w.display_app_name or w.exe_name,
                        "exe": w.exe_name,
                        "cls": w.cls,
                        "title": w.title[:64],
                        "minimized": w.is_minimized,
                    }
                    for w in wins[:40]
                ],
            },
        )

    def _h_inspect_window(args: Dict[str, Any], token: Any) -> ToolResult:
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        info = uia.inspect_window(win.hwnd, win.pid, expected_class=win.cls, expected_exe=win.exe_name)
        data = dict(info) if isinstance(info, dict) else {"raw": str(info)}
        data.update({"hwnd": win.hwnd, "pid": win.pid, "app": win.display_app_name, "title": win.title[:60]})
        if win.cls == "CabinetWClass":
            exp = uia.inspect_explorer(win.hwnd, win.pid)
            if exp.ok:
                data["folder_path"] = exp.folder_path
                data["items"] = [it.name for it in exp.items[:25]]
                data["selected"] = [it.name for it in exp.selected_items[:10]]
        return ToolResult(bool(data.get("ok", True)), "inspected", verified=True, data=data)

    def _h_list_ui_elements(args: Dict[str, Any], _token: Any) -> ToolResult:
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        info = uia.inspect_window(win.hwnd, win.pid, expected_class=win.cls, expected_exe=win.exe_name)
        labels = list((info or {}).get("control_labels") or [])[:40]
        return ToolResult(
            bool((info or {}).get("ok")),
            "ok",
            verified=bool((info or {}).get("ok")),
            data={
                "hwnd": win.hwnd,
                "controls": labels,
                "input_candidates_count": (info or {}).get("input_candidates_count", 0),
                "unique_writable_input_name": (info or {}).get("unique_writable_input_name", ""),
                "unique_writable_input_empty": (info or {}).get("unique_writable_input_empty"),
            },
            error=str((info or {}).get("error") or ""),
        )

    def _h_read_screen_text(args: Dict[str, Any], _token: Any) -> ToolResult:
        hwnd = int(args.get("hwnd") or 0)
        if hwnd:
            fr = capture_window_frame(hwnd)
            if fr is None:
                return ToolResult(False, "capture_failed", error="无法捕获指定窗口画面")
        else:
            fr = screen_agent.capture_fn()
        ocr = grounder.ocr.recognize(fr.jpeg_bytes)
        lines = [str(ln.get("text") or "").strip() for ln in (ocr.get("lines") or [])[:60] if str(ln.get("text") or "").strip()]
        return ToolResult(bool(ocr.get("ok")), "ok", verified=bool(ocr.get("ok")), data={"lines": lines, "size": [fr.width, fr.height]})

    def _h_locate_element(args: Dict[str, Any], token: Any) -> ToolResult:
        q = str(args["target"])
        on_status(f"正在查找「{q[:16]}」")
        out = screen_agent.run_command(ScreenCommand("locate", target=q, raw=q), token, allow_control=False)
        return ToolResult(
            out.status in ("located", "ambiguous"),
            out.status,
            verified=out.status == "located",
            data={
                "matches": [{"text": m.text, "bbox": list(m.bbox), "xy": list(m.center_xy), "source": m.source} for m in out.matches[:6]],
                "message": out.message,
            },
            error="" if out.status in ("located", "ambiguous") else out.message,
        )

    def _h_locate_icon(args: Dict[str, Any], token: Any) -> ToolResult:
        desc = str(args["description"])
        on_status("正在看屏定位")
        fr = screen_agent.capture_fn()
        try:
            (nx, ny), src = _locate_icon_norm_xy(desc, fr.get_vlm_jpeg(max_edge=960), token)
            px = fr.origin_x + int(round(nx * (fr.width - 1) / 1000.0))
            py = fr.origin_y + int(round(ny * (fr.height - 1) / 1000.0))
            bbox = [max(0, px - 32), max(0, py - 24), min(fr.width, px + 32), min(fr.height, py + 24)]
            screen_agent.on_boxes([ScreenMatch(desc, tuple(bbox), (px, py), src)], False)
            screen_agent.on_point(px, py, "hover", desc, tuple(bbox))
            return ToolResult(True, "located", verified=True, data={"xy": [px, py], "bbox": bbox, "source": src})
        except Exception as err:
            if type(err).__name__ == "Cancelled":
                raise
            return ToolResult(False, "not_found", error=str(err)[:160])

    def _h_get_recent_actions(_args: Dict[str, Any], _token: Any) -> ToolResult:
        return ToolResult(True, "ok", verified=True, data={"actions": recent_actions_getter()[-12:]})

    def _h_wait_for_change(args: Dict[str, Any], token: Any) -> ToolResult:
        wait_ms = max(100, min(5000, int(args.get("timeout_ms") or 1200)))
        hwnd = int(args.get("hwnd") or _active_hwnd())
        from .screen_agent import compute_screen_diff
        f0 = capture_window_frame(hwnd) if hwnd else screen_agent.capture_fn()
        if f0 is None:
            return ToolResult(False, "capture_failed", error="无法获取基线画面")
        deadline = time.perf_counter() + wait_ms / 1000.0
        while time.perf_counter() < deadline:
            check(token)
            token.wait(0.2)
            f1 = capture_window_frame(hwnd) if hwnd else screen_agent.capture_fn()
            if f1 is None:
                continue
            d = compute_screen_diff(f0.image, f1.image, window_isolated=bool(hwnd))
            if d.responded:
                return ToolResult(True, "changed", verified=True, data={"frac": round(d.full_frac_changed, 4), "changed_px": d.changed_pixels})
        return ToolResult(True, "no_change", verified=False, data={"waited_ms": wait_ms})

    reg.register(ToolSpec("observe_screen", "Observe the current desktop screen, open windows, and visible OCR text.", {"type": "object", "properties": {"include_ocr": {"type": "boolean"}}}, _h_observe_screen, progress_label="正在查看屏幕"))
    reg.register(ToolSpec("capture_region", "Crop a screen rectangle and OCR the text inside it.", {"type": "object", "required": ["x0", "y0", "x1", "y1"], "properties": {"x0": {"type": "integer"}, "y0": {"type": "integer"}, "x1": {"type": "integer"}, "y1": {"type": "integer"}}}, _h_capture_region))
    reg.register(ToolSpec("get_active_window", "Get the current foreground window and Pilot bound target.", {"type": "object", "properties": {}}, _h_get_active_window))
    reg.register(ToolSpec("list_windows", "List currently open desktop windows (including minimized state, exe, pid, hwnd).", {"type": "object", "properties": {"query": {"type": "string"}}}, _h_list_windows, progress_label="正在查看窗口"))
    reg.register(ToolSpec("inspect_window", "Inspect a window's UIA controls, writable input fields, or Explorer folder contents.", {"type": "object", "properties": {"hwnd": {"type": "integer"}}}, _h_inspect_window))
    reg.register(ToolSpec("list_ui_elements", "List bounded UIA control labels and input field metadata for a window.", {"type": "object", "properties": {"hwnd": {"type": "integer"}}}, _h_list_ui_elements))
    reg.register(ToolSpec("read_screen_text", "Run OCR on a window or the full screen.", {"type": "object", "properties": {"hwnd": {"type": "integer"}}}, _h_read_screen_text))
    reg.register(ToolSpec("locate_element", "Locate visible text on screen and move Pilot pointer to highlight it without clicking.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, _h_locate_element, progress_label="正在定位目标"))
    reg.register(ToolSpec("locate_icon", "Locate a non-text visual icon or element using the local vision model.", {"type": "object", "required": ["description"], "properties": {"description": {"type": "string"}}}, _h_locate_icon, progress_label="正在看屏定位"))
    reg.register(ToolSpec("get_recent_actions", "Inspect recent tool execution receipts and results.", {"type": "object", "properties": {}}, _h_get_recent_actions))
    reg.register(ToolSpec("wait_for_change", "Wait briefly for a window or screen visual change.", {"type": "object", "properties": {"hwnd": {"type": "integer"}, "timeout_ms": {"type": "integer"}}}, _h_wait_for_change))

    # ── 2. App Discovery & Window Management ───────────────────────────────

    def _h_search_apps(args: Dict[str, Any], _token: Any) -> ToolResult:
        on_status("正在查找应用")
        q = str(args.get("query") or "")
        src = str(args.get("source") or "")
        cands = app_index.search_apps(q, source_filter=src, limit=int(args.get("limit") or 6), exclude_hwnds=exclude_hwnds_getter())
        data: Dict[str, Any] = {"query": q, "candidates": [c.to_compact_dict() for c in cands]}
        if not cands and any("\u4e00" <= ch <= "\u9fff" for ch in q):
            data["hint"] = "未找到中文名匹配；本机部分软件以英文名安装，请改用对应的英文产品名再调用一次 search_apps 或 list_windows。"
        return ToolResult(True, "ok", verified=True, data=data)

    def _h_search_running_apps(args: Dict[str, Any], _token: Any) -> ToolResult:
        q = str(args.get("query") or "")
        cands = app_index.search_running(q, exclude_hwnds=exclude_hwnds_getter())
        return ToolResult(True, "ok", verified=True, data={"candidates": [c.to_compact_dict() for c in cands[:12]]})

    def _h_launch_application(args: Dict[str, Any], token: Any) -> ToolResult:
        on_status("正在打开应用")
        app_id_or_target = str(args.get("launch_target") or args.get("app_id") or "")
        name_hint = str(args.get("name") or "")
        # Look up in index so arbitrary strings are never executed!
        installed = app_index.get_installed()
        entry = next((e for e in installed if e.launch_target == app_id_or_target or e.app_id == app_id_or_target), None)
        if entry is None and name_hint:
            hits = app_index.search_apps(name_hint, limit=3, exclude_hwnds=exclude_hwnds_getter())
            if len(hits) == 1 and hits[0].launch_target:
                entry_target = hits[0].launch_target
            elif hits and hits[0].match_score >= 0.92 and hits[0].launch_target:
                entry_target = hits[0].launch_target
            else:
                return ToolResult(False, "ambiguous" if len(hits) > 1 else "not_found", data={"candidates": [c.to_compact_dict() for c in hits]}, error="请指定具体的 launch_target 或消歧编号")
        elif entry is not None:
            entry_target = entry.launch_target
        else:
            return ToolResult(False, "not_indexed", error="未在本地应用索引中找到该启动目标，请先调用 search_apps")

        # Duplicate-launch guard: if this app already has an open window, reuse & activate it instead of opening a second instance!
        cur_open = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        target_exe = (entry.exe_name if entry is not None else "").lower()
        target_name_k = (entry.name if entry is not None else name_hint).strip().casefold()
        existing = None
        for w in cur_open:
            if target_exe and w.exe_name and w.exe_name.lower() == target_exe:
                existing = w
                break
            if target_name_k and w.display_app_name and w.display_app_name.strip().casefold() == target_name_k:
                existing = w
                break
        if existing is not None:
            on_status("正在切换窗口")
            ok_act = activate_window_hwnd(existing.hwnd, existing.pid, token, timeout_s=1.5)
            screen_agent.bind_window(existing)
            app_index.record_mention(existing.display_app_name or existing.title[:20])
            return ToolResult(
                ok_act,
                "reused_existing_window" if ok_act else "foreground_blocked",
                verified=ok_act,
                side_effect=True,
                data={"hwnd": existing.hwnd, "pid": existing.pid, "title": existing.title[:60], "app": existing.display_app_name, "reused": True},
                error="" if ok_act else "目标应用已打开，尝试置前被系统前台锁或权限拦截（未重复启动）",
            )

        before_hwnds = {w.hwnd for w in cur_open}
        ok, info = app_index.launch_app(entry_target, token)
        if not ok:
            return ToolResult(False, "launch_failed", error=info, side_effect=True)
        if entry is not None:
            app_index.record_mention(entry.name)
        # Wait briefly for a new window to appear so follow-up steps can bind it!
        new_win: Optional[WindowInfo] = None
        deadline = time.perf_counter() + 4.5
        while time.perf_counter() < deadline:
            check(token)
            token.wait(0.25)
            cur_wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
            added = [w for w in cur_wins if w.hwnd not in before_hwnds]
            if added:
                new_win = added[0]
                if entry and entry.exe_name:
                    exact = [w for w in added if w.exe_name.lower() == entry.exe_name.lower()]
                    if exact:
                        new_win = exact[0]
                break
        if new_win is not None:
            activated = activate_window_hwnd(new_win.hwnd, new_win.pid, token, timeout_s=1.2)
            screen_agent.bind_window(new_win)
            return ToolResult(True, "launched", verified=True, side_effect=True, data={"info": info, "hwnd": new_win.hwnd, "pid": new_win.pid, "title": new_win.title[:60], "exe": new_win.exe_name, "foreground": activated})
        return ToolResult(True, "launched_pending_window", verified=False, side_effect=True, data={"info": info})

    def _h_activate_window(args: Dict[str, Any], token: Any) -> ToolResult:
        q = str(args.get("query") or "")
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0), q)
        if win is None:
            installed_hits = app_index.search_apps(q, limit=3, exclude_hwnds=exclude_hwnds_getter()) if q else []
            data_nf: Dict[str, Any] = {}
            hint = ""
            if installed_hits:
                data_nf["installed_candidates"] = [c.to_compact_dict() for c in installed_hits]
                top_tgt = installed_hits[0].launch_target
                if top_tgt:
                    hint = f"该应用当前未打开，请先调用 launch_application(launch_target={top_tgt!r}, name={installed_hits[0].name!r}) 启动它。"
            return ToolResult(False, "not_found", data=data_nf, error=(hint or err))
        on_status("正在切换窗口")
        ms_idle = get_ms_since_last_user_input()
        ok = activate_window_hwnd(win.hwnd, win.pid, token)
        screen_agent.bind_window(win)
        app_index.record_mention(win.display_app_name or win.title[:20])
        if not ok and is_window_elevated(win.hwnd, win.pid):
            return ToolResult(
                False,
                "elevated_blocked",
                verified=False,
                side_effect=True,
                data={"hwnd": win.hwnd, "pid": win.pid, "title": win.title[:60], "app": win.display_app_name, "elevated": True, "ms_since_user_input": ms_idle},
                error="目标窗口以管理员权限（高完整性级别）运行，Windows UIPI 拦截了普通权限置前（未移动用户鼠标）",
            )
        return ToolResult(
            ok,
            "activated" if ok else "foreground_blocked",
            verified=ok,
            side_effect=True,
            data={"hwnd": win.hwnd, "pid": win.pid, "title": win.title[:60], "app": win.display_app_name, "ms_since_user_input": ms_idle},
            error="" if ok else "已尝试置前，但 Windows 前台锁或权限限制阻止了该窗口获取焦点（未移动用户鼠标）",
        )

    def _h_minimize_window(args: Dict[str, Any], _token: Any) -> ToolResult:
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0), str(args.get("query") or ""))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        if is_window_elevated(win.hwnd, win.pid):
            return ToolResult(False, "elevated_blocked", verified=False, data={"hwnd": win.hwnd, "elevated": True}, error="目标窗口以管理员权限运行，普通权限无法最小化它")
        ok = minimize_window_hwnd(win.hwnd, win.pid)
        return ToolResult(ok, "minimized" if ok else "failed", verified=ok, side_effect=True, data={"hwnd": win.hwnd, "title": win.title[:60]})

    def _h_close_window(args: Dict[str, Any], token: Any) -> ToolResult:
        raw_hwnd = int(args.get("hwnd") or 0)
        excl = set(exclude_hwnds_getter())
        if raw_hwnd and raw_hwnd in excl:
            return ToolResult(False, "blocked_self", error="不能关闭 Live Pilot 自身窗口")
        win, err = _resolve_win_arg(raw_hwnd, str(args.get("query") or ""))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        if int(win.hwnd) in excl:
            return ToolResult(False, "blocked_self", error="不能关闭 Live Pilot 自身窗口")
        if is_window_elevated(win.hwnd, win.pid):
            return ToolResult(False, "elevated_blocked", verified=False, data={"hwnd": win.hwnd, "title": win.title[:60], "elevated": True}, error="目标窗口以管理员权限（高完整性级别）运行，Windows UIPI 拦截了关闭消息（未强杀进程、未动系统鼠标）")
        on_status("正在关闭窗口")
        rect = get_window_rect(win.hwnd)
        if rect is not None and rect[0] > -10000 and rect[1] > -10000 and hasattr(screen_agent, "on_point"):
            # Animate Pilot's own colored pointer to the target window's top-right × button
            cx = max(rect[0] + 10, rect[2] - 22)
            cy = rect[1] + 18
            try:
                screen_agent.on_point(cx, cy, "click", "关闭", (cx - 18, cy - 14, cx + 18, cy + 14))
            except Exception:
                pass
        closed, status = close_window_hwnd(win.hwnd, win.pid, token)
        if status == "closed":
            if getattr(screen_agent, "active_target", None) and int(screen_agent.active_target.hwnd) == int(win.hwnd):
                screen_agent.active_target = None
            return ToolResult(True, "closed", verified=True, side_effect=True, data={"hwnd": win.hwnd, "title": win.title[:60], "app": win.display_app_name, "delivery": "wm_close", "system_mouse_injected": False})
        if status == "prompted":
            return ToolResult(False, "prompted", verified=False, side_effect=True, data={"hwnd": win.hwnd, "title": win.title[:60], "delivery": "wm_close"}, error="已发送关闭请求，目标应用弹出了确认/保存对话框，请用户自行确认")
        return ToolResult(False, status, verified=False, side_effect=True, data={"hwnd": win.hwnd, "title": win.title[:60], "delivery": "wm_close"}, error="已发送关闭请求，但窗口仍未关闭（可能最小化到托盘或忽略 WM_CLOSE，未强杀进程、未动系统鼠标）")

    def _h_switch_window(args: Dict[str, Any], _token: Any) -> ToolResult:
        hwnd = int(args.get("hwnd") or 0)
        q = str(args.get("query") or "")
        wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        if hwnd:
            hit = next((w for w in wins if int(w.hwnd) == hwnd), None)
            if hit is None:
                return ToolResult(False, "not_found", error=f"窗口 {hwnd} 不存在")
            screen_agent.bind_window(hit)
            app_index.record_mention(hit.display_app_name or hit.title[:20])
            return ToolResult(True, "switched", verified=True, data={"hwnd": hit.hwnd, "pid": hit.pid, "title": hit.title[:60], "app": hit.display_app_name})
        from .app_handoff import resolve_open_window
        res = resolve_open_window(q, wins, exclude_hwnds=exclude_hwnds_getter())
        if res.status == "matched" and res.window is not None:
            screen_agent.bind_window(res.window)
            app_index.record_mention(res.window.display_app_name or res.window.title[:20])
            return ToolResult(True, "switched", verified=True, data={"hwnd": res.window.hwnd, "pid": res.window.pid, "title": res.window.title[:60], "app": res.window.display_app_name})
        return ToolResult(
            False,
            res.status,
            data={"choices": [{"hwnd": c.hwnd, "title": c.title[:50], "app": c.display_app_name} for c in res.choices]},
            error=res.reason,
        )

    reg.register(ToolSpec("search_apps", "Search all installed apps, Start Menu apps, desktop shortcuts, registry entries, and running apps.", {"type": "object", "properties": {"query": {"type": "string"}, "source": {"type": "string"}, "limit": {"type": "integer"}}}, _h_search_apps, progress_label="正在查找应用"))
    reg.register(ToolSpec("search_running_apps", "Search currently running applications and windows.", {"type": "object", "properties": {"query": {"type": "string"}}}, _h_search_running_apps))
    reg.register(ToolSpec("search_desktop_shortcuts", "Search Desktop shortcut (.lnk) apps.", {"type": "object", "properties": {"query": {"type": "string"}}}, lambda a, t: _h_search_apps({**a, "source": "desktop_lnk"}, t)))
    reg.register(ToolSpec("search_start_menu", "Search Start Menu apps and shortcuts.", {"type": "object", "properties": {"query": {"type": "string"}}}, lambda a, t: _h_search_apps({**a, "source": "start_apps"}, t)))
    reg.register(ToolSpec("launch_application", "Launch a verified installed application from the local app index (without moving user mouse).", {"type": "object", "properties": {"launch_target": {"type": "string"}, "app_id": {"type": "string"}, "name": {"type": "string"}}}, _h_launch_application, side_effect=True, progress_label="正在打开应用"))
    reg.register(ToolSpec("activate_window", "Restore and bring a target window to the foreground (prefer passing query=title/app name; NEVER moves user mouse).", {"type": "object", "properties": {"query": {"type": "string"}, "hwnd": {"type": "integer"}}}, _h_activate_window, side_effect=True, progress_label="正在切换窗口"))
    reg.register(ToolSpec("restore_window", "Restore a minimized window to normal visibility (prefer passing query=title/app name).", {"type": "object", "properties": {"query": {"type": "string"}, "hwnd": {"type": "integer"}}}, _h_activate_window, side_effect=True))
    reg.register(ToolSpec("minimize_window", "Minimize a target window (prefer passing query=title/app name).", {"type": "object", "properties": {"query": {"type": "string"}, "hwnd": {"type": "integer"}}}, _h_minimize_window, side_effect=True))
    reg.register(ToolSpec("close_window", "Politely close a target application window (animates Pilot pointer to × and sends WM_CLOSE; never force-kills or moves user mouse).", {"type": "object", "properties": {"query": {"type": "string"}, "hwnd": {"type": "integer"}}}, _h_close_window, side_effect=True, progress_label="正在关闭窗口"))
    reg.register(ToolSpec("switch_window", "Bind Pilot's independent target pointer to an open window without stealing foreground or moving OS mouse.", {"type": "object", "properties": {"hwnd": {"type": "integer"}, "query": {"type": "string"}}}, _h_switch_window))
    reg.register(ToolSpec("list_application_windows", "List all open windows belonging to an app query.", {"type": "object", "required": ["query"], "properties": {"query": {"type": "string"}}}, _h_list_windows))

    # ── 3. Independent Pointer & UI Actions (ZERO OS mouse injection!) ─────

    def _sync_target_from_hwnd(hwnd: int) -> None:
        if not hwnd:
            return
        wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        hit = next((w for w in wins if int(w.hwnd) == int(hwnd)), None)
        if hit is not None:
            screen_agent.bind_window(hit)

    def _run_visual_click_xy(x: int, y: int, *, button: str = "left", double: bool = False, label: str = "", token: Any) -> ToolResult:
        on_status(f"正在点击「{label[:12]}」" if label else "正在点击")
        vres = visual_mouse.click_at(int(x), int(y), button=button, double=double, token=token, label=label)
        if vres.ok and vres.target_hwnd:
            _sync_target_from_hwnd(vres.target_hwnd)
        return ToolResult(
            vres.ok,
            vres.status,
            verified=vres.ok,
            side_effect=True,
            outcome_unknown=False,
            data={
                "delivery": "visual_sendinput",
                "xy": list(vres.xy),
                "hwnd": vres.target_hwnd,
                "button": button,
                "double": double,
                "yielded": vres.yielded,
                "system_mouse_injected": True,
            },
            error="" if vres.ok else (vres.error or vres.status),
        )

    def _h_click_at(args: Dict[str, Any], token: Any) -> ToolResult:
        x, y = int(args["x"]), int(args["y"])
        btn = "right" if str(args.get("button") or "left").lower() == "right" else "left"
        dbl = bool(args.get("double", False))
        lbl = str(args.get("label") or "")
        if visual_mouse is not None:
            return _run_visual_click_xy(x, y, button=btn, double=dbl, label=lbl, token=token)
        return ToolResult(False, "unsupported", error="当前未启用视觉鼠标模式，请使用 click(target=...) 独立控件操作")

    def _h_drag(args: Dict[str, Any], token: Any) -> ToolResult:
        x0, y0, x1, y1 = int(args["x0"]), int(args["y0"]), int(args["x1"]), int(args["y1"])
        if visual_mouse is None:
            return ToolResult(False, "unsupported", error="当前独立指针后端不支持后台拖拽（绝不动系统鼠标）")
        on_status("正在拖拽")
        vres = visual_mouse.drag(x0, y0, x1, y1, token=token)
        if vres.ok and vres.target_hwnd:
            _sync_target_from_hwnd(vres.target_hwnd)
        return ToolResult(vres.ok, vres.status, verified=vres.ok, side_effect=True, data={"delivery": "visual_sendinput", "from": [x0, y0], "to": [x1, y1], "yielded": vres.yielded}, error="" if vres.ok else vres.error)

    def _h_scroll_at(args: Dict[str, Any], token: Any) -> ToolResult:
        direction = "up" if str(args.get("direction") or "down").lower() in ("up", "上") else "down"
        notches = max(1, min(12, int(args.get("notches") or 4)))
        if visual_mouse is None:
            return _h_scroll(args, token)
        fr = screen_agent.capture_fn()
        x = int(args.get("x") or (fr.origin_x + fr.width // 2))
        y = int(args.get("y") or (fr.origin_y + fr.height // 2))
        on_status("正在滚动")
        vres = visual_mouse.scroll_at(x, y, direction=direction, notches=notches, token=token)
        return ToolResult(vres.ok, vres.status, verified=vres.ok, side_effect=True, data={"delivery": "visual_sendinput", "xy": list(vres.xy), "direction": direction, "notches": notches, "yielded": vres.yielded}, error="" if vres.ok else vres.error)

    def _run_screen_click(kind: str, args: Dict[str, Any], token: Any) -> ToolResult:
        target = str(args["target"])
        on_status(f"正在操作「{q_short}」" if (q_short := target[:14]) else "正在操作")
        if visual_mouse is not None:
            btn = "right" if kind == "right_click" else "left"
            dbl = (kind == "double_click")
            # 1. Try locating visible text via OCR first
            loc_out = screen_agent.run_command(ScreenCommand("locate", target=target, raw=target), token, allow_control=False)
            if loc_out.status == "located" and loc_out.matches:
                cx, cy = loc_out.matches[0].center_xy
                return _run_visual_click_xy(cx, cy, button=btn, double=dbl, label=target, token=token)
            if loc_out.status == "ambiguous" and loc_out.matches:
                return ToolResult(
                    False,
                    "ambiguous",
                    data={"matches": [{"text": m.text, "xy": list(m.center_xy)} for m in loc_out.matches[:6]]},
                    error=f"找到多个「{target}」，请结合坐标调用 click_at 或向用户确认",
                )
            # 2. Fallback to vision model icon grounding (cloud VLM first, local qwen3-vl fallback)
            fr = screen_agent.capture_fn()
            try:
                (nx, ny), _src = _locate_icon_norm_xy(target, fr.get_vlm_jpeg(max_edge=960), token)
                px = fr.origin_x + int(round(nx * (fr.width - 1) / 1000.0))
                py = fr.origin_y + int(round(ny * (fr.height - 1) / 1000.0))
                return _run_visual_click_xy(px, py, button=btn, double=dbl, label=target, token=token)
            except Exception as exc:
                if type(exc).__name__ == "Cancelled":
                    raise
                return ToolResult(False, "not_found", error=f"屏幕上未找到「{target}」（OCR 和视觉定位均未命中）")
        out = screen_agent.run_command(ScreenCommand(kind, target=target, raw=target), token, allow_control=True)
        elevated = bool(out.target_hwnd and out.status not in ("clicked", "located") and is_window_elevated(out.target_hwnd, out.target_pid))
        status = "elevated_blocked" if elevated else out.status
        err_msg = (
            "目标窗口以管理员权限（高完整性级别）运行，Windows UIPI 拦截了后台独立操作（未动系统鼠标）"
            if elevated
            else ("" if out.status == "clicked" else out.message)
        )
        return ToolResult(
            out.status in ("clicked", "located"),
            status,
            verified=bool(out.verified),
            side_effect=True,
            outcome_unknown=(status == "unverified"),
            data={"delivery": out.delivery, "hwnd": out.target_hwnd, "message": out.message, "system_mouse_injected": out.system_mouse_injected, "elevated": elevated},
            error=err_msg,
        )

    def _h_move_pointer(args: Dict[str, Any], _token: Any) -> ToolResult:
        x, y = int(args["x"]), int(args["y"])
        lbl = str(args.get("label") or "Pilot")
        screen_agent.on_point(x, y, "hover", lbl, (x - 20, y - 20, x + 20, y + 20))
        return ToolResult(True, "moved_virtual_pointer", verified=True, data={"xy": [x, y], "system_mouse_injected": False})

    def _h_scroll(args: Dict[str, Any], token: Any) -> ToolResult:
        direction = "up" if str(args.get("direction") or "down").lower() in ("up", "上") else "down"
        notches = max(1, min(10, int(args.get("notches") or 4)))
        out = screen_agent.run_command(ScreenCommand("scroll", direction=direction, notches=notches, raw=direction), token, allow_control=True)
        return ToolResult(out.status == "scrolled", out.status, verified=bool(out.verified), side_effect=True, outcome_unknown=(out.status == "unverified"), data={"direction": direction, "delivery": out.delivery, "message": out.message})

    def _h_invoke_control(args: Dict[str, Any], _token: Any) -> ToolResult:
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        name = str(args["name"])
        res = uia.invoke_control(win.hwnd, win.pid, name, expected_class=win.cls, expected_exe=win.exe_name)
        ok = bool((res or {}).get("ok"))
        return ToolResult(ok, "invoked" if ok else "failed", verified=ok, side_effect=True, outcome_unknown=bool((res or {}).get("outcome_unknown")), data=dict(res or {}), error="" if ok else str((res or {}).get("error") or "uia_invoke_failed"))

    def _h_select_item(args: Dict[str, Any], _token: Any) -> ToolResult:
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        name = str(args["name"])
        res = uia.select_item(win.hwnd, win.pid, name, Path(name).stem)
        ok = bool((res or {}).get("ok"))
        return ToolResult(ok, "selected" if ok else "failed", verified=ok, side_effect=True, outcome_unknown=bool((res or {}).get("outcome_unknown")), data=dict(res or {}), error="" if ok else str((res or {}).get("error") or "select_failed"))

    reg.register(ToolSpec("move_pointer", "Move Pilot's overlay pointer (never moves OS mouse).", {"type": "object", "required": ["x", "y"], "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "label": {"type": "string"}}}, _h_move_pointer))
    reg.register(ToolSpec("hover", "Hover Pilot's overlay pointer over coordinates.", {"type": "object", "required": ["x", "y"], "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "label": {"type": "string"}}}, _h_move_pointer))
    reg.register(ToolSpec("click_at", "Visually move Pilot pointer and click at exact screen coordinates [x, y] (yields immediately if user moves mouse).", {"type": "object", "required": ["x", "y"], "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "button": {"type": "string", "enum": ["left", "right"]}, "double": {"type": "boolean"}, "label": {"type": "string"}}}, _h_click_at, side_effect=True, progress_label="正在点击"))
    reg.register(ToolSpec("click", "Locate a visible text button/input/icon on screen and left-click it (visual-first).", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("click", a, t), side_effect=True, progress_label="正在点击"))
    reg.register(ToolSpec("double_click", "Locate a visible target on screen and double-click it.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("double_click", a, t), side_effect=True, progress_label="正在双击"))
    reg.register(ToolSpec("right_click", "Locate a visible target on screen and right-click it.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("right_click", a, t), side_effect=True, progress_label="正在右键"))
    reg.register(ToolSpec("open_context_menu", "Open a context menu by right-clicking a target.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("right_click", a, t), side_effect=True))
    reg.register(ToolSpec("scroll", "Scroll the active or targeted window up or down.", {"type": "object", "required": ["direction"], "properties": {"direction": {"type": "string", "enum": ["up", "down"]}, "notches": {"type": "integer"}}}, _h_scroll, side_effect=True, progress_label="正在滚动"))
    reg.register(ToolSpec("scroll_at", "Move pointer over [x, y] and scroll up or down visually.", {"type": "object", "required": ["direction"], "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "direction": {"type": "string", "enum": ["up", "down"]}, "notches": {"type": "integer"}}}, _h_scroll_at, side_effect=True, progress_label="正在滚动"))
    reg.register(ToolSpec("drag", "Smoothly drag from [x0, y0] to [x1, y1] (yields & releases button immediately if user moves mouse).", {"type": "object", "required": ["x0", "y0", "x1", "y1"], "properties": {"x0": {"type": "integer"}, "y0": {"type": "integer"}, "x1": {"type": "integer"}, "y1": {"type": "integer"}}}, _h_drag, side_effect=True, progress_label="正在拖拽"))
    def _h_draw_annotation(args: Dict[str, Any], token: Any) -> ToolResult:
        from .drawing_annotations import DEFAULT_ANNOTATION_COLOR, DEFAULT_ANNOTATION_TTL_S, build_annotation_spec
        kind = str(args.get("kind") or "ellipse").strip().lower()
        target = str(args.get("target") or "").strip()
        color = str(args.get("color") or DEFAULT_ANNOTATION_COLOR).strip()
        width = float(args.get("width") or 4.0)
        ttl_s = float(args.get("ttl_s") or DEFAULT_ANNOTATION_TTL_S)
        label = str(args.get("label") or "").strip()
        raw_pts = args.get("points")
        bbox: Optional[Tuple[int, int, int, int]] = None

        if all(args.get(k) is not None for k in ("x0", "y0", "x1", "y1")):
            bbox = (int(args["x0"]), int(args["y0"]), int(args["x1"]), int(args["y1"]))
        elif target:
            on_status(f"正在圈出「{target[:12]}」")
            loc_out = screen_agent.run_command(ScreenCommand("locate", target=target, raw=target), token, allow_control=False)
            if loc_out.matches:
                bbox = tuple(int(v) for v in loc_out.matches[0].bbox)
            else:
                fr = screen_agent.capture_fn()
                try:
                    (nx, ny), _src = _locate_icon_norm_xy(target, fr.get_vlm_jpeg(max_edge=960), token)
                    px = fr.origin_x + int(round(nx * (fr.width - 1) / 1000.0))
                    py = fr.origin_y + int(round(ny * (fr.height - 1) / 1000.0))
                    bbox = (px - 56, py - 28, px + 56, py + 28)
                except Exception as exc:
                    if type(exc).__name__ == "Cancelled":
                        raise
                    return ToolResult(False, "not_found", error=f"屏幕上未找到「{target}」可圈选")
        elif kind != "polyline":
            return ToolResult(False, "invalid_args", error="请提供 target 文字或 x0,y0,x1,y1 坐标框（polyline 需提供 points）")

        spec = build_annotation_spec(
            kind=kind,
            bbox=bbox,
            points=raw_pts if isinstance(raw_pts, list) else None,
            label=label,
            color=color,
            width=width,
            ttl_s=ttl_s,
        )
        if not spec["points"]:
            return ToolResult(False, "invalid_args", error="无法生成有效的标注路径，请检查坐标参数")
        if on_draw is not None:
            try:
                on_draw(spec)
            except Exception:
                pass
        return ToolResult(
            True,
            "drawn",
            verified=True,
            data={"kind": spec["kind"], "bbox": spec["bbox"], "points_count": len(spec["points"]), "color": spec["color"], "ttl_s": spec["ttl_s"]},
        )

    def _h_clear_annotations(_args: Dict[str, Any], _token: Any) -> ToolResult:
        if on_clear_annotations is not None:
            try:
                on_clear_annotations()
            except Exception:
                pass
        if hasattr(screen_agent, "on_point"):
            try:
                screen_agent.on_point(0, 0, "idle", "", None)
            except Exception:
                pass
        return ToolResult(True, "cleared", verified=True, data={"annotations_cleared": True})

    reg.register(ToolSpec(
        "draw_annotation",
        "Draw a Skydive-style animated coral-red hand-drawn circle/ellipse/rect/line/polyline/label on screen to highlight content. Auto-clears after 7s or on next user command.",
        {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["ellipse", "circle", "rect", "line", "polyline", "label"]},
                "target": {"type": "string"},
                "x0": {"type": "integer"},
                "y0": {"type": "integer"},
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
                "label": {"type": "string"},
                "color": {"type": "string"},
                "width": {"type": "number"},
                "ttl_s": {"type": "number"},
            },
        },
        _h_draw_annotation,
        progress_label="正在圈出重点",
    ))
    reg.register(ToolSpec("invoke_control", "Invoke a named UIA control directly in the background.", {"type": "object", "required": ["name"], "properties": {"hwnd": {"type": "integer"}, "name": {"type": "string"}}}, _h_invoke_control, side_effect=True))
    reg.register(ToolSpec("select_item", "Select a named list/file item via Explorer COM or UIA SelectionItemPattern.", {"type": "object", "required": ["name"], "properties": {"hwnd": {"type": "integer"}, "name": {"type": "string"}}}, _h_select_item, side_effect=True))
    reg.register(ToolSpec("clear_annotations", "Clear Pilot overlay highlight boxes, hand-drawn circles, numbered badges, and pointer captions.", {"type": "object", "properties": {}}, _h_clear_annotations))

    # ── 4. Text & Keyboard Actions ─────────────────────────────────────────

    def _h_find_input(args: Dict[str, Any], _token: Any) -> ToolResult:
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        on_status("正在寻找输入框")
        info = uia.inspect_window(win.hwnd, win.pid, expected_class=win.cls, expected_exe=win.exe_name)
        cnt = int((info or {}).get("input_candidates_count") or 0)
        return ToolResult(
            cnt == 1,
            "found" if cnt == 1 else ("ambiguous" if cnt > 1 else "not_found"),
            verified=cnt == 1,
            data={
                "hwnd": win.hwnd,
                "count": cnt,
                "name": (info or {}).get("unique_writable_input_name", ""),
                "empty": (info or {}).get("unique_writable_input_empty"),
            },
        )

    def _ensure_target_foreground_for_kbd(token: Any) -> None:
        """If Pilot's own bar holds focus, return focus to bound target (or current foreground window in visual mode)
        and briefly wait out post-Enter idle debounce so keyboard commands don't self-block."""
        fg_now = get_foreground_focus_info().get("fg_hwnd", 0)
        excl = set(exclude_hwnds_getter())
        cur = getattr(screen_agent, "active_target", None)
        if visual_mouse is not None and fg_now and fg_now not in excl:
            _sync_target_from_hwnd(fg_now)
            cur = getattr(screen_agent, "active_target", cur)
        elif cur is not None and int(getattr(cur, "hwnd", 0)) and fg_now != int(cur.hwnd):
            activate_window_hwnd(int(cur.hwnd), int(getattr(cur, "pid", 0)), token, timeout_s=1.2)
        idle_fn = getattr(screen_agent, "is_user_idle", None)
        if callable(idle_fn):
            dl = time.monotonic() + 0.70
            while time.monotonic() < dl and not idle_fn():
                check(token)
                token.wait(0.05)

    def _h_type_text(args: Dict[str, Any], token: Any) -> ToolResult:
        text = str(args["text"])
        as_draft = bool(args.get("as_draft", False))
        on_status("正在输入")
        if visual_mouse is not None or not as_draft:
            _ensure_target_foreground_for_kbd(token)
        fg_before = get_foreground_focus_info()
        # In Skydive-style visual mode, typing is an atomic action into the focused input/search box
        # (never auto-sends Enter — so even `as_draft=true` safely types the draft without sending!).
        if visual_mouse is not None and hasattr(screen_agent, "_current_target_snapshot"):
            snap = screen_agent._current_target_snapshot(None)
            if snap is None:
                return ToolResult(False, "not_found", error="未找到当前焦点窗口，请先点击输入框或激活窗口")
            ex_res = screen_agent.executor.type_text(
                text,
                target_snapshot=snap,
                token=token,
                gate=getattr(screen_agent, "gate", None),
                authorize_keyboard=lambda s, sc: bool(screen_agent.authorize_keyboard_fn(token, s, sc)) if screen_agent.authorize_keyboard_fn else True,
                is_draft=False,
                allow_overwrite_selected=True,
            )
            fg_after = get_foreground_focus_info()
            return ToolResult(
                bool(ex_res.ok),
                ("draft_typed" if as_draft else "typed") if ex_res.ok else (ex_res.reason or "type_failed"),
                verified=bool(ex_res.ok),
                side_effect=True,
                data={"delivery": ex_res.delivery, "text": text, "as_draft": as_draft, "hwnd": snap.hwnd, "focus_hwnd": fg_after["focus_hwnd"]},
                error="" if ex_res.ok else f"输入失败：{ex_res.reason}",
            )
        out = screen_agent.run_command(
            ScreenCommand("draft_message" if as_draft else "type", text=text, raw=text),
            token,
            allow_control=True,
        )
        fg_after = get_foreground_focus_info()
        focus_drifted = (
            out.delivery == "keyboard_sendinput"
            and fg_before["fg_hwnd"] != 0
            and (fg_after["fg_hwnd"] != fg_before["fg_hwnd"] or fg_after["focus_hwnd"] != fg_before["focus_hwnd"])
        )
        if out.status == "draft_retained" and on_draft_preview is not None:
            on_draft_preview(text, out.message)
        ok_typed = out.status in ("typed", "draft_filled_uia") and not focus_drifted
        return ToolResult(
            ok_typed,
            "focus_changed" if focus_drifted else out.status,
            verified=bool(out.verified) and not focus_drifted,
            side_effect=True,
            outcome_unknown=("unknown" in out.termination_reason) or focus_drifted,
            data={
                "delivery": out.delivery,
                "message": out.message,
                "draft_retained": out.status == "draft_retained",
                "completed_text_recipient": {
                    "hwnd": out.target_hwnd or fg_after["fg_hwnd"],
                    "focus_hwnd": fg_after["focus_hwnd"],
                },
                "focus_changed": focus_drifted,
            },
            error=("输入期间前景焦点控件发生变化，已停止后续输入" if focus_drifted else ("" if ok_typed else out.message)),
        )

    def _h_hotkey(args: Dict[str, Any], token: Any) -> ToolResult:
        combo = str(args.get("combo") or args.get("key") or "")
        _ensure_target_foreground_for_kbd(token)
        out = screen_agent.run_command(ScreenCommand("hotkey", text=combo, raw=combo), token, allow_control=True)
        return ToolResult(
            out.status == "hotkey",
            out.status,
            verified=bool(out.verified),
            side_effect=True,
            data={"combo": combo, "delivery": out.delivery, "message": out.message},
            error="" if out.status == "hotkey" else out.message,
        )

    def _h_find_text(args: Dict[str, Any], token: Any) -> ToolResult:
        q = str(args["query"])
        out = screen_agent.run_command(ScreenCommand("find_text", target=q, raw=q), token, allow_control=True)
        return ToolResult(out.status in ("found", "located"), out.status, verified=bool(out.verified), data={"query": q, "message": out.message})

    reg.register(ToolSpec("find_input_element", "Check whether the target window exposes a unique writable non-password input field via UIA.", {"type": "object", "properties": {"hwnd": {"type": "integer"}}}, _h_find_input, progress_label="正在寻找输入框"))
    reg.register(ToolSpec("inspect_text_field", "Check whether the unique writable input field is empty without reading sensitive passwords.", {"type": "object", "properties": {"hwnd": {"type": "integer"}}}, _h_find_input))
    reg.register(ToolSpec("type_text", "Type literal text into the currently focused input/search box (atomic: does NOT press Enter automatically). Set as_draft=true for chat messages.", {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}, "as_draft": {"type": "boolean"}}}, _h_type_text, side_effect=True, progress_label="正在输入"))
    reg.register(ToolSpec("press_key", "Send a single authorized key to the foreground target window.", {"type": "object", "required": ["key"], "properties": {"key": {"type": "string"}}}, _h_hotkey, side_effect=True, sensitive=True))
    reg.register(ToolSpec("hotkey", "Send a keyboard shortcut (e.g. ctrl+f) to the foreground target window after authorization.", {"type": "object", "required": ["combo"], "properties": {"combo": {"type": "string"}}}, _h_hotkey, side_effect=True, sensitive=True))
    reg.register(ToolSpec("find_text", "Find text inside the active window via UIA TextPattern or OCR and point to it.", {"type": "object", "required": ["query"], "properties": {"query": {"type": "string"}}}, _h_find_text))

    # ── 5. Files & Documents ───────────────────────────────────────────────

    def _h_search_files(args: Dict[str, Any], _token: Any) -> ToolResult:
        q = str(args["query"]).casefold().strip()
        in_dir = str(args.get("directory") or "").strip()
        roots = [Path(in_dir)] if in_dir and _pick_safe_root(in_dir, extra_file_roots) else ([Path(r) for r in extra_file_roots if r] + _allowed_user_roots())
        matches: List[Dict[str, Any]] = []
        for root in roots:
            if not root.is_dir():
                continue
            try:
                for p in root.rglob("*"):
                    if len(matches) >= 15:
                        break
                    if p.is_file() and (not q or q in p.name.casefold()):
                        matches.append({"name": p.name, "path": str(p), "size": p.stat().st_size, "mtime": round(p.stat().st_mtime, 0)})
            except Exception:
                continue
        matches.sort(key=lambda m: -m["mtime"])
        return ToolResult(True, "ok", verified=True, data={"count": len(matches), "files": matches[:12]})

    def _h_list_directory(args: Dict[str, Any], _token: Any) -> ToolResult:
        d = str(args.get("directory") or "")
        safe_root = _pick_safe_root(d, extra_file_roots)
        if not safe_root:
            return ToolResult(False, "blocked", error="目录不在允许访问的用户文档范围（Desktop/Downloads/Documents）内")
        p = Path(d)
        if not p.is_dir():
            return ToolResult(False, "not_found", error="目录不存在")
        entries = [{"name": c.name, "is_dir": c.is_dir(), "ext": c.suffix.lower()} for c in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.casefold()))[:40]]
        return ToolResult(True, "ok", verified=True, data={"directory": str(p), "entries": entries})

    def _h_read_document(args: Dict[str, Any], _token: Any) -> ToolResult:
        fpath = str(args["path"])
        safe_root = _pick_safe_root(fpath, extra_file_roots)
        if not safe_root:
            return ToolResult(False, "blocked", error="文件路径不在允许访问范围内")
        doc = read_document_safe(fpath, safe_root)
        snippet = doc.text[:1200]
        if on_document_preview is not None:
            on_document_preview({"name": doc.name, "path": doc.path, "size": doc.size_bytes, "sha256": doc.sha256_prefix, "text": doc.text[:8000]})
        return ToolResult(True, "read", verified=True, data={"name": doc.name, "path": doc.path, "size": doc.size_bytes, "sha256": doc.sha256_prefix, "snippet": snippet, "truncated": doc.truncated})

    def _h_open_file(args: Dict[str, Any], _token: Any) -> ToolResult:
        fpath = str(args["path"])
        safe_root = _pick_safe_root(fpath, extra_file_roots)
        if not safe_root:
            return ToolResult(False, "blocked", error="文件路径不在允许访问范围内")
        ok, err, resolved = validate_safe_path(fpath, safe_root, expect_folder=False, allow_non_readable_ext=False)
        if not ok or resolved is None:
            return ToolResult(False, "blocked", error=err)
        if hasattr(os, "startfile"):
            os.startfile(str(resolved))
            return ToolResult(True, "opened", verified=True, side_effect=True, data={"path": str(resolved), "name": resolved.name})
        return ToolResult(False, "unsupported", error="当前平台不支持 startfile")

    def _h_open_folder(args: Dict[str, Any], _token: Any) -> ToolResult:
        d = str(args["path"])
        safe_root = _pick_safe_root(d, extra_file_roots)
        if not safe_root:
            return ToolResult(False, "blocked", error="文件夹不在允许访问范围内")
        ok, err, resolved = validate_safe_path(d, safe_root, expect_folder=True, allow_non_readable_ext=True)
        if not ok or resolved is None:
            return ToolResult(False, "blocked", error=err)
        if hasattr(os, "startfile"):
            os.startfile(str(resolved))
            return ToolResult(True, "opened_folder", verified=True, side_effect=True, data={"path": str(resolved)})
        return ToolResult(False, "unsupported", error="当前平台不支持 startfile")

    def _h_search_document_text(args: Dict[str, Any], _token: Any) -> ToolResult:
        fpath, q = str(args["path"]), str(args["query"])
        safe_root = _pick_safe_root(fpath, extra_file_roots)
        if not safe_root:
            return ToolResult(False, "blocked", error="文件不在允许访问范围内")
        doc = read_document_safe(fpath, safe_root)
        hits = []
        for idx, line in enumerate(doc.text.splitlines(), start=1):
            if q.casefold() in line.casefold():
                hits.append({"line": idx, "text": line[:160]})
                if len(hits) >= 8:
                    break
        return ToolResult(True, "ok", verified=True, data={"name": doc.name, "query": q, "hits": hits})

    reg.register(ToolSpec("search_files", "Search files inside Desktop, Downloads, or Documents by name fragment (newest first).", {"type": "object", "required": ["query"], "properties": {"query": {"type": "string"}, "directory": {"type": "string"}}}, _h_search_files, progress_label="正在查找文件"))
    reg.register(ToolSpec("list_directory", "List files and folders inside an allowed user directory.", {"type": "object", "required": ["directory"], "properties": {"directory": {"type": "string"}}}, _h_list_directory))
    reg.register(ToolSpec("inspect_file", "Inspect file metadata (size, ext, exists) inside allowed user directories.", {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}}, lambda a, t: _h_search_files({"query": Path(str(a["path"])).name, "directory": str(Path(str(a["path"])).parent)}, t)))
    reg.register(ToolSpec("read_document", "Safely read a TXT/MD/LOG/CSV/JSON/DOCX document without stealing focus.", {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}}, _h_read_document))
    reg.register(ToolSpec("open_file", "Open a validated document file inside allowed user directories.", {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}}, _h_open_file, side_effect=True))
    reg.register(ToolSpec("open_folder", "Open a validated folder in Windows File Explorer.", {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}}, _h_open_folder, side_effect=True))
    reg.register(ToolSpec("search_document_text", "Search keywords inside a safe TXT/DOCX document.", {"type": "object", "required": ["path", "query"], "properties": {"path": {"type": "string"}, "query": {"type": "string"}}}, _h_search_document_text))

    # ── 6. Respond / Clarify ───────────────────────────────────────────────

    def _h_reply_user(args: Dict[str, Any], _token: Any) -> ToolResult:
        msg = str(args.get("message") or "").strip()
        draft = str(args.get("draft") or "").strip()
        if draft and on_draft_preview is not None:
            on_draft_preview(draft, msg or "已生成草稿")
        return ToolResult(True, "replied", verified=True, data={"message": msg, "draft": draft})

    reg.register(ToolSpec("reply_user", "Finish the turn with a concise Chinese reply, ask for clarification, or present a draft message.", {"type": "object", "required": ["message"], "properties": {"message": {"type": "string"}, "draft": {"type": "string"}}}, _h_reply_user))
    return reg
