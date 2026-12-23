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
    get_window_rect,
    minimize_window_hwnd,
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

    def to_ollama_tools(self) -> List[Dict[str, Any]]:
        return [t.to_ollama_tool() for t in self._tools.values()]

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
) -> ToolRegistry:
    """Register all 5 general desktop-control domains into a unified `ToolRegistry`."""
    reg = ToolRegistry()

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
        if args.get("include_ocr", True):
            ocr_res = grounder.ocr.recognize(frame.jpeg_bytes)
            if ocr_res.get("ok"):
                for ln in (ocr_res.get("lines") or [])[:40]:
                    t = str(ln.get("text") or "").strip()
                    if t:
                        lines_txt.append(t[:80])
        cur = getattr(screen_agent, "active_target", None)
        return ToolResult(
            True,
            "observed",
            verified=True,
            data={
                "screen_size": [frame.width, frame.height],
                "active_target": {"hwnd": cur.hwnd, "title": cur.title[:60], "app": cur.display_app_name} if cur else None,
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
        flt = str(args.get("query") or "").strip().casefold()
        if flt:
            wins = [w for w in wins if flt in w.title.casefold() or flt in (w.display_app_name or "").casefold() or flt in (w.exe_name or "").casefold()]
        return ToolResult(
            True,
            "ok",
            verified=True,
            data={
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
                    for w in wins[:24]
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
            nx, ny = screen_agent.model.icon(desc, fr.get_vlm_jpeg(max_edge=960), token)
            px = fr.origin_x + int(round(nx * (fr.width - 1) / 1000.0))
            py = fr.origin_y + int(round(ny * (fr.height - 1) / 1000.0))
            bbox = [max(0, px - 32), max(0, py - 24), min(fr.width, px + 32), min(fr.height, py + 24)]
            screen_agent.on_boxes([ScreenMatch(desc, tuple(bbox), (px, py), "vlm")], False)
            screen_agent.on_point(px, py, "hover", desc, tuple(bbox))
            return ToolResult(True, "located", verified=True, data={"xy": [px, py], "bbox": bbox, "source": "vlm"})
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
        return ToolResult(True, "ok", verified=True, data={"query": q, "candidates": [c.to_compact_dict() for c in cands]})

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

        before_hwnds = {w.hwnd for w in app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())}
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
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0), str(args.get("query") or ""))
        if win is None:
            return ToolResult(False, "not_found", error=err)
        on_status("正在切换窗口")
        ok = activate_window_hwnd(win.hwnd, win.pid, token)
        screen_agent.bind_window(win)
        app_index.record_mention(win.display_app_name or win.title[:20])
        return ToolResult(
            ok,
            "activated" if ok else "foreground_blocked",
            verified=ok,
            side_effect=True,
            data={"hwnd": win.hwnd, "pid": win.pid, "title": win.title[:60], "app": win.display_app_name},
            error="" if ok else "已尝试置前，但 Windows 前台锁或权限限制阻止了该窗口获取焦点（未移动用户鼠标）",
        )

    def _h_minimize_window(args: Dict[str, Any], _token: Any) -> ToolResult:
        win, err = _resolve_win_arg(int(args.get("hwnd") or 0), str(args.get("query") or ""))
        if win is None:
            return ToolResult(False, "not_found", error=err)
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

    def _run_screen_click(kind: str, args: Dict[str, Any], token: Any) -> ToolResult:
        target = str(args["target"])
        on_status(f"正在操作「{q_short}」" if (q_short := target[:14]) else "正在操作")
        out = screen_agent.run_command(ScreenCommand(kind, target=target, raw=target), token, allow_control=True)
        return ToolResult(
            out.status in ("clicked", "located"),
            out.status,
            verified=bool(out.verified),
            side_effect=True,
            outcome_unknown=(out.status == "unverified"),
            data={"delivery": out.delivery, "hwnd": out.target_hwnd, "message": out.message, "system_mouse_injected": out.system_mouse_injected},
            error="" if out.status == "clicked" else out.message,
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

    reg.register(ToolSpec("move_pointer", "Move Pilot's independent colored overlay pointer (never moves user OS mouse).", {"type": "object", "required": ["x", "y"], "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "label": {"type": "string"}}}, _h_move_pointer))
    reg.register(ToolSpec("hover", "Hover Pilot's independent overlay pointer over coordinates.", {"type": "object", "required": ["x", "y"], "properties": {"x": {"type": "integer"}, "y": {"type": "integer"}, "label": {"type": "string"}}}, _h_move_pointer))
    reg.register(ToolSpec("click", "Independently left-click a target element via CDP / UIA / PostMessageW (never moves OS mouse).", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("click", a, t), side_effect=True, progress_label="正在点击"))
    reg.register(ToolSpec("double_click", "Independently double-click a target element (never moves OS mouse).", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("double_click", a, t), side_effect=True, progress_label="正在双击"))
    reg.register(ToolSpec("right_click", "Independently right-click a target element (never moves OS mouse).", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("right_click", a, t), side_effect=True, progress_label="正在右键"))
    reg.register(ToolSpec("open_context_menu", "Open a context menu by independently right-clicking a target.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("right_click", a, t), side_effect=True))
    reg.register(ToolSpec("scroll", "Independently scroll the active or targeted window up or down.", {"type": "object", "required": ["direction"], "properties": {"direction": {"type": "string", "enum": ["up", "down"]}, "notches": {"type": "integer"}}}, _h_scroll, side_effect=True, progress_label="正在滚动"))
    reg.register(ToolSpec("drag", "Attempt independent drag (only supported on registered isolated CDP sessions; never hijacks OS mouse).", {"type": "object", "required": ["x0", "y0", "x1", "y1"], "properties": {"x0": {"type": "integer"}, "y0": {"type": "integer"}, "x1": {"type": "integer"}, "y1": {"type": "integer"}}}, lambda _a, _t: ToolResult(False, "unsupported", error="当前独立指针后端不支持后台拖拽（绝不动系统鼠标）"), side_effect=True))
    reg.register(ToolSpec("invoke_control", "Invoke a named UIA control directly in the background.", {"type": "object", "required": ["name"], "properties": {"hwnd": {"type": "integer"}, "name": {"type": "string"}}}, _h_invoke_control, side_effect=True))
    reg.register(ToolSpec("select_item", "Select a named list/file item via Explorer COM or UIA SelectionItemPattern.", {"type": "object", "required": ["name"], "properties": {"hwnd": {"type": "integer"}, "name": {"type": "string"}}}, _h_select_item, side_effect=True))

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

    def _h_type_text(args: Dict[str, Any], token: Any) -> ToolResult:
        text = str(args["text"])
        as_draft = bool(args.get("as_draft", False))
        on_status("正在输入")
        out = screen_agent.run_command(
            ScreenCommand("draft_message" if as_draft else "type", text=text, raw=text),
            token,
            allow_control=True,
        )
        if out.status == "draft_retained" and on_draft_preview is not None:
            on_draft_preview(text, out.message)
        return ToolResult(
            out.status in ("typed", "draft_filled_uia"),
            out.status,
            verified=bool(out.verified),
            side_effect=True,
            outcome_unknown=("unknown" in out.termination_reason),
            data={"delivery": out.delivery, "message": out.message, "draft_retained": out.status == "draft_retained"},
            error="" if out.status in ("typed", "draft_filled_uia") else out.message,
        )

    def _h_hotkey(args: Dict[str, Any], token: Any) -> ToolResult:
        combo = str(args.get("combo") or args.get("key") or "")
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
    reg.register(ToolSpec("type_text", "Safely fill text into the target window's unique empty input (UIA first, no overwrite, no auto-send). Set as_draft=true for chat messages.", {"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}, "as_draft": {"type": "boolean"}}}, _h_type_text, side_effect=True, progress_label="正在输入"))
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
