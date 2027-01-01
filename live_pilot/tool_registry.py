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

import ctypes
import json
import os
import re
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
    "wait_for_change",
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
    "click_and_type",
    "click",
    "double_click",
    "right_click",
    "drag",
    "scroll_at",
    "draw_annotation",
    "clear_annotations",
    "type_text",
    "type_and_enter",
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
        if name in ("click_at", "click_and_type"):
            from .visual_targets import resolve_click
            basis = getattr(getattr(self, "state_tracker", None), "last_observed", None)
            has_explicit_basis = ("target_ref" in args or "space" in args or not {"x", "y"} <= args.keys())
            if basis is not None or has_explicit_basis:
                try:
                    args = resolve_click(basis, args, typing=name == "click_and_type")
                except ValueError as exc:
                    return ToolResult(False, "input_nack", data={"reason": str(exc)}, error="无有效坐标或目标编号，请重新观察")
                if basis is not None and has_explicit_basis:
                    args.setdefault("expected_frame_id", basis.frame_id)
                    args.setdefault("expected_state_revision", basis.state_revision)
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
    state_tracker: Optional[Any] = None,
) -> ToolRegistry:
    """Register all 5 general desktop-control domains into a unified `ToolRegistry`."""
    reg = ToolRegistry()
    if state_tracker is None:
        from .desktop_state import DesktopStateTracker
        state_tracker = DesktopStateTracker()
    # Attach tracker & OCR handle on registry so AgentBrain can share same-frame cache & auto-OCR!
    reg.state_tracker = state_tracker  # type: ignore[attr-defined]
    reg.ocr_grounder = getattr(grounder, "ocr", None)  # type: ignore[attr-defined]
    reg.uia = uia  # type: ignore[attr-defined]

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
        if getattr(screen_agent, "model", None) is None:
            raise RuntimeError("local_vlm_unavailable")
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
        fg = get_foreground_focus_info()
        fg_hwnd = int(fg.get("fg_hwnd") or 0)
        focus_hwnd = int(fg.get("focus_hwnd") or 0)
        fg_win = next((w for w in wins if int(w.hwnd) == fg_hwnd), None)
        fg_title = fg_win.title[:80] if fg_win else ""
        include_ocr = bool(args.get("include_ocr", True))

        from .visual_mouse import extract_ocr_elements_with_xy
        rec, obs_meta = state_tracker.observe_and_cache(
            frame,
            fg_hwnd=fg_hwnd,
            focus_hwnd=focus_hwnd,
            fg_title=fg_title,
            include_ocr=include_ocr,
            ocr_fn=grounder.ocr.recognize,
            extract_fn=extract_ocr_elements_with_xy,
            prepare_vlm_jpeg=True,
        )
        elements = list(rec.ocr_elements or [])
        lines_txt = list(rec.ocr_lines or [])
        cur = getattr(screen_agent, "active_target", None)
        return ToolResult(
            True,
            "observed",
            verified=True,
            data={
                "frame_id": rec.frame_id,
                "state_revision": rec.state_revision,
                "ocr_cache_hit": obs_meta["ocr_cache_hit"],
                "ocr_source_frame_id": obs_meta["ocr_source_frame_id"],
                "ocr_age_ms": obs_meta["ocr_age_ms"],
                "ocr_miss_reason": obs_meta["ocr_miss_reason"],
                "ocr_ms": obs_meta["ocr_ms"],
                "vlm_encode_ms": obs_meta["vlm_encode_ms"],
                "screen_size": [frame.width, frame.height],
                "foreground": {"hwnd": fg_win.hwnd, "app": fg_win.display_app_name, "title": fg_win.title[:56]} if fg_win else {"hwnd": fg_hwnd},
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
        ox = int(getattr(frame, "origin_x", 0) or 0)
        oy = int(getattr(frame, "origin_y", 0) or 0)
        x0 = max(0, min(frame.width - 1, int(args["x0"]) - ox))
        y0 = max(0, min(frame.height - 1, int(args["y0"]) - oy))
        x1 = max(x0 + 1, min(frame.width, int(args["x1"]) - ox))
        y1 = max(y0 + 1, min(frame.height, int(args["y1"]) - oy))
        crop = frame.image.crop((x0, y0, x1, y1))
        import io
        buf = io.BytesIO()
        crop.save(buf, format="JPEG", quality=85)
        ocr_res = grounder.ocr.recognize(buf.getvalue())
        texts = [str(ln.get("text") or "").strip() for ln in (ocr_res.get("lines") or [])[:30] if str(ln.get("text") or "").strip()]
        return ToolResult(True, "captured", verified=True, data={"rect": [x0 + ox, y0 + oy, x1 + ox, y1 + oy], "texts": texts})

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
        desc = str(args["description"]).strip()
        on_status("正在看屏定位")
        cached = getattr(state_tracker, "last_observed", None)
        now_ms = time.monotonic() * 1000.0
        cap_ms = float(getattr(cached, "captured_monotonic_ms", 0.0) or 0.0) if cached is not None else 0.0
        dirty_ms = float(getattr(state_tracker, "last_dirty_monotonic_ms", 0.0) or 0.0)
        fg_match_ok = True
        if cached is not None and int(getattr(cached, "fg_hwnd", 0) or 0) > 0:
            fg_cur = get_foreground_focus_info()
            cur_fg_h = int(fg_cur.get("fg_hwnd") or 0)
            excl_set = {int(h) for h in (exclude_hwnds_getter() or ()) if int(h or 0) > 0}
            if cur_fg_h > 0 and cur_fg_h not in excl_set:
                if cur_fg_h != int(cached.fg_hwnd):
                    fg_match_ok = False
                elif cached.fg_title:
                    from .desktop_state import get_window_title_fast
                    cur_t = get_window_title_fast(cur_fg_h)
                    if cur_t and cur_t != cached.fg_title:
                        fg_match_ok = False
        reuse_cached = (
            cached is not None
            and fg_match_ok
            and bool(getattr(cached, "vlm_jpeg_bytes", b""))
            and int(getattr(cached, "width", 0) or 0) > 0
            and int(getattr(cached, "height", 0) or 0) > 0
            and getattr(cached, "state_revision", -1) == getattr(state_tracker, "state_revision", -2)
            and cap_ms > dirty_ms
            and 0.0 <= (now_ms - cap_ms) <= 1500.0
        )

        def _clamp_image_xy(px_v: int, py_v: int, ox_v: int, oy_v: int, fw_v: int, fh_v: int, vsz: Any) -> Optional[List[int]]:
            if not (isinstance(vsz, (tuple, list)) and len(vsz) == 2 and int(vsz[0]) > 0 and int(vsz[1]) > 0 and fw_v > 0 and fh_v > 0):
                return None
            tw_v, th_v = int(vsz[0]), int(vsz[1])
            ix_v = max(0, min(tw_v - 1, int(round((px_v - ox_v) * float(tw_v) / float(fw_v)))))
            iy_v = max(0, min(th_v - 1, int(round((py_v - oy_v) * float(th_v) / float(fh_v)))))
            return [ix_v, iy_v]

        if reuse_cached:
            ox = int(cached.origin_x)
            oy = int(cached.origin_y)
            fw = int(cached.width)
            fh = int(cached.height)
            vlm_jpg = cached.vlm_jpeg_bytes
            fid = int(cached.frame_id)
            srev = int(cached.state_revision)
            vlm_sz = getattr(cached, "vlm_size", None)
            # Zero-latency exact OCR short-circuit when the description uniquely matches a visible OCR label!
            ocr_els = getattr(cached, "ocr_elements", None) or []
            norm_desc = "".join(desc.casefold().split())
            if 1 <= len(norm_desc) <= 18 and ocr_els:
                exact_hits = [
                    e for e in ocr_els
                    if isinstance(e, dict) and e.get("xy") and "".join(str(e.get("text") or "").casefold().split()) == norm_desc
                ]
                if len(exact_hits) == 1:
                    hit = exact_hits[0]
                    px = max(ox, min(ox + fw - 1, int(hit["xy"][0])))
                    py = max(oy, min(oy + fh - 1, int(hit["xy"][1])))
                    raw_bb = hit.get("bbox")
                    bbox = [int(v) for v in raw_bb] if isinstance(raw_bb, (list, tuple)) and len(raw_bb) == 4 else [
                        max(ox, px - 32), max(oy, py - 24), min(ox + fw, px + 32), min(oy + fh, py + 24),
                    ]
                    screen_agent.on_boxes([ScreenMatch(desc, tuple(bbox), (px, py), "cached_ocr")], False)
                    screen_agent.on_point(px, py, "hover", desc, tuple(bbox))
                    ocr_data: Dict[str, Any] = {
                        "xy": [px, py],
                        "bbox": bbox,
                        "source": "cached_ocr",
                        "frame_id": fid,
                        "state_revision": srev,
                        "reused_frame": True,
                    }
                    ixy = _clamp_image_xy(px, py, ox, oy, fw, fh, vlm_sz)
                    if ixy is not None:
                        ocr_data["image_xy"] = ixy
                    return ToolResult(True, "located", verified=True, data=ocr_data)
        else:
            fr = screen_agent.capture_fn()
            ox = int(getattr(fr, "origin_x", 0) or 0)
            oy = int(getattr(fr, "origin_y", 0) or 0)
            fw = int(getattr(fr, "width", 0) or 0)
            fh = int(getattr(fr, "height", 0) or 0)
            vlm_jpg = fr.get_vlm_jpeg(max_edge=960)
            fid = int(getattr(state_tracker, "frame_id", 0) or 0)
            srev = int(getattr(state_tracker, "state_revision", 0) or 0)
            vlm_sz = None
            if vlm_jpg:
                try:
                    import io as _io
                    from PIL import Image as _PILImage
                    with _PILImage.open(_io.BytesIO(vlm_jpg)) as _im:
                        vlm_sz = (int(_im.size[0]), int(_im.size[1]))
                except Exception:
                    vlm_sz = None

        try:
            (nx, ny), src = _locate_icon_norm_xy(desc, vlm_jpg, token)
            px = max(ox, min(ox + fw - 1, ox + int(round((nx / 1000.0) * fw))))
            py = max(oy, min(oy + fh - 1, oy + int(round((ny / 1000.0) * fh))))
            bbox = [
                max(ox, px - 32),
                max(oy, py - 24),
                min(ox + fw, px + 32),
                min(oy + fh, py + 24),
            ]
            screen_agent.on_boxes([ScreenMatch(desc, tuple(bbox), (px, py), src)], False)
            screen_agent.on_point(px, py, "hover", desc, tuple(bbox))
            res_data: Dict[str, Any] = {
                "xy": [px, py],
                "bbox": bbox,
                "source": src,
                "frame_id": fid,
                "state_revision": srev,
                "reused_frame": reuse_cached,
            }
            ixy = _clamp_image_xy(px, py, ox, oy, fw, fh, vlm_sz)
            if ixy is not None:
                res_data["image_xy"] = ixy
            return ToolResult(True, "located", verified=True, data=res_data)
        except Exception as err:
            if type(err).__name__ == "Cancelled":
                raise
            return ToolResult(False, "not_found", error=str(err)[:160])

    def _h_get_recent_actions(_args: Dict[str, Any], _token: Any) -> ToolResult:
        return ToolResult(True, "ok", verified=True, data={"actions": recent_actions_getter()[-12:]})

    def _h_wait_for_change(args: Dict[str, Any], token: Any) -> ToolResult:
        wait_ms = max(100, min(3500, int(args.get("timeout_ms") or 2000)))
        poll_ms = max(60, min(500, int(args.get("poll_ms") or 100)))
        expected_text = str(args.get("expected_text") or "").strip()
        wait_title = bool(args.get("wait_for_title_change", False))
        region = args.get("region")
        hwnd = int(args.get("hwnd") or 0)
        from .desktop_state import _image_to_grid_gray, compute_grid_diff, get_window_title_fast
        from .visual_mouse import extract_ocr_elements_with_xy

        def _cap_now():
            return capture_window_frame(hwnd) if hwnd else screen_agent.capture_fn()

        def _crop_if_region(frame_obj: Any) -> Any:
            img = getattr(frame_obj, "image", None)
            if img is None or not isinstance(region, (list, tuple)) or len(region) != 4:
                return img
            try:
                iw, ih = img.size
                ox = int(getattr(frame_obj, "origin_x", 0) or 0)
                oy = int(getattr(frame_obj, "origin_y", 0) or 0)
                x0 = max(0, min(iw - 1, int(region[0]) - ox))
                y0 = max(0, min(ih - 1, int(region[1]) - oy))
                x1 = max(x0 + 1, min(iw, int(region[2]) - ox))
                y1 = max(y0 + 1, min(ih, int(region[3]) - oy))
                return img.crop((x0, y0, x1, y1))
            except Exception:
                return img

        on_status("正在等待画面变化")
        t_start = time.perf_counter()
        f0 = _cap_now()
        if f0 is None or getattr(f0, "image", None) is None:
            return ToolResult(False, "capture_failed", error="无法获取基线画面")
        g0 = _image_to_grid_gray(_crop_if_region(f0))
        fg0 = get_foreground_focus_info()
        title0 = get_window_title_fast(int(fg0.get("fg_hwnd") or 0))
        deadline = t_start + wait_ms / 1000.0
        last_frame = f0
        # Use the last model-visible frame. A page may finish while the model is thinking.
        prev = state_tracker.last_observed
        compare_first = bool(
            not hwnd and not region and prev is not None and prev.grid_gray is not None
            and prev.state_revision == state_tracker.state_revision
            and prev.fg_hwnd and prev.fg_hwnd == int(fg0.get("fg_hwnd") or 0)
            and getattr(prev.frame, "window_hwnd", 0) == getattr(f0, "window_hwnd", 0)
            and all(getattr(prev, k) == getattr(f0, k, 0)
                    for k in ("width", "height", "origin_x", "origin_y"))
        )
        if compare_first:
            g0, title0 = prev.grid_gray, prev.fg_title
        first_poll = compare_first or bool(expected_text)
        last_ocr_check_t = float("-inf")
        ocr_frame = ocr_res = None
        matched_status = "no_change"
        global_diff = 0.0
        max_tile_diff = 0.0
        changed_tiles = 0
        flat_ticks = 0

        while time.perf_counter() < deadline:
            check(token)
            if first_poll:
                first_poll = False
                f1, fg_now = f0, fg0
            else:
                token.wait(max(0, min(poll_ms / 1000.0, deadline - time.perf_counter())))
                check(token)
                fg_now = get_foreground_focus_info()
                f1 = _cap_now()
            if hwnd == 0 and fg_now.get("fg_hwnd") != fg0.get("fg_hwnd"):
                return ToolResult(False, "focus_changed", error="等待期间窗口已切换，请重新观察")
            title_now = get_window_title_fast(int(fg_now.get("fg_hwnd") or 0))
            title_changed = bool(title0 and title_now and title_now != title0)
            if f1 is None or getattr(f1, "image", None) is None:
                return ToolResult(False, "capture_failed", error="无法获取等待后的画面")
            last_frame = f1
            g1 = _image_to_grid_gray(_crop_if_region(f1))
            global_diff, max_tile_diff, changed_tiles = compute_grid_diff(g0, g1)
            # Filter out tiny blinking-cursor noise (<0.5% global and <=2 tiles)
            meaningful_visual = (global_diff >= 0.005) or (changed_tiles >= 3) or (max_tile_diff >= 0.08)

            if wait_title and title_changed:
                matched_status = "title_changed"
                break
            if expected_text:
                # Only run OCR when meaningful visual change occurs (or after >= 0.8s fallback), NEVER every tick!
                now_t = time.perf_counter()
                if now_t - last_ocr_check_t >= (0.45 if meaningful_visual or title_changed else 0.8):
                    ocr_frame = f1
                    last_ocr_check_t = now_t
                    ocr_res = grounder.ocr.recognize(f1.jpeg_bytes)
                    if isinstance(ocr_res, dict) and ocr_res.get("ok"):
                        joined = "\n".join(str(ln.get("text") or "") for ln in (ocr_res.get("lines") or []))
                        if any("".join(expected_text.casefold().split()) in "".join(line.casefold().split()) for line in joined.splitlines()):
                            matched_status = "text_appeared"
                            break
            elif meaningful_visual or title_changed:
                matched_status = "title_changed" if title_changed else "changed"
                break
            else:
                if global_diff < 0.003 and changed_tiles == 0:
                    flat_ticks += 1
                    # Early exit when page is completely static for ~0.9s (already settled before wait began)
                    if (time.perf_counter() - t_start) >= 0.9 and flat_ticks >= 5:
                        matched_status = "settled_unchanged"
                        break
                else:
                    flat_ticks = 0

        # Collapse animation bursts into one model turn. No extra OCR on intermediate frames.
        settled = None
        mid_transition_frame = None
        mid_transition_grid = None
        if matched_status in ("changed", "title_changed") and not expected_text and not wait_title and not hwnd and not region:
            mid_transition_frame = last_frame
            mid_transition_grid = g1
            quiet = 0
            settle_step = 0.08 if wait_ms >= 250 else 0.12
            settle_until = min(deadline, time.perf_counter() + 1.65)
            while time.perf_counter() + settle_step < settle_until:
                token.wait(settle_step)
                check(token)
                sample = _cap_now()
                if sample is None:
                    break
                g2 = _image_to_grid_gray(getattr(sample, "image", None))
                if g2 is None:
                    break
                delta, _, tiles = compute_grid_diff(g1, g2)
                quiet = quiet + 1 if delta < 0.005 and tiles <= 2 else 0
                last_frame, g1 = sample, g2
                if quiet >= 2:
                    break
            settled = (quiet >= 2) if time.perf_counter() - t_start >= (2.0 * settle_step) else None
            global_diff, max_tile_diff, changed_tiles = compute_grid_diff(g0, g1)

        fg_end = get_foreground_focus_info()
        fg_end_hwnd = int(fg_end.get("fg_hwnd") or 0)
        if not hwnd and fg_end_hwnd != int(fg0.get("fg_hwnd") or 0):
            return ToolResult(False, "focus_changed", error="等待期间窗口已切换，请重新观察")
        fg_end_title = get_window_title_fast(fg_end_hwnd)
        rec, obs_meta = state_tracker.observe_and_cache(
            last_frame,
            fg_hwnd=fg_end_hwnd,
            focus_hwnd=int(fg_end.get("focus_hwnd") or 0),
            fg_title=fg_end_title,
            include_ocr=True,
            ocr_fn=grounder.ocr.recognize,
            fresh_ocr=ocr_res if ocr_frame is last_frame and isinstance(ocr_res, dict) and ocr_res.get("ok") else None,
            extract_fn=extract_ocr_elements_with_xy,
            prepare_vlm_jpeg=True,
            source="wait_for_change",
        )
        if (
            mid_transition_frame is not None
            and mid_transition_frame is not last_frame
            and mid_transition_grid is not None
            and g1 is not None
            and compute_grid_diff(mid_transition_grid, g1)[0] >= 0.04
        ):
            from .visual_targets import encode_jpeg_resized
            rec.transition_mid_jpeg = encode_jpeg_resized(mid_transition_frame, max_edge=640, quality=58)
        waited_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
        return ToolResult(
            True,
            matched_status,
            verified=matched_status not in ("no_change", "settled_unchanged"),
            data={
                "waited_ms": waited_ms,
                "settled": settled,
                "compared_model_frame": compare_first,
                "frame_id": rec.frame_id,
                "state_revision": rec.state_revision,
                "fg_hwnd": int(fg_end_hwnd or 0),
                "fg_pid": int(getattr(rec, "fg_pid", 0) or 0),
                "fg_title": fg_end_title[:72],
                "global_diff": global_diff,
                "max_tile_diff": max_tile_diff,
                "changed_tiles": changed_tiles,
                "ocr_source_frame_id": obs_meta["ocr_source_frame_id"],
                "ocr_ms": obs_meta["ocr_ms"],
                "vlm_encode_ms": obs_meta["vlm_encode_ms"],
                "ocr_cache_hit": obs_meta["ocr_cache_hit"],
                "elements": list(rec.ocr_elements or [])[:42],
            },
        )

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
    reg.register(ToolSpec(
        "wait_for_change",
        "Wait efficiently (lightweight polling, zero repeated full OCR) for a meaningful screen, title, or expected text change (e.g., after page navigation or WebGL loading), then return one fresh frame + OCR.",
        {
            "type": "object",
            "properties": {
                "hwnd": {"type": "integer"},
                "timeout_ms": {"type": "integer"},
                "expected_text": {"type": "string"},
                "wait_for_title_change": {"type": "boolean"},
                "region": {"type": "array", "items": {"type": "integer"}},
                "poll_ms": {"type": "integer"},
            },
        },
        _h_wait_for_change,
        progress_label="正在等待画面变化",
    ))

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
        from .input_target import strip_invisible_format_chars
        on_status("正在打开应用")
        app_id_or_target = str(args.get("launch_target") or args.get("app_id") or "").strip()
        name_hint = str(args.get("name") or "").strip()
        # Look up in index so arbitrary strings are never executed!
        installed = app_index.get_installed()
        entry = next((e for e in installed if e.launch_target == app_id_or_target or e.app_id == app_id_or_target), None)
        resolved_exe = (entry.exe_name if entry is not None else "").lower()
        resolved_name = (entry.name if entry is not None else name_hint).strip()

        # If model passed a human display name in `launch_target` (e.g. "Microsoft Edge") without `name`,
        # safely resolve via local `app_index.search_apps` (never executes arbitrary unindexed strings!).
        search_hint = name_hint or (
            app_id_or_target
            if app_id_or_target and not app_id_or_target.lower().startswith("shell:") and "\\" not in app_id_or_target and "/" not in app_id_or_target
            else ""
        )
        if entry is None and search_hint:
            hits = app_index.search_apps(search_hint, limit=3, exclude_hwnds=exclude_hwnds_getter())
            if len(hits) == 1 and hits[0].launch_target:
                entry_target = hits[0].launch_target
                resolved_exe = (hits[0].exe_name or "").lower()
                resolved_name = hits[0].name or search_hint
            elif hits and hits[0].match_score >= 0.90 and hits[0].launch_target:
                entry_target = hits[0].launch_target
                resolved_exe = (hits[0].exe_name or "").lower()
                resolved_name = hits[0].name or search_hint
            else:
                return ToolResult(False, "ambiguous" if len(hits) > 1 else "not_found", data={"candidates": [c.to_compact_dict() for c in hits]}, error="请指定具体的 launch_target 或消歧编号")
        elif entry is not None:
            entry_target = entry.launch_target
            # Resolve missing exe_name on `start_apps` entries (e.g. `shell:AppsFolder\MSEdge`) using merged index!
            if not resolved_exe and resolved_name:
                try:
                    m_hits = app_index.search_apps(resolved_name, limit=3, exclude_hwnds=exclude_hwnds_getter())
                    for mh in m_hits:
                        if mh.exe_name and (mh.launch_target == entry_target or entry_target in (mh.alt_launch_targets or ()) or mh.match_score >= 0.90):
                            resolved_exe = mh.exe_name.lower()
                            break
                except Exception:
                    pass
        else:
            return ToolResult(False, "not_indexed", error="未在本地应用索引中找到该启动目标，请先调用 search_apps")

        def _clean_match_str(s: str) -> str:
            return strip_invisible_format_chars(s or "").strip().casefold()

        def _window_matches_launched(w: WindowInfo) -> bool:
            w_exe = (w.exe_name or "").lower()
            if resolved_exe and w_exe and w_exe == resolved_exe:
                return True
            t_name = _clean_match_str(resolved_name)
            if not t_name:
                return False
            w_app = _clean_match_str(w.display_app_name or "")
            w_ttl = _clean_match_str(w.title or "")
            if w_app and (w_app == t_name or w_app in t_name or t_name in w_app):
                return True
            if w_ttl and t_name in w_ttl:
                return True
            # Also check clean key without spaces/invisible chars (handles "Microsoft\u200b Edge" vs "Microsoft Edge")
            t_compact = re.sub(r"\s+", "", t_name)
            w_ttl_compact = re.sub(r"\s+", "", w_ttl)
            if t_compact and len(t_compact) >= 3 and t_compact in w_ttl_compact:
                return True
            return False

        # Duplicate-launch guard: if this app already has an open window, reuse & activate it instead of opening a second instance!
        cur_open = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        existing = next((w for w in cur_open if _window_matches_launched(w)), None)
        if existing is not None:
            on_status("正在切换窗口")
            ok_act = activate_window_hwnd(existing.hwnd, existing.pid, token, timeout_s=1.5)
            if ok_act:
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
        if resolved_name:
            app_index.record_mention(resolved_name)
        # Wait briefly for a matching new visible window to appear so follow-up steps can bind it!
        new_win: Optional[WindowInfo] = None
        deadline = time.perf_counter() + 4.5
        while time.perf_counter() < deadline:
            check(token)
            token.wait(0.18)
            cur_wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
            added = [w for w in cur_wins if w.hwnd not in before_hwnds and not w.is_minimized]
            if not added:
                added = [w for w in cur_wins if w.hwnd not in before_hwnds]
            if added:
                matched = [w for w in added if _window_matches_launched(w)]
                if matched:
                    new_win = matched[0]
                    break
                # If exactly one brand-new visible top-level window appeared after >=0.7s, bind it cleanly
                if len(added) == 1 and (deadline - time.perf_counter()) <= 3.8:
                    new_win = added[0]
                    break
        if new_win is not None:
            activated = activate_window_hwnd(new_win.hwnd, new_win.pid, token, timeout_s=1.2)
            screen_agent.bind_window(new_win)
            return ToolResult(True, "launched", verified=bool(activated), side_effect=True, data={"info": info, "hwnd": new_win.hwnd, "pid": new_win.pid, "title": new_win.title[:60], "exe": new_win.exe_name, "foreground": activated})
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
                top = installed_hits[0]
                if top.launch_target and not top.running and float(getattr(top, "match_score", 0.0) or 0.0) >= 0.85:
                    hint = f"该应用当前未打开，请先调用 launch_application(launch_target={top.launch_target!r}, name={top.name!r}) 启动它。"
            return ToolResult(False, "not_found", data=data_nf, error=(hint or err))
        on_status("正在切换窗口")
        ms_idle = get_ms_since_last_user_input()
        ok = activate_window_hwnd(win.hwnd, win.pid, token)
        if ok:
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
    reg.register(ToolSpec("switch_window", "Bind Pilot's independent target pointer to an open window without stealing foreground or moving OS mouse.", {"type": "object", "properties": {"hwnd": {"type": "integer"}, "query": {"type": "string"}}}, _h_switch_window, side_effect=True))
    reg.register(ToolSpec("list_application_windows", "List all open windows belonging to an app query.", {"type": "object", "required": ["query"], "properties": {"query": {"type": "string"}}}, _h_list_windows))

    # ── 3. Independent Pointer & UI Actions (ZERO OS mouse injection!) ─────

    def _sync_target_from_hwnd(hwnd: int) -> None:
        if not hwnd:
            return
        wins = app_index.running_windows(exclude_hwnds=exclude_hwnds_getter())
        hit = next((w for w in wins if int(w.hwnd) == int(hwnd)), None)
        if hit is not None:
            screen_agent.bind_window(hit)

    independent_pointer = getattr(visual_mouse, "independent", False) is True
    pointer_delivery = "post_message" if independent_pointer else "visual_sendinput"

    def _safe_int_attr(obj: Any, attr: str, default: int = 0) -> int:
        val = getattr(obj, attr, default)
        return int(val) if isinstance(val, int) and not isinstance(val, bool) else default

    def _safe_extra_meta(vres: Any) -> Dict[str, Any]:
        extra = getattr(vres, "extra", None)
        if not isinstance(extra, dict):
            return {}
        out_m: Dict[str, Any] = {}
        ch = extra.get("child_hwnd")
        if isinstance(ch, int) and not isinstance(ch, bool) and ch > 0:
            out_m["child_hwnd"] = int(ch)
        cc = extra.get("child_class")
        if isinstance(cc, str) and cc:
            out_m["child_class"] = cc[:64]
        return out_m

    def _run_visual_click_xy(x: int, y: int, *, button: str = "left", double: bool = False, label: str = "", token: Any) -> ToolResult:
        on_status(f"正在点击「{label[:12]}」" if label else "正在点击")
        vres = visual_mouse.click_at(int(x), int(y), button=button, double=double, token=token, label=label)
        partial = (getattr(vres, "partial", False) is True) or (
            isinstance(getattr(vres, "extra", None), dict) and vres.extra.get("partial") is True
        )
        t_hwnd = _safe_int_attr(vres, "target_hwnd", 0)
        t_pid = _safe_int_attr(vres, "target_pid", 0)
        if vres.ok and t_hwnd and not independent_pointer:
            _sync_target_from_hwnd(t_hwnd)
        return ToolResult(
            vres.ok,
            vres.status,
            verified=vres.ok and not independent_pointer,
            side_effect=True,
            outcome_unknown=bool(partial),
            data={
                "delivery": pointer_delivery, "system_mouse_injected": not independent_pointer,
                "xy": list(vres.xy),
                "hwnd": t_hwnd,
                "pid": t_pid,
                **_safe_extra_meta(vres),
                "button": button,
                "double": double,
                "yielded": vres.yielded,
                "partial": partial,
            },
            error="" if vres.ok else (vres.error or vres.status),
        )

    def _check_stale_coord(
        args: Dict[str, Any],
        target_x: Optional[int] = None,
        target_y: Optional[int] = None,
    ) -> Optional[ToolResult]:
        if state_tracker is None:
            return None
        from .desktop_state import get_virtual_screen_rect, get_window_rect_and_dpi, get_window_title_fast
        fg_info = get_foreground_focus_info()
        fg_now = int(fg_info.get("fg_hwnd") or 0)
        focus_now = int(fg_info.get("focus_hwnd") or 0)
        excl_hwnds = tuple(exclude_hwnds_getter())
        excl_set = {int(h) for h in excl_hwnds if h}
        obs = getattr(state_tracker, "last_observed", None)
        inspect_hwnd = fg_now
        if fg_now in excl_set and obs is not None and int(obs.fg_hwnd or 0) not in excl_set and int(obs.fg_hwnd or 0) > 0:
            inspect_hwnd = int(obs.fg_hwnd)
        real_title = get_window_title_fast(inspect_hwnd)
        is_live_win = False
        if inspect_hwnd and os.name == "nt":
            try:
                import ctypes as _ct
                is_live_win = bool(_ct.windll.user32.IsWindow(inspect_hwnd))
            except Exception:
                is_live_win = False
        cur_title = real_title if real_title else ("" if is_live_win else None)
        cur_rect, cur_dpi = get_window_rect_and_dpi(inspect_hwnd)
        cur_screen_rect = get_virtual_screen_rect() if (obs is not None and getattr(obs, "screen_rect_at_capture", None) is not None and getattr(obs.frame, "window_hwnd", 0) == 0) else None
        nack = state_tracker.check_coordinate_freshness(
            current_fg_hwnd=inspect_hwnd,
            current_focus_hwnd=focus_now,
            current_fg_title=cur_title,
            current_fg_rect=cur_rect,
            current_fg_dpi=cur_dpi,
            target_x=target_x,
            target_y=target_y,
            exclude_hwnds=excl_hwnds,
            expected_frame_id=args.get("expected_frame_id"),
            expected_state_revision=args.get("expected_state_revision"),
            current_screen_rect=cur_screen_rect,
        )
        if nack is not None:
            return ToolResult(
                False,
                "input_nack",
                verified=False,
                side_effect=False,
                data={"input_nack": True, **nack},
                error=f"画面状态已变化（{nack.get('reason')}），已拒绝过期坐标操作，请基于最新画面重新决策",
            )
        return None

    def _h_click_at(args: Dict[str, Any], token: Any) -> ToolResult:
        x, y = int(args["x"]), int(args["y"])
        nack_res = _check_stale_coord(args, target_x=x, target_y=y)
        if nack_res is not None:
            return nack_res
        btn = "right" if str(args.get("button") or "left").lower() == "right" else "left"
        dbl = bool(args.get("double", False))
        lbl = str(args.get("label") or "")
        if visual_mouse is not None:
            return _run_visual_click_xy(x, y, button=btn, double=dbl, label=lbl, token=token)
        return ToolResult(False, "unsupported", error="当前未启用视觉鼠标模式，请使用 click(target=...) 独立控件操作")

    def _h_drag(args: Dict[str, Any], token: Any) -> ToolResult:
        x0, y0, x1, y1 = int(args["x0"]), int(args["y0"]), int(args["x1"]), int(args["y1"])
        nack_res = _check_stale_coord(args, target_x=x0, target_y=y0)
        if nack_res is not None:
            return nack_res
        if visual_mouse is None:
            return ToolResult(False, "unsupported", error="当前独立指针后端不支持后台拖拽（绝不动系统鼠标）")
        on_status("正在拖拽")
        vres = visual_mouse.drag(x0, y0, x1, y1, token=token)
        partial = (getattr(vres, "partial", False) is True) or (
            isinstance(getattr(vres, "extra", None), dict) and vres.extra.get("partial") is True
        )
        t_hwnd = _safe_int_attr(vres, "target_hwnd", 0)
        t_pid = _safe_int_attr(vres, "target_pid", 0)
        if vres.ok and t_hwnd and not independent_pointer:
            _sync_target_from_hwnd(t_hwnd)
        return ToolResult(vres.ok, vres.status, verified=vres.ok and not independent_pointer, side_effect=True, outcome_unknown=bool(partial), data={"delivery": pointer_delivery, "system_mouse_injected": not independent_pointer, "hwnd": t_hwnd, "pid": t_pid, **_safe_extra_meta(vres), "from": [x0, y0], "to": [x1, y1], "yielded": vres.yielded, "partial": partial}, error="" if vres.ok else vres.error)

    def _h_scroll_at(args: Dict[str, Any], token: Any) -> ToolResult:
        direction = "up" if str(args.get("direction") or "down").lower() in ("up", "上") else "down"
        notches = max(1, min(12, int(args.get("notches") or 4)))
        if visual_mouse is None:
            return _h_scroll(args, token)
        nack_res = _check_stale_coord(args, target_x=args.get("x"), target_y=args.get("y"))
        if nack_res is not None:
            return nack_res
        if args.get("x") is not None and args.get("y") is not None:
            x, y = int(args["x"]), int(args["y"])
        else:
            # Prefer active foreground work window center (excluding Pilot itself), then observed frame center.
            x = y = None
            obs = getattr(state_tracker, "last_observed", None) if state_tracker is not None else None
            try:
                fg_info = get_foreground_focus_info() or {}
                fg_h = int(fg_info.get("fg_hwnd") or 0)
                excl = {int(h) for h in exclude_hwnds_getter() if h}
                if fg_h and fg_h not in excl:
                    rc = get_window_rect(fg_h)
                    if rc and (rc[2] - rc[0]) >= 200 and (rc[3] - rc[1]) >= 200:
                        cx = (rc[0] + rc[2]) // 2
                        cy = (rc[1] + rc[3]) // 2
                        if obs is None or (obs.origin_x <= cx < obs.origin_x + obs.width and obs.origin_y <= cy < obs.origin_y + obs.height):
                            x, y = cx, cy
            except Exception:
                x = y = None
            if x is None or y is None:
                if obs is not None and obs.width > 0 and obs.height > 0:
                    x = int(args["x"]) if args.get("x") is not None else (obs.origin_x + obs.width // 2)
                    y = int(args["y"]) if args.get("y") is not None else (obs.origin_y + obs.height // 2)
                else:
                    fr = screen_agent.capture_fn()
                    x = int(args["x"]) if args.get("x") is not None else (fr.origin_x + fr.width // 2)
                    y = int(args["y"]) if args.get("y") is not None else (fr.origin_y + fr.height // 2)
        on_status("正在滚动")
        vres = visual_mouse.scroll_at(x, y, direction=direction, notches=notches, token=token)
        partial = (getattr(vres, "partial", False) is True) or (
            isinstance(getattr(vres, "extra", None), dict) and vres.extra.get("partial") is True
        )
        t_hwnd = _safe_int_attr(vres, "target_hwnd", 0)
        t_pid = _safe_int_attr(vres, "target_pid", 0)
        return ToolResult(vres.ok, vres.status, verified=vres.ok and not independent_pointer, side_effect=True, outcome_unknown=bool(partial), data={"delivery": pointer_delivery, "system_mouse_injected": not independent_pointer, "xy": list(vres.xy), "hwnd": t_hwnd, "pid": t_pid, **_safe_extra_meta(vres), "direction": direction, "notches": notches, "yielded": vres.yielded, "partial": partial}, error="" if vres.ok else vres.error)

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
                px = max(fr.origin_x, min(fr.origin_x + fr.width - 1, fr.origin_x + int(round((nx / 1000.0) * fr.width))))
                py = max(fr.origin_y, min(fr.origin_y + fr.height - 1, fr.origin_y + int(round((ny / 1000.0) * fr.height))))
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
    point_properties = {
        "target_ref": {"type": "string", "description": "Exact ref from the latest screen OCR. Prefer this over x,y for text."},
        "space": {"type": "string", "enum": ["desktop", "image"], "description": "Pixel space for x,y. image uses the shown thumbnail."},
        "x": {"type": "integer"}, "y": {"type": "integer"}, "label": {"type": "string"},
        "expected_frame_id": {"type": "integer"}, "expected_state_revision": {"type": "integer"},
    }
    reg.register(ToolSpec("click_at", "Click a visible target by current target_ref, or use x,y with explicit space.", {
        "type": "object", "properties": {**point_properties,
            "button": {"type": "string", "enum": ["left", "right"]}, "double": {"type": "boolean"}},
    }, _h_click_at, side_effect=True, progress_label="正在点击"))
    reg.register(ToolSpec("click", "Locate a visible text button/input/icon on screen and left-click it (visual-first).", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("click", a, t), side_effect=True, progress_label="正在点击"))
    reg.register(ToolSpec("double_click", "Locate a visible target on screen and double-click it.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("double_click", a, t), side_effect=True, progress_label="正在双击"))
    reg.register(ToolSpec("right_click", "Locate a visible target on screen and right-click it.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("right_click", a, t), side_effect=True, progress_label="正在右键"))
    reg.register(ToolSpec("open_context_menu", "Open a context menu by right-clicking a target.", {"type": "object", "required": ["target"], "properties": {"target": {"type": "string"}}}, lambda a, t: _run_screen_click("right_click", a, t), side_effect=True))
    reg.register(ToolSpec("scroll", "Scroll the active or targeted window up or down.", {"type": "object", "required": ["direction"], "properties": {"direction": {"type": "string", "enum": ["up", "down"]}, "notches": {"type": "integer"}}}, _h_scroll, side_effect=True, progress_label="正在滚动"))
    reg.register(ToolSpec(
        "scroll_at",
        "Scroll up or down over a target area. Omit x,y to scroll the active window center; when passing x,y, ALWAYS specify space='image' (shown thumbnail pixels) or space='desktop' (raw desktop pixels), or pass target_ref.",
        {
            "type": "object",
            "required": ["direction"],
            "properties": {
                "target_ref": {"type": "string", "description": "Optional OCR ref from the latest frame to scroll over."},
                "space": {"type": "string", "enum": ["desktop", "image"], "description": "Pixel space for x,y: image uses the shown thumbnail, desktop uses raw desktop pixels."},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "direction": {"type": "string", "enum": ["up", "down"]},
                "notches": {"type": "integer", "minimum": 1, "maximum": 12, "description": "Wheel notches (1-12)."},
                "expected_frame_id": {"type": "integer"},
                "expected_state_revision": {"type": "integer"},
            },
        },
        _h_scroll_at,
        side_effect=True,
        progress_label="正在滚动",
    ))
    reg.register(ToolSpec(
        "drag",
        "Smoothly drag from [x0, y0] to [x1, y1] (specify space='image' for thumbnail pixels or 'desktop' for raw pixels; yields & releases immediately if user moves mouse).",
        {
            "type": "object",
            "required": ["x0", "y0", "x1", "y1"],
            "properties": {
                "space": {"type": "string", "enum": ["desktop", "image"], "description": "Pixel space for x0,y0,x1,y1."},
                "x0": {"type": "integer"},
                "y0": {"type": "integer"},
                "x1": {"type": "integer"},
                "y1": {"type": "integer"},
                "expected_frame_id": {"type": "integer"},
                "expected_state_revision": {"type": "integer"},
            },
        },
        _h_drag,
        side_effect=True,
        progress_label="正在拖拽",
    ))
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
                    px = max(fr.origin_x, min(fr.origin_x + fr.width - 1, fr.origin_x + int(round((nx / 1000.0) * fr.width))))
                    py = max(fr.origin_y, min(fr.origin_y + fr.height - 1, fr.origin_y + int(round((ny / 1000.0) * fr.height))))
                    bbox = (
                        max(fr.origin_x, px - 56),
                        max(fr.origin_y, py - 28),
                        min(fr.origin_x + fr.width, px + 56),
                        min(fr.origin_y + fr.height, py + 28),
                    )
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

    def _capture_input_recipient(uia_worker: Any = None) -> Dict[str, Any]:
        """Snapshot the actual input recipient (top-level HWND, child focus HWND, caret HWND, and redacted UIA identity)."""
        fg = get_foreground_focus_info() or {}
        rec: Dict[str, Any] = {
            "fg_hwnd": int(fg.get("fg_hwnd") or 0),
            "focus_hwnd": int(fg.get("focus_hwnd") or 0),
            "caret_hwnd": int(fg.get("caret_hwnd") or 0),
            "uia_id": "",
            "uia_meta": {},
        }
        info_fn = getattr(uia_worker, "focused_element_info", None)
        if callable(info_fn):
            try:
                info = info_fn()
                if isinstance(info, dict):
                    if info.get("ok"):
                        rec["uia_id"] = str(info.get("identity") or "")[:160]
                        # Redacted structural diagnostics only (NEVER reads text/value/title!)
                        rec["uia_meta"] = {
                            "pid": int(info.get("pid") or 0),
                            "hwnd": int(info.get("hwnd") or 0),
                            "runtime_id": str(info.get("runtime_id") or "")[:80],
                            "control_type": str(info.get("control_type") or "")[:40],
                            "automation_id": str(info.get("automation_id") or "")[:64],
                            "empty_aid": bool(info.get("empty_aid", not bool(info.get("automation_id")))),
                            "class_name": str(info.get("class_name") or "")[:48],
                            "is_password": bool(info.get("is_password", False)),
                            "editable": bool(info.get("editable", False)),
                            "has_value_pattern": bool(info.get("has_value_pattern", False)),
                            "bounds": info.get("bounds"),
                            "parent_control_type": str(info.get("parent_control_type") or "")[:40],
                            "parent_automation_id": str(info.get("parent_automation_id") or "")[:64],
                            "parent_runtime_id": str(info.get("parent_runtime_id") or "")[:80],
                        }
                        return rec
                    else:
                        rec["uia_meta"] = {"ok": False, "error": str(info.get("error") or "")[:64]}
                        return rec
            except Exception:
                rec["uia_meta"] = {"ok": False, "error": "uia_query_failed"}
                return rec
        fn = getattr(uia_worker, "focused_element_identity", None)
        if callable(fn):
            try:
                uid = fn()
                if isinstance(uid, str) and uid:
                    rec["uia_id"] = uid[:160]
            except Exception:
                pass
        return rec

    def _recipients_match(
        expected: Dict[str, Any],
        current: Dict[str, Any],
        *,
        phase: str = "during_write",
        click_xy: Optional[Tuple[int, int]] = None,
        write_verified: bool = False,
    ) -> Tuple[bool, str]:
        from .input_target import check_recipient_transition
        ok_t, why_t = check_recipient_transition(
            expected,
            current,
            phase=phase,
            click_xy=click_xy,
            write_verified=write_verified,
        )
        return (ok_t, "" if ok_t else why_t)

    def _try_native_child_edit_write(target_hwnd: int, text: str, *, clear_first: bool = False) -> Tuple[bool, str]:
        """Tier 2 background input: send EM_REPLACESEL directly to verified native Win32 Edit/RichEdit child HWND
        without stealing focus, moving OS mouse, or touching clipboard."""
        if not target_hwnd or not hasattr(ctypes, "windll"):
            return (False, "unsupported")
        try:
            u32 = ctypes.windll.user32
            EM_SETSEL = 0x00B1
            EM_REPLACESEL = 0x00C2
            SMTO_ABORTIFHUNG = 0x0002
            res_out = ctypes.c_size_t(0)
            if clear_first:
                u32.SendMessageTimeoutW(ctypes.c_void_p(int(target_hwnd)), EM_SETSEL, 0, -1, SMTO_ABORTIFHUNG, 500, ctypes.byref(res_out))
            buf = ctypes.create_unicode_buffer(text)
            ok_sm = u32.SendMessageTimeoutW(
                ctypes.c_void_p(int(target_hwnd)),
                EM_REPLACESEL,
                1,
                ctypes.cast(buf, ctypes.c_void_p),
                SMTO_ABORTIFHUNG,
                800,
                ctypes.byref(res_out),
            )
            return (bool(ok_sm), "native_child_em_replacesel" if ok_sm else "send_timeout")
        except Exception as exc:
            return (False, str(exc)[:80])

    def _paced_edit(snap, rec, text, token):
        """Opt-in visible typing into an empty, focused native multiline edit."""
        child = int(rec.get("focus_hwnd") or 0)
        if not child or child == snap.hwnd or not rec.get("uia_id"):
            return None
        api = ctypes.windll.user32
        hwnd = ctypes.c_void_p(child)
        name = ctypes.create_unicode_buffer(128)
        api.GetClassNameW(hwnd, name, len(name))
        if not name.value.lower().startswith("richedit"):
            return None
        style = api.GetWindowLongW(hwnd, -16)
        if not style & 4 or style & (0x20 | 0x800):
            return None
        chars = text.replace("\r\n", "\n").replace("\r", "\n")
        sent = 0
        def stop(reason, uncertain=False):
            return ToolResult(False, "partial_typed" if sent or uncertain else "input_nack",
                              side_effect=bool(sent or uncertain), outcome_unknown=bool(sent or uncertain),
                              data={"chars_sent": sent, "submitted": False}, error=reason)
        def matches(prefix):
            buf = ctypes.create_unicode_buffer(2 * len(prefix) + 4)
            out = ctypes.c_size_t()
            ok = api.SendMessageTimeoutW(hwnd, 0x000D, len(buf), ctypes.cast(buf, ctypes.c_void_p),
                                         2, 300, ctypes.byref(out))
            return ok and buf.value.replace("\r\n", "\n").replace("\r", "\n") == prefix
        base = visual_mouse._physical_count()
        for i, ch in enumerate(chars):
            reason = visual_mouse._check_yield(token, base)
            fg = get_foreground_focus_info()
            if reason or fg.get("fg_hwnd") != snap.hwnd or fg.get("fg_pid") != snap.pid or fg.get("focus_hwnd") != child:
                return stop(reason or "focus_changed")
            if not matches(chars[:i]):
                return stop("editor_not_empty_or_changed")
            check(token)
            ok, reason = _try_native_child_edit_write(child, "\r" if ch == "\n" else ch)
            if not ok:
                return stop(reason, True)
            sent += 1
            token.wait(0.22 if ch == "\n" else 0.086)
        if not matches(chars):
            return stop("readback_mismatch")
        return ToolResult(True, "typed", verified=True, side_effect=True,
                          data={"delivery": "paced_native_edit", "typed": True, "text": text,
                                "submitted": False, "chars_sent": sent, "hwnd": snap.hwnd,
                                "focus_hwnd": child, "recipient": rec})

    def _ensure_target_foreground_for_kbd(token: Any, *, expected_hwnd: int = 0) -> None:
        """If Pilot's own bar OR an empty Desktop Shell window holds focus, return focus to bound target
        without ever stealing focus from another active user application window!"""
        fg_now = int(get_foreground_focus_info().get("fg_hwnd") or 0)
        excl = set(exclude_hwnds_getter())
        cur = getattr(screen_agent, "active_target", None)
        if expected_hwnd and fg_now and fg_now != expected_hwnd:
            return
        if visual_mouse is not None and fg_now and fg_now not in excl and not expected_hwnd:
            prev_cur = cur
            _sync_target_from_hwnd(fg_now)
            cur = getattr(screen_agent, "active_target", cur)
            # If fg_now was Desktop/Shell (filtered out of running_windows, so sync did not bind fg_now),
            # activate our already-bound target window cleanly instead of failing with background_keyboard_forbidden!
            if cur is not None and int(getattr(cur, "hwnd", 0)) and int(cur.hwnd) != fg_now:
                fg_is_work_win = any(int(w.hwnd) == fg_now for w in app_index.running_windows(exclude_hwnds=exclude_hwnds_getter()))
                if not fg_is_work_win:
                    activate_window_hwnd(int(cur.hwnd), int(getattr(cur, "pid", 0)), token, timeout_s=1.2)
            elif prev_cur is None and cur is None:
                pass
        elif not expected_hwnd and cur is not None and int(getattr(cur, "hwnd", 0)) and fg_now != int(cur.hwnd):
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
        clear_first = bool(args.get("clear_first", False))
        expected_rec = args.get("_expected_recipient")
        raw_target_xy = args.get("_target_xy")
        target_xy: Optional[Tuple[int, int]] = (
            (int(raw_target_xy[0]), int(raw_target_xy[1]))
            if isinstance(raw_target_xy, (list, tuple)) and len(raw_target_xy) == 2
            else None
        )
        on_status("正在输入")
        if visual_mouse is not None or not as_draft:
            _ensure_target_foreground_for_kbd(token, expected_hwnd=int((expected_rec or {}).get("fg_hwnd") or 0))
        rec_before = expected_rec if isinstance(expected_rec, dict) else _capture_input_recipient(uia)
        if isinstance(expected_rec, dict):
            cur_pre = _capture_input_recipient(uia)
            ok_r, r_why = _recipients_match(expected_rec, cur_pre, phase="pre_write", click_xy=target_xy)
            if not ok_r:
                return ToolResult(
                    False,
                    "focus_changed",
                    verified=False,
                    side_effect=False,
                    outcome_unknown=False,
                    data={"typed": False, "submitted": False, "reason": r_why, "recipient_before": expected_rec, "recipient_after": cur_pre},
                    error=f"输入前焦点目标发生变化（{r_why}），已停止输入",
                )
            # If click triggered a legitimate same-window container -> inner edit convergence, lock onto the settled edit!
            if cur_pre.get("uia_id") and cur_pre.get("uia_id") != expected_rec.get("uia_id"):
                rec_before = cur_pre
        # In Skydive-style visual mode, PREFER element-bound UIA ValuePattern.SetValue
        # onto the exact verified focused element (by RuntimeId) so JS focus shifts inside
        # `input` callbacks can NEVER spill characters into a wrong target box B!
        if visual_mouse is not None and hasattr(screen_agent, "_current_target_snapshot"):
            snap = screen_agent._current_target_snapshot(None)
            if snap is None:
                return ToolResult(False, "not_found", error="未找到当前焦点窗口，请先点击输入框或激活窗口")
            exp_uia_id = str(rec_before.get("uia_id") or "")
            exp_meta = rec_before.get("uia_meta") or {}
            if isinstance(exp_meta, dict) and exp_meta.get("is_password"):
                return ToolResult(
                    False,
                    "password_blocked",
                    verified=False,
                    side_effect=False,
                    data={"typed": False, "submitted": False, "hwnd": snap.hwnd, "recipient_before": rec_before},
                    error="检测到密码输入框，已拒绝自动写入",
                )
            if (os.getenv("LIVE_PILOT_VISIBLE_TYPING") == "1" and not as_draft
                    and not clear_first and text and os.name == "nt"):
                paced = _paced_edit(snap, rec_before, text, token)
                if paced is not None:
                    return paced
            set_fv = getattr(uia, "set_focused_value", None)
            # Chromium OmniboxViewViews inline-autocompletes stale history URLs onto ValuePattern.SetValue,
            # causing `actual != target` (e.g. appending `/search?q=...`). Route it via locked SendInput instead.
            is_chromium_omnibox = (
                isinstance(exp_meta, dict)
                and str(exp_meta.get("class_name") or "") == "OmniboxViewViews"
            )
            if callable(set_fv) and exp_uia_id and not as_draft and not is_chromium_omnibox:
                try:
                    fv_res = set_fv(
                        text,
                        expected_identity=exp_uia_id,
                        expected_runtime_id=str(exp_meta.get("runtime_id") or "") if isinstance(exp_meta, dict) else "",
                        expected_automation_id=str(exp_meta.get("automation_id") or "") if isinstance(exp_meta, dict) else "",
                        expected_pid=int(exp_meta.get("pid") or 0) if isinstance(exp_meta, dict) else 0,
                        clear_first=clear_first,
                        no_overwrite=False,
                    )
                except Exception as exc:
                    fv_res = {"ok": False, "status": "outcome_unknown", "outcome_unknown": True, "error": str(exc)[:120]}
                if isinstance(fv_res, dict):
                    fv_status = str(fv_res.get("status") or "")
                    fv_match_kind = str(fv_res.get("match_kind") or "")
                    is_deterministic_noop = (
                        (fv_status == "no_op_unchanged" or fv_match_kind == "no_op_unchanged")
                        and not bool(fv_res.get("outcome_unknown", False))
                    )
                    if fv_status != "value_pattern_unsupported" and not is_deterministic_noop:
                        rec_after = _capture_input_recipient(uia)
                        verified_ok = bool(fv_res.get("verified"))
                        ok_same, drift_why = _recipients_match(
                            rec_before,
                            rec_after,
                            phase="post_write",
                            click_xy=target_xy,
                            write_verified=verified_ok,
                        )
                        # Also respect worker-side after_identity check using the same structural verifier
                        worker_drifted = bool(fv_res.get("focus_changed"))
                        if worker_drifted and verified_ok and ok_same:
                            # Build worker-observed after recipient to double-check structural safety
                            w_after_rec = {
                                "fg_hwnd": rec_after.get("fg_hwnd") or rec_before.get("fg_hwnd"),
                                "focus_hwnd": fv_res.get("after_hwnd") or rec_after.get("focus_hwnd"),
                                "uia_id": str(fv_res.get("after_identity") or rec_after.get("uia_id") or ""),
                                "uia_meta": {
                                    "pid": fv_res.get("after_pid") or (rec_after.get("uia_meta") or {}).get("pid"),
                                    "runtime_id": fv_res.get("after_runtime_id") or "",
                                    "parent_runtime_id": fv_res.get("after_parent_runtime_id") or (rec_after.get("uia_meta") or {}).get("parent_runtime_id") or "",
                                    "automation_id": fv_res.get("after_automation_id") or "",
                                    "control_type": fv_res.get("after_control_type") or (rec_after.get("uia_meta") or {}).get("control_type") or "",
                                    "class_name": fv_res.get("after_class_name") or "",
                                    "is_password": bool(fv_res.get("after_is_password", False)),
                                    "editable": bool((rec_after.get("uia_meta") or {}).get("editable", False)),
                                    "bounds": fv_res.get("after_bounds") or (rec_after.get("uia_meta") or {}).get("bounds"),
                                },
                            }
                            ok_w, why_w = _recipients_match(
                                rec_before,
                                w_after_rec,
                                phase="post_write",
                                click_xy=target_xy,
                                write_verified=verified_ok,
                            )
                            if ok_w:
                                worker_drifted = False
                            else:
                                drift_why = why_w
                        drifted = worker_drifted or (not ok_same)
                        if drifted:
                            return ToolResult(
                                False,
                                "focus_changed",
                                verified=False,
                                side_effect=True,
                                # Element-bound SetValue wrote ONLY to target A; wrong target B received 0 chars.
                                outcome_unknown=bool(fv_res.get("outcome_unknown", False)) and not verified_ok,
                                data={
                                    "delivery": "uia_focused_value",
                                    "typed": verified_ok,
                                    "submitted": False,
                                    "focus_changed": True,
                                    "wrong_target_chars": 0,
                                    "match_kind": fv_match_kind,
                                    "before_len": fv_res.get("before_len"),
                                    "after_len": fv_res.get("actual_len"),
                                    "reason": drift_why or str(fv_res.get("error") or "uia_element_changed"),
                                    "as_draft": as_draft,
                                    "hwnd": snap.hwnd,
                                    "focus_hwnd": rec_after["focus_hwnd"],
                                    "recipient_before": rec_before,
                                    "recipient_after": rec_after,
                                },
                                error=f"目标写入后焦点发生变化（{drift_why or fv_res.get('error') or 'uia_element_changed'}），已阻止回车提交（未向错误输入框写字）",
                            )
                        if verified_ok and (fv_res.get("ok") or ok_same):
                            return ToolResult(
                                True,
                                "typed",
                                verified=True,
                                side_effect=True,
                                data={
                                    "delivery": "uia_focused_value",
                                    "text": text,
                                    "typed": True,
                                    "submitted": False,
                                    "wrong_target_chars": 0,
                                    "match_kind": fv_match_kind or "exact_verified",
                                    "has_autocomplete_suffix": bool(fv_res.get("has_autocomplete_suffix", False)),
                                    "read_channel": str(fv_res.get("read_channel") or "value_pattern"),
                                    "before_len": fv_res.get("before_len"),
                                    "after_len": fv_res.get("actual_len"),
                                    "as_draft": as_draft,
                                    "hwnd": snap.hwnd,
                                    "focus_hwnd": rec_after["focus_hwnd"],
                                    "recipient": rec_after,
                                },
                            )
                        # Hard-stop on password_blocked, readonly, not_empty, recipient_unverifiable, outcome_unknown!
                        # NEVER fall back to global SendInput when direct write failed for identity/safety reasons.
                        return ToolResult(
                            False,
                            fv_status or "uia_write_failed",
                            verified=False,
                            side_effect=bool(fv_res.get("outcome_unknown")),
                            outcome_unknown=bool(fv_res.get("outcome_unknown")),
                            data={
                                "delivery": "uia_focused_value",
                                "typed": False,
                                "submitted": False,
                                "match_kind": fv_match_kind,
                                "before_len": fv_res.get("before_len"),
                                "after_len": fv_res.get("actual_len"),
                                "reason": str(fv_res.get("error") or fv_status),
                                "hwnd": snap.hwnd,
                                "recipient_before": rec_before,
                                "recipient_after": rec_after,
                            },
                            error=f"直接写入目标控件未完成（{fv_res.get('error') or fv_status}），已停止以避免串框",
                        )

            # Tier 2: Background native Win32 child edit message (EM_REPLACESEL) when target is a verified
            # native Win32 edit child HWND (zero focus steal, zero OS mouse, zero clipboard!).
            from .input_target import profile_from_recipient
            t_prof = profile_from_recipient(rec_before)
            if t_prof.is_native_child_edit and not t_prof.is_password and not t_prof.is_readonly and not as_draft:
                ok_t2, _why_t2 = _try_native_child_edit_write(t_prof.focus_hwnd, text, clear_first=clear_first)
                if ok_t2:
                    rec_after_t2 = _capture_input_recipient(uia)
                    ok_s2, _ = _recipients_match(rec_before, rec_after_t2, phase="post_write", click_xy=target_xy, write_verified=True)
                    after_vlen = (rec_after_t2.get("uia_meta") or {}).get("value_len", -1)
                    if ok_s2 and (after_vlen == len(text) or after_vlen >= len(text)):
                        return ToolResult(
                            True,
                            "typed",
                            verified=True,
                            side_effect=True,
                            data={
                                "delivery": "native_child_em_replacesel",
                                "text": text,
                                "typed": True,
                                "submitted": False,
                                "wrong_target_chars": 0,
                                "as_draft": as_draft,
                                "hwnd": snap.hwnd,
                                "focus_hwnd": rec_after_t2["focus_hwnd"],
                                "recipient": rec_after_t2,
                            },
                        )

            # Tier 3 Fallback ONLY when ValuePattern is unsupported, deterministic `no_op_unchanged` (zero side-effect!),
            # OmniboxViewViews, as_draft, or mock without set_focused_value.
            # NEVER reached after `outcome_unknown=True`!
            # Check recipient identity BEFORE EVERY SINGLE CHARACTER chunk (chunk_size=1 when UIA ID is locked)
            # and stop immediately on any drift or unverifiable recipient (partial_typed, NEVER auto-retry).
            # If a UIA worker failed or returned an empty identity,
            # refuse automated global SendInput rather than typing blind into an unknown recipient!
            has_uia_lock = bool(exp_uia_id)
            if (
                not has_uia_lock
                and isinstance(exp_meta, dict)
                and bool(exp_meta)
            ):
                return ToolResult(
                    False,
                    "recipient_unverifiable",
                    verified=False,
                    side_effect=False,
                    data={
                        "typed": False,
                        "submitted": False,
                        "reason": str(exp_meta.get("error") or "uia_identity_unavailable"),
                        "hwnd": snap.hwnd,
                        "recipient_before": rec_before,
                    },
                    error="无法核验当前焦点控件身份（UIA 查询失败），已停止自动输入以避免串框",
                )
            # For canvas-backed web apps (e.g. WebGL/Flutter) where the initial focus is a non-editable
            # Group/Document/Pane container and typing char 1 dynamically mounts an Edit inside the SAME
            # window (fg_hwnd + pid), allow promotion ONLY if the newly mounted Edit's bounding box
            # actually contains the clicked target point `target_xy` (within 40px) AND sits inside the
            # original container bounds! An unrelated popup/sidebar Edit stealing focus is strictly blocked.
            lock_state = {"rec": rec_before, "promoted": False}
            def _is_canvas_to_edit_promotion(prev_r: Dict[str, Any], cur_r: Dict[str, Any]) -> bool:
                if lock_state["promoted"]:
                    return False
                if int(prev_r.get("fg_hwnd") or 0) <= 0 or int(cur_r.get("fg_hwnd") or 0) != int(prev_r.get("fg_hwnd") or 0):
                    return False
                pm = prev_r.get("uia_meta") or {}
                cm = cur_r.get("uia_meta") or {}
                if not isinstance(pm, dict) or not isinstance(cm, dict):
                    return False
                if pm.get("editable") or pm.get("control_type") not in ("ControlType.Group", "ControlType.Document", "ControlType.Pane"):
                    return False
                if cm.get("is_password"):
                    return False
                if int(pm.get("pid") or 0) <= 0 or int(cm.get("pid") or 0) != int(pm.get("pid") or 0):
                    return False
                if cm.get("control_type") not in ("ControlType.Edit", "ControlType.ComboBox") or not bool(cur_r.get("uia_id")):
                    return False
                # STRICT spatial & structural target-binding requirement:
                # Never blindly accept ANY Edit appearing in the same process!
                cb = cm.get("bounds")
                if not (isinstance(cb, (list, tuple)) and len(cb) == 4):
                    return False
                cl, ct, cr, cbot = (int(cb[0]), int(cb[1]), int(cb[2]), int(cb[3]))
                if cr <= cl or cbot <= ct:
                    return False
                if target_xy is None:
                    return False
                tx, ty = target_xy
                pad = 40
                if not (cl - pad <= tx <= cr + pad and ct - pad <= ty <= cbot + pad):
                    return False
                pb = pm.get("bounds")
                if not isinstance(pb, (list, tuple)) or len(pb) != 4:
                    return False
                pl, pt, pr, pbot = map(int, pb)
                return (pl <= tx < pr and pt <= ty < pbot
                        and cl >= pl - 24 and ct >= pt - 24 and cr <= pr + 24 and cbot <= pbot + 24)

            def _per_chunk_check() -> Tuple[bool, str]:
                if not has_uia_lock:
                    cur_fg_info = get_foreground_focus_info() or {}
                    cur_fg = int(cur_fg_info.get("fg_hwnd") or 0)
                    exp_fg = int(lock_state["rec"].get("fg_hwnd") or 0)
                    if exp_fg and cur_fg != exp_fg:
                        return (False, "fg_hwnd_changed")
                    cur_foc = int(cur_fg_info.get("focus_hwnd") or 0)
                    exp_foc = int(lock_state["rec"].get("focus_hwnd") or 0)
                    if exp_foc and cur_foc != exp_foc:
                        return (False, "focus_hwnd_changed")
                    cur_caret = int(cur_fg_info.get("caret_hwnd") or 0)
                    exp_caret = int(lock_state["rec"].get("caret_hwnd") or 0)
                    if exp_caret and cur_caret and cur_caret != exp_caret:
                        return (False, "caret_hwnd_changed")
                    return (True, "")
                cur_r = _capture_input_recipient(uia)
                ok_m, why_m = _recipients_match(lock_state["rec"], cur_r)
                if ok_m:
                    return (True, "")
                if why_m in ("uia_element_changed", "focus_hwnd_changed") and _is_canvas_to_edit_promotion(lock_state["rec"], cur_r):
                    lock_state["rec"] = cur_r
                    lock_state["promoted"] = True
                    return (True, "")
                return (False, why_m)

            type_kw: Dict[str, Any] = {
                "target_snapshot": snap,
                "token": token,
                "gate": getattr(screen_agent, "gate", None),
                "authorize_keyboard": lambda s, sc: bool(screen_agent.authorize_keyboard_fn(token, s, sc)) if screen_agent.authorize_keyboard_fn else True,
                "is_draft": as_draft,
                "allow_overwrite_selected": not as_draft,
            }
            if has_uia_lock:
                type_kw["chunk_size"] = 1
                type_kw["recipient_check_fn"] = _per_chunk_check
            ex_res = screen_agent.executor.type_text(text, **type_kw)
            rec_after = _capture_input_recipient(uia)
            ok_same, drift_why = _recipients_match(lock_state["rec"], rec_after)
            if not ok_same and _is_canvas_to_edit_promotion(lock_state["rec"], rec_after):
                lock_state["rec"] = rec_after
                lock_state["promoted"] = True
                ok_same, drift_why = True, ""
            raw_chars_sent = getattr(ex_res, "chars_sent", 0)
            chars_sent_val = int(raw_chars_sent) if isinstance(raw_chars_sent, (int, float)) else 0
            raw_partial = getattr(ex_res, "partial", False)
            partial_val = bool(raw_partial) if isinstance(raw_partial, bool) else False
            if not ok_same:
                return ToolResult(
                    False,
                    "focus_changed",
                    verified=False,
                    side_effect=True,
                    outcome_unknown=True,
                    data={
                        "delivery": ex_res.delivery,
                        "typed": bool(ex_res.ok),
                        "partial": partial_val,
                        "chars_sent": chars_sent_val,
                        "submitted": False,
                        "focus_changed": True,
                        "reason": drift_why,
                        "as_draft": as_draft,
                        "hwnd": snap.hwnd,
                        "focus_hwnd": rec_after["focus_hwnd"],
                        "recipient_before": rec_before,
                        "recipient_after": rec_after,
                    },
                    error=f"输入期间焦点接收者发生变化（{drift_why}），已中止后续提交，请核查目标输入框内容",
                )
            return ToolResult(
                bool(ex_res.ok),
                ("draft_typed" if as_draft else "typed") if ex_res.ok else (ex_res.reason or "type_failed"),
                verified=bool(ex_res.ok),
                side_effect=True,
                outcome_unknown=bool(not ex_res.ok and partial_val),
                data={
                    "delivery": ex_res.delivery,
                    "text": text,
                    "typed": bool(ex_res.ok),
                    "partial": partial_val,
                    "chars_sent": chars_sent_val,
                    "submitted": False,
                    "as_draft": as_draft,
                    "hwnd": snap.hwnd,
                    "focus_hwnd": rec_after["focus_hwnd"],
                    "recipient": rec_after,
                    "promoted_from_canvas": bool(lock_state["promoted"]),
                },
                error="" if ex_res.ok else f"输入失败：{ex_res.reason}",
            )
        out = screen_agent.run_command(
            ScreenCommand("draft_message" if as_draft else "type", text=text, raw=text),
            token,
            allow_control=True,
        )
        rec_after = _capture_input_recipient(uia)
        ok_same, drift_why = _recipients_match(rec_before, rec_after)
        focus_drifted = (out.delivery == "keyboard_sendinput" and rec_before["fg_hwnd"] != 0 and not ok_same)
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
                    "hwnd": out.target_hwnd or rec_after["fg_hwnd"],
                    "focus_hwnd": rec_after["focus_hwnd"],
                },
                "recipient_before": rec_before,
                "recipient_after": rec_after,
                "focus_changed": focus_drifted,
                "reason": drift_why,
            },
            error=("输入期间前景焦点控件发生变化，已停止后续输入" if focus_drifted else ("" if ok_typed else out.message)),
        )

    def _h_hotkey(args: Dict[str, Any], token: Any) -> ToolResult:
        combo = str(args.get("combo") or args.get("key") or "")
        expected_rec = args.get("_expected_recipient")
        exp_hwnd = int((expected_rec or {}).get("fg_hwnd") or 0)
        _ensure_target_foreground_for_kbd(token, expected_hwnd=exp_hwnd)
        if isinstance(expected_rec, dict):
            cur_rec = _capture_input_recipient(uia)
            ok_r, r_why = _recipients_match(expected_rec, cur_rec)
            if not ok_r:
                return ToolResult(
                    False,
                    "focus_changed",
                    verified=False,
                    side_effect=False,
                    data={"combo": combo, "submitted": False, "reason": r_why, "recipient_before": expected_rec, "recipient_after": cur_rec},
                    error=f"按键发送前焦点目标发生变化（{r_why}），已取消 {combo}",
                )
        out = screen_agent.run_command(ScreenCommand("hotkey", text=combo, raw=combo), token, allow_control=True)
        out_unknown = "unknown" in str(getattr(out, "termination_reason", "") or "").lower() or "unknown" in str(getattr(out, "status", "") or "").lower()
        return ToolResult(
            out.status == "hotkey",
            out.status,
            verified=bool(out.verified),
            side_effect=True,
            outcome_unknown=out_unknown,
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

    # ── 4b. Safe Composite Input Primitives (P0.5-B) ────────────────────────
    # Reuse existing click/type/hotkey executors with strict step-by-step verification:
    # - `submit` defaults to False (NEVER auto-submits unless caller explicitly sets True).
    # - `as_draft=True` STRICTLY forbids `submit`.
    # - Any input_nack, click failure, yield, cancel, or foreground switch aborts immediately.

    def _h_type_and_enter(args: Dict[str, Any], token: Any) -> ToolResult:
        text = str(args["text"])
        as_draft = bool(args.get("as_draft", False))
        submit = bool(args.get("submit", False)) and not as_draft
        clear_first = bool(args.get("clear_first", False))
        atomic_actions: List[str] = []

        # Lock onto the EXACT input recipient (fg_hwnd + focus_hwnd + caret_hwnd + optional UIA id)
        expected_rec = args.get("_expected_recipient")
        if not isinstance(expected_rec, dict):
            expected_rec = _capture_input_recipient(uia)

        recipient_meta = expected_rec.get("uia_meta") or {}
        if recipient_meta and (not expected_rec.get("uia_id") or recipient_meta.get("is_password")):
            return ToolResult(False, "recipient_unverifiable", verified=False, side_effect=False,
                              data={"typed": False, "submitted": False, "stage": "before_clear"},
                              error="输入框身份无法确认或为密码框，未发送全选、文字或回车")
        if clear_first and not (isinstance(expected_rec.get("uia_meta"), dict) and expected_rec["uia_meta"].get("has_value_pattern") and expected_rec.get("uia_id")):
            check(token)
            clr_res = _h_hotkey({"combo": "ctrl+a", "_expected_recipient": expected_rec}, token)
            atomic_actions.append("hotkey")
            if not clr_res.ok:
                return ToolResult(False, clr_res.status, verified=False, side_effect=True, data={"typed": False, "submitted": False, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "clear_first"}, error=clr_res.error)
            ok_c, c_why = _recipients_match(expected_rec, _capture_input_recipient(uia))
            if not ok_c:
                return ToolResult(False, "focus_changed", verified=False, side_effect=True, data={"typed": False, "submitted": False, "reason": c_why, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "after_clear"}, error=f"全选期间焦点目标发生变化（{c_why}），已停止输入与回车")

        check(token)
        type_args: Dict[str, Any] = {"text": text, "as_draft": as_draft, "clear_first": clear_first, "_expected_recipient": expected_rec}
        if args.get("_target_xy") is not None:
            type_args["_target_xy"] = args.get("_target_xy")
        t_res = _h_type_text(type_args, token)
        atomic_actions.append("type_text")
        if not t_res.ok:
            return ToolResult(
                False,
                t_res.status,
                verified=False,
                side_effect=True,
                outcome_unknown=t_res.outcome_unknown,
                data={**t_res.data, "submitted": False, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "type_text"},
                error=t_res.error,
            )

        if not submit:
            return ToolResult(
                True,
                t_res.status,
                verified=t_res.verified,
                side_effect=True,
                data={**t_res.data, "submitted": False, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions)},
            )

        # If focus legally converged onto a settled child edit or canvas-promoted Edit, update expected_rec!
        if isinstance((t_res.data or {}).get("recipient"), dict):
            new_r = t_res.data["recipient"]
            if bool((t_res.data or {}).get("promoted_from_canvas")) or (
                new_r.get("uia_id")
                and new_r.get("uia_id") != expected_rec.get("uia_id")
                and _recipients_match(expected_rec, new_r, phase="post_write", click_xy=args.get("_target_xy"), write_verified=True)[0]
            ):
                expected_rec = new_r

        # If browser omnibox appended an inline autocomplete suffix, clear the highlighted suffix before Enter!
        if bool((t_res.data or {}).get("has_autocomplete_suffix", False)):
            _h_hotkey({"combo": "delete", "_expected_recipient": expected_rec}, token)

        # Re-check recipient BEFORE brief wait AND AGAIN right AFTER wait (immediately before Enter!)
        check(token)
        cur_rec1 = _capture_input_recipient(uia)
        ok_1, why_1 = _recipients_match(expected_rec, cur_rec1, phase="post_write", click_xy=args.get("_target_xy"), write_verified=True)
        if not ok_1:
            return ToolResult(
                False,
                "typed_not_submitted",
                verified=False,
                side_effect=True,
                outcome_unknown=False,
                data={"typed": True, "submitted": False, "reason": why_1, "recipient_before": expected_rec, "recipient_after": cur_rec1, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "before_enter"},
                error=f"输入后焦点接收者发生变化（{why_1}），已保留输入且取消回车提交",
            )
        token.wait(0.04)
        check(token)
        cur_rec2 = _capture_input_recipient(uia)
        ok_2, why_2 = _recipients_match(expected_rec, cur_rec2, phase="post_write", click_xy=args.get("_target_xy"), write_verified=True)
        if not ok_2:
            return ToolResult(
                False,
                "typed_not_submitted",
                verified=False,
                side_effect=True,
                outcome_unknown=False,
                data={"typed": True, "submitted": False, "reason": why_2, "recipient_before": expected_rec, "recipient_after": cur_rec2, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "after_wait_before_enter"},
                error=f"等待提交前焦点接收者发生变化（{why_2}），已取消回车提交",
            )
        # Only press Enter when current focused element is actually editable or identical to expected_rec (never blindly Enter on a random ListItem!)
        cur2_meta = cur_rec2.get("uia_meta") or {}
        if cur_rec2.get("uia_id") != expected_rec.get("uia_id") and not (
            isinstance(cur2_meta, dict) and (cur2_meta.get("editable") or cur2_meta.get("control_type") in ("ControlType.Edit", "ControlType.ComboBox", "ControlType.Document"))
        ):
            return ToolResult(
                False,
                "typed_not_submitted",
                verified=False,
                side_effect=True,
                outcome_unknown=False,
                data={"typed": True, "submitted": False, "reason": "focus_on_non_editable_popup", "recipient_before": expected_rec, "recipient_after": cur_rec2, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "before_enter"},
                error="输入后焦点落在非编辑弹窗控件上，已保留输入且取消盲回车",
            )
        e_res = _h_hotkey({"combo": "enter", "_expected_recipient": cur_rec2}, token)
        atomic_actions.append("press_key")
        return ToolResult(
            e_res.ok,
            "typed_and_submitted" if e_res.ok else ("typed_not_submitted" if e_res.status == "focus_changed" else e_res.status),
            verified=bool(e_res.ok and e_res.verified),
            side_effect=True,
            outcome_unknown=bool(e_res.outcome_unknown),
            data={**t_res.data, "typed": True, "submitted": bool(e_res.ok), "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions)},
            error=e_res.error,
        )

    def _h_click_and_type(args: Dict[str, Any], token: Any) -> ToolResult:
        x, y = int(args["x"]), int(args["y"])
        text = str(args["text"])
        as_draft = bool(args.get("as_draft", False))
        submit = bool(args.get("submit", False)) and not as_draft
        clear_first = bool(args.get("clear_first", False))
        lbl = str(args.get("label") or "")

        # Step 1: Validate freshness BEFORE clicking
        nack_res = _check_stale_coord(args, target_x=x, target_y=y)
        if nack_res is not None:
            return nack_res
        if visual_mouse is None:
            return ToolResult(False, "unsupported", error="当前未启用视觉鼠标模式，无法执行 click_and_type")

        atomic_actions: List[str] = []
        # Step 2: Click target
        c_res = _run_visual_click_xy(x, y, button="left", double=False, label=lbl, token=token)
        atomic_actions.append("click_at")
        if not c_res.ok:
            return ToolResult(
                False,
                c_res.status,
                verified=False,
                side_effect=True,
                data={**c_res.data, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "click_at"},
                error=c_res.error,
            )

        clicked_hwnd = int((c_res.data or {}).get("hwnd") or 0)
        check(token)
        # Bounded post-click focus convergence polling (60ms..260ms): allows Chromium/SPA inputs
        # to finish mounting their internal Edit or redirecting NTP fakebox -> Omnibox before locking!
        token.wait(0.06)
        check(token)
        clicked_rec = _capture_input_recipient(uia)
        conv_deadline = time.perf_counter() + 0.20
        prev_uid = str(clicked_rec.get("uia_id") or "")
        cur_fg_init = int(clicked_rec.get("fg_hwnd") or 0)
        # Only poll for post-click focus convergence when STILL in the clicked window AND UIA focus hasn't settled yet!
        should_poll_conv = (
            (not clicked_hwnd or not cur_fg_init or cur_fg_init == clicked_hwnd)
            and (bool(prev_uid) or independent_pointer)
        )
        while should_poll_conv and time.perf_counter() < conv_deadline:
            cm_meta = clicked_rec.get("uia_meta") or {}
            cur_fg_loop = int(clicked_rec.get("fg_hwnd") or 0)
            if clicked_hwnd and cur_fg_loop and cur_fg_loop != clicked_hwnd:
                break
            is_settled_edit = (
                bool(prev_uid)
                and (not clicked_hwnd or cur_fg_loop == clicked_hwnd)
                and isinstance(cm_meta, dict)
                and not cm_meta.get("is_password")
                and (cm_meta.get("editable") or cm_meta.get("control_type") in ("ControlType.Edit", "ControlType.ComboBox"))
            )
            if is_settled_edit:
                break
            token.wait(0.035)
            check(token)
            nxt_rec = _capture_input_recipient(uia)
            nxt_uid = str(nxt_rec.get("uia_id") or "")
            clicked_rec = nxt_rec
            if nxt_uid and nxt_uid == prev_uid and (not clicked_hwnd or int(nxt_rec.get("fg_hwnd") or 0) == clicked_hwnd):
                break
            if not nxt_uid and not prev_uid:
                break
            prev_uid = nxt_uid

        now_fg = int(clicked_rec.get("fg_hwnd") or 0)
        if independent_pointer:
            # A posted click can be ignored. Do not type into the previously focused field.
            meta = clicked_rec.get("uia_meta") or {}
            rect = meta.get("bounds")
            in_clicked_box = (
                isinstance(rect, (tuple, list)) and len(rect) == 4
                and rect[0] - 12 <= x <= rect[2] + 12 and rect[1] - 12 <= y <= rect[3] + 12
            )
            # Also allow verified same-window top search/address bar convergence after clicking a browser search entry
            is_same_win_top_searchbar = (
                not in_clicked_box
                and clicked_hwnd > 0
                and clicked_hwnd == now_fg
                and isinstance(rect, (tuple, list)) and len(rect) == 4
                and meta.get("control_type") in ("ControlType.Edit", "ControlType.ComboBox")
                and (rect[2] - rect[0]) >= 180
                and (rect[3] - rect[1]) <= 90
                and rect[1] <= 240
                and meta.get("editable")
                and str(meta.get("class_name") or "").lower().find("omnibox") >= 0
            )
            if not (clicked_hwnd and clicked_hwnd == now_fg and clicked_rec.get("uia_id")
                    and (in_clicked_box or is_same_win_top_searchbar)
                    and not meta.get("is_password")
                    and (meta.get("editable") or meta.get("control_type") in (
                        "ControlType.Edit", "ControlType.ComboBox", "ControlType.Group", "ControlType.Pane", "ControlType.Document"))):
                return ToolResult(False, "recipient_unverifiable", verified=False, side_effect=True,
                                  data={"typed": False, "submitted": False, "stage": "after_post"},
                                  error="目标窗口未确认点击位置的输入框，已停止输入")
        if clicked_hwnd and now_fg and now_fg != clicked_hwnd:
            return ToolResult(
                False,
                "focus_changed",
                verified=False,
                side_effect=True,
                data={"clicked_hwnd": clicked_hwnd, "current_fg_hwnd": now_fg, "atomic_actions": atomic_actions, "atomic_actions_count": len(atomic_actions), "stage": "after_click"},
                error="点击后前台窗口发生变化，已停止输入与提交",
            )

        # Step 3: Optionally select all, then type, then optionally submit — strictly locked to clicked_rec!
        sub_res = _h_type_and_enter({
            "text": text,
            "submit": submit,
            "clear_first": clear_first,
            "as_draft": as_draft,
            "_expected_recipient": clicked_rec,
            "_target_xy": [x, y],
        }, token)
        all_actions = atomic_actions + list((sub_res.data or {}).get("atomic_actions") or [])
        final_status = (
            "clicked_typed_submitted"
            if (sub_res.ok and sub_res.data.get("submitted"))
            else ("clicked_draft_typed" if (sub_res.ok and as_draft) else ("clicked_and_typed" if sub_res.ok else sub_res.status))
        )
        return ToolResult(
            sub_res.ok,
            final_status,
            verified=bool(sub_res.ok and sub_res.verified),
            side_effect=True,
            outcome_unknown=sub_res.outcome_unknown,
            data={
                "xy": [x, y],
                "hwnd": clicked_hwnd,
                "delivery": str((sub_res.data or {}).get("delivery") or ""),
                "typed": bool((sub_res.data or {}).get("typed", False)),
                "submitted": bool((sub_res.data or {}).get("submitted", False)),
                "wrong_target_chars": (sub_res.data or {}).get("wrong_target_chars"),
                "as_draft": as_draft,
                "recipient": clicked_rec,
                "atomic_actions": all_actions,
                "atomic_actions_count": len(all_actions),
            },
            error=sub_res.error,
        )

    reg.register(ToolSpec(
        "click_and_type",
        "Safely click an input/search box at [x, y], verify target focus, and type literal text in one step (submit defaults to false; only set submit=true when user explicitly intends to search/submit, NEVER for chat drafts). Aborts immediately on window switch, yield, or cancel.",
        {
            "type": "object",
            "required": ["text"],
            "properties": {
                **point_properties,
                "text": {"type": "string"},
                "submit": {"type": "boolean"},
                "clear_first": {"type": "boolean"},
                "as_draft": {"type": "boolean"},
            },
        },
        _h_click_and_type,
        side_effect=True,
        progress_label="正在点击并输入",
    ))
    reg.register(ToolSpec(
        "type_and_enter",
        "Type literal text into the currently focused input box and optionally press Enter (submit defaults to false; NEVER set submit=true for chat drafts). Verifies foreground window before pressing Enter.",
        {
            "type": "object",
            "required": ["text"],
            "properties": {
                "text": {"type": "string"},
                "submit": {"type": "boolean"},
                "clear_first": {"type": "boolean"},
                "as_draft": {"type": "boolean"},
            },
        },
        _h_type_and_enter,
        side_effect=True,
        progress_label="正在输入并提交",
    ))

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

    reg.register(ToolSpec("reply_user", "Finish the turn with a concise Chinese reply, ask for clarification, or present a draft message.", {"type": "object", "required": ["message"], "properties": {"message": {"type": "string"}, "draft": {"type": "string"}, "outcome": {"type": "string", "enum": ["completed", "partial", "failed"], "description": "For actions, partial or failed if any requested step remains unfinished."}}}, _h_reply_user))
    return reg
