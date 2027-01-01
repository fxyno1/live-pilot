"""
Independent target-directed mouse input backends for Live Pilot v0.3.

Design guarantees:
- ZERO `SendInput`, ZERO `SetCursorPos`, ZERO `mouse_event`, ZERO `SetForegroundWindow`,
  ZERO cursor hiding, ZERO global desktop mouse injection.
- Two target-directed pathways:
  1. `DirectWindowMessageDriver`: zero-config Win32 `PostMessageW` directed at the
     verified deepest child HWND (verified process and root ancestor) under the target client point.
     Works without touching the user's system cursor or stealing focus for Win32/custom
     controls that accept queued client messages. Never treats "posted" as "succeeded".
  2. `IsolatedBrowserCdpBackend`: loopback-only CDP `Input.dispatchMouseEvent` adapter
     strictly for explicitly registered, isolated browser sessions (own temp profile,
     never scans ports, never attaches to or opens debugging ports on user's browser).
     Supports DOM buttons, owner-drawn `<canvas>` icons, and wheel scrolling with
     identity/viewport verification and post-action signature checks.
- On partial delivery (e.g. down sent without up), immediately marks `partial=True`
  so caller freezes the task, attempts a single matching up release, and NEVER retries.
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_RBUTTONDBLCLK = 0x0206
WM_MOUSEWHEEL = 0x020A

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004
GA_ROOT = 2

ERROR_ACCESS_DENIED = 5
ERROR_INVALID_WINDOW_HANDLE = 1400


def _makelparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _make_wheel_wparam(delta: int, keys: int = 0) -> int:
    return ((int(delta) & 0xFFFF) << 16) | (int(keys) & 0xFFFF)


def _get_last_error() -> int:
    if _kernel32 is None:
        return 0
    try:
        return int(_kernel32.GetLastError())
    except Exception:
        return 0


def _window_class_name(hwnd: int) -> str:
    if _user32 is None or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(ctypes.wintypes.HWND(int(hwnd)), buf, len(buf))
    return buf.value


def _window_pid(hwnd: int) -> int:
    if _user32 is None or not hwnd:
        return 0
    pid = ctypes.wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(ctypes.wintypes.HWND(int(hwnd)), ctypes.byref(pid))
    return int(pid.value)


def _root_ancestor(hwnd: int) -> int:
    if _user32 is None or not hwnd:
        return 0
    _user32.GetAncestor.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.UINT]
    _user32.GetAncestor.restype = ctypes.wintypes.HWND
    return int(_user32.GetAncestor(ctypes.wintypes.HWND(int(hwnd)), GA_ROOT) or hwnd)


def _packaged_process(pid: int) -> bool:
    """Verify a Windows package identity without trusting the window caption."""
    w = ctypes.wintypes
    api = ctypes.WinDLL("kernel32")
    api.OpenProcess.restype = w.HANDLE
    handle = w.HANDLE(api.OpenProcess(0x1000, False, pid))
    if not handle:
        return False
    try:
        buf = ctypes.create_unicode_buffer(256)
        size = w.DWORD(len(buf))
        return api.GetPackageFamilyName(handle, ctypes.byref(size), buf) == 0 and bool(buf.value)
    finally:
        api.CloseHandle(handle)


def _verified_frame_content(root: int, pid: int, child: int, child_pid: int) -> bool:
    """Only accept a direct packaged CoreWindow hosted by Windows' actual frame host."""
    if not child_pid or _window_class_name(root) != "ApplicationFrameWindow":
        return False
    if _window_class_name(child) != "Windows.UI.Core.CoreWindow":
        return False
    try:
        import os
        from pathlib import Path
        from .app_handoff import get_process_image_info
        from .app_index import get_process_integrity_level

        w = ctypes.wintypes
        parent = ctypes.WinDLL("user32").GetParent
        parent.restype = w.HWND
        if parent(w.HWND(child)) != root or not _user32.IsChild(w.HWND(root), w.HWND(child)):
            return False
        system = ctypes.create_unicode_buffer(512)
        if not 0 < _kernel32.GetSystemDirectoryW(system, len(system)) < len(system):
            return False
        if Path(get_process_image_info(pid)[1]) != Path(system.value) / "ApplicationFrameHost.exe":
            return False
        level = get_process_integrity_level(child_pid)
        ours = get_process_integrity_level(os.getpid())
        return (level is not None and ours is not None and level <= ours
                and _packaged_process(child_pid) and _root_ancestor(child) == root
                and _window_pid(root) == pid and _window_pid(child) == child_pid)
    except (AttributeError, OSError, ValueError):
        return False


def _screen_to_client(hwnd: int, sx: int, sy: int) -> Optional[Tuple[int, int]]:
    if _user32 is None or not hwnd:
        return None
    pt = ctypes.wintypes.POINT(int(sx), int(sy))
    if not _user32.ScreenToClient(ctypes.wintypes.HWND(int(hwnd)), ctypes.byref(pt)):
        return None
    return int(pt.x), int(pt.y)


def _post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> Tuple[bool, int]:
    if _user32 is None or not hwnd:
        return False, ERROR_INVALID_WINDOW_HANDLE
    _user32.PostMessageW.argtypes = [
        ctypes.wintypes.HWND,
        ctypes.wintypes.UINT,
        ctypes.wintypes.WPARAM,
        ctypes.wintypes.LPARAM,
    ]
    _user32.PostMessageW.restype = ctypes.wintypes.BOOL
    if _kernel32 is not None:
        try:
            _kernel32.SetLastError(0)
        except Exception:
            pass
    ok = bool(_user32.PostMessageW(ctypes.wintypes.HWND(int(hwnd)), int(msg), int(wparam) & 0xFFFFFFFFFFFFFFFF, int(lparam) & 0xFFFFFFFFFFFFFFFF))
    return ok, (0 if ok else _get_last_error())


@dataclass(frozen=True)
class ResolvedChildTarget:
    ok: bool
    root_hwnd: int
    child_hwnd: int
    child_pid: int
    child_class: str
    local_xy: Tuple[int, int]
    screen_xy: Tuple[int, int]
    reason: str = ""


@dataclass(frozen=True)
class DeliveryReceipt:
    delivery: str  # "post_message" | "isolated_cdp"
    ok: bool       # True ONLY means message/event was posted/dispatched, NOT verified effective!
    posted: bool
    partial: bool
    verified: bool  # Always False from driver itself; caller must verify state/frame change!
    target_hwnd: int
    child_hwnd: int
    child_class: str
    local_xy: Tuple[int, int]
    error_code: int = 0
    reason: str = ""


class DirectWindowMessageDriver:
    """
    Zero-config direct Win32 queued window message dispatcher.
    Resolves a same-process child or verified Windows-hosted content beneath `screen_xy` and posts
    `WM_MOUSEMOVE` / `WM_LBUTTONDOWN` / `WM_LBUTTONUP` / `WM_MOUSEWHEEL` directly to it.
    NEVER moves or clicks the system mouse cursor, NEVER activates/focuses the window.
    """

    def resolve_child_target(
        self,
        target_hwnd: int,
        target_pid: int,
        screen_xy: Tuple[int, int],
    ) -> ResolvedChildTarget:
        root = int(target_hwnd)
        sx, sy = int(screen_xy[0]), int(screen_xy[1])
        if _user32 is None or not root or not _user32.IsWindow(ctypes.wintypes.HWND(root)):
            return ResolvedChildTarget(False, root, 0, 0, "", (0, 0), (sx, sy), "window_invalid")
        if _user32.IsIconic(ctypes.wintypes.HWND(root)):
            return ResolvedChildTarget(False, root, 0, 0, "", (0, 0), (sx, sy), "window_minimized")
        if _window_pid(root) != int(target_pid):
            return ResolvedChildTarget(False, root, 0, _window_pid(root), "", (0, 0), (sx, sy), "root_pid_mismatch")

        _user32.ChildWindowFromPointEx.argtypes = [
            ctypes.wintypes.HWND,
            ctypes.wintypes.POINT,
            ctypes.wintypes.UINT,
        ]
        _user32.ChildWindowFromPointEx.restype = ctypes.wintypes.HWND

        cur = root
        content_pid = int(target_pid)
        visited = {root}
        for _ in range(16):
            lpt = _screen_to_client(cur, sx, sy)
            if lpt is None:
                return ResolvedChildTarget(False, root, cur, _window_pid(cur), _window_class_name(cur), (0, 0), (sx, sy), "screen_to_client_failed")
            hit = _user32.ChildWindowFromPointEx(
                ctypes.wintypes.HWND(cur),
                ctypes.wintypes.POINT(lpt[0], lpt[1]),
                CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT,
            )
            nxt = int(hit or 0)
            if not nxt or nxt == cur or nxt in visited:
                break
            next_pid = _window_pid(nxt)
            if (cur == root and next_pid != content_pid and
                    _verified_frame_content(root, content_pid, nxt, next_pid)):
                content_pid = next_pid
            if not next_pid or next_pid != content_pid or _root_ancestor(nxt) != root:
                return ResolvedChildTarget(
                    False, root, nxt, _window_pid(nxt), _window_class_name(nxt), lpt, (sx, sy), "child_identity_mismatch"
                )
            visited.add(nxt)
            cur = nxt

        final_local = _screen_to_client(cur, sx, sy)
        if final_local is None:
            return ResolvedChildTarget(False, root, cur, _window_pid(cur), _window_class_name(cur), (0, 0), (sx, sy), "screen_to_client_failed")
        if (_window_pid(cur) != content_pid or _window_pid(root) != int(target_pid)
                or _root_ancestor(cur) != root):
            return ResolvedChildTarget(False, root, cur, 0, "", final_local, (sx, sy), "target_changed")
        return ResolvedChildTarget(
            True,
            root,
            cur,
            content_pid,
            _window_class_name(cur),
            final_local,
            (sx, sy),
            "",
        )

    def _err_reason(self, prefix: str, code: int) -> str:
        if code == ERROR_ACCESS_DENIED:
            return f"{prefix}:access_denied_uipi"
        if code == ERROR_INVALID_WINDOW_HANDLE:
            return f"{prefix}:invalid_window_handle"
        return f"{prefix}:err_{code}"

    def post_click_sequence(
        self,
        resolved: ResolvedChildTarget,
        *,
        button: str = "left",
        clicks: int = 1,
        pre_check: Optional[Callable[[], Tuple[bool, str]]] = None,
    ) -> DeliveryReceipt:
        if not resolved.ok or not resolved.child_hwnd:
            return DeliveryReceipt(
                "post_message", False, False, False, False,
                resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy,
                0, f"not_sent:{resolved.reason or 'child_unresolved'}",
            )
        if button not in ("left", "right") or clicks not in (1, 2):
            return DeliveryReceipt(
                "post_message", False, False, False, False,
                resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy,
                0, f"not_sent:unsupported_click:{button}x{clicks}",
            )
        ch = resolved.child_hwnd
        lx, ly = resolved.local_xy
        lp = _makelparam(lx, ly)
        if button == "right":
            dn_msg, dbl_msg, up_msg, mk = WM_RBUTTONDOWN, WM_RBUTTONDBLCLK, WM_RBUTTONUP, MK_RBUTTON
            dn_lbl, dbl_lbl, up_lbl = "wm_rbuttondown", "wm_rbuttondblclk", "wm_rbuttonup"
        else:
            dn_msg, dbl_msg, up_msg, mk = WM_LBUTTONDOWN, WM_LBUTTONDBLCLK, WM_LBUTTONUP, MK_LBUTTON
            dn_lbl, dbl_lbl, up_lbl = "wm_lbuttondown", "wm_lbuttondblclk", "wm_lbuttonup"

        # Hover notification helps owner-drawn/custom controls update hit-test without moving system cursor.
        ok_mv, err_mv = _post_message(ch, WM_MOUSEMOVE, 0, lp)
        if not ok_mv:
            return DeliveryReceipt(
                "post_message", False, False, False, False,
                resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                err_mv, self._err_reason("not_sent:wm_mousemove", err_mv),
            )

        if pre_check is not None:
            ok_pre, why_pre = pre_check()
            if not ok_pre:
                return DeliveryReceipt(
                    "post_message", False, False, False, False,
                    resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                    0, why_pre or "not_sent:precheck_failed",
                )

        ok_dn, err_dn = _post_message(ch, dn_msg, mk, lp)
        if not ok_dn:
            return DeliveryReceipt(
                "post_message", False, False, False, False,
                resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                err_dn, self._err_reason(f"not_sent:{dn_lbl}", err_dn),
            )

        if pre_check is not None:
            ok_mid, why_mid = pre_check()
            if not ok_mid:
                _post_message(ch, up_msg, 0, lp)
                return DeliveryReceipt(
                    "post_message", False, True, True, False,
                    resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                    0, f"partial_post_message:aborted_after_down:{why_mid}",
                )

        ok_up, err_up = _post_message(ch, up_msg, 0, lp)
        if not ok_up:
            return DeliveryReceipt(
                "post_message", False, True, True, False,
                resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                err_up, self._err_reason(f"partial_post_message:{up_lbl}", err_up),
            )

        if clicks == 2:
            time.sleep(0.02)
            if pre_check is not None:
                ok_pre2, why_pre2 = pre_check()
                if not ok_pre2:
                    return DeliveryReceipt(
                        "post_message", False, True, True, False,
                        resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                        0, f"partial_post_message:aborted_before_dblclk:{why_pre2}",
                    )
            ok_dn2, err_dn2 = _post_message(ch, dbl_msg, mk, lp)
            if not ok_dn2:
                return DeliveryReceipt(
                    "post_message", False, True, True, False,
                    resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                    err_dn2, self._err_reason(f"partial_post_message:{dbl_lbl}", err_dn2),
                )
            if pre_check is not None:
                ok_mid2, why_mid2 = pre_check()
                if not ok_mid2:
                    _post_message(ch, up_msg, 0, lp)
                    return DeliveryReceipt(
                        "post_message", False, True, True, False,
                        resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                        0, f"partial_post_message:aborted_after_dblclk:{why_mid2}",
                    )
            ok_up2, err_up2 = _post_message(ch, up_msg, 0, lp)
            if not ok_up2:
                return DeliveryReceipt(
                    "post_message", False, True, True, False,
                    resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
                    err_up2, self._err_reason(f"partial_post_message:{up_lbl}_2", err_up2),
                )

        return DeliveryReceipt(
            "post_message", True, True, False, False,
            resolved.root_hwnd, ch, resolved.child_class, (lx, ly),
            0, "posted_unverified:post_message",
        )

    def release_held_mouse(self, child_hwnd: int, local_xy: Tuple[int, int], *, button: str = "left") -> bool:
        if not child_hwnd:
            return False
        up_msg = WM_RBUTTONUP if button == "right" else WM_LBUTTONUP
        ok, _ = _post_message(int(child_hwnd), up_msg, 0, _makelparam(local_xy[0], local_xy[1]))
        return ok

    def post_wheel(
        self,
        resolved: ResolvedChildTarget,
        delta: int,
        *,
        pre_check: Optional[Callable[[], Tuple[bool, str]]] = None,
    ) -> DeliveryReceipt:
        if not resolved.ok or not resolved.child_hwnd:
            return DeliveryReceipt(
                "post_message", False, False, False, False,
                resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy,
                0, f"not_sent:{resolved.reason or 'child_unresolved'}",
            )
        if pre_check is not None:
            ok_pre, why_pre = pre_check()
            if not ok_pre:
                return DeliveryReceipt(
                    "post_message", False, False, False, False,
                    resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy,
                    0, why_pre or "not_sent:precheck_failed",
                )
        # Per Win32 spec, WM_MOUSEWHEEL lParam carries SCREEN coordinates.
        sx, sy = resolved.screen_xy
        ok, err = _post_message(resolved.child_hwnd, WM_MOUSEWHEEL, _make_wheel_wparam(delta), _makelparam(sx, sy))
        if not ok:
            return DeliveryReceipt(
                "post_message", False, False, False, False,
                resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy,
                err, self._err_reason("not_sent:wm_mousewheel", err),
            )
        return DeliveryReceipt(
            "post_message", True, True, False, False,
            resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy,
            0, "posted_unverified:post_message",
        )


class IsolatedBrowserCdpBackend:
    """
    Loopback-only CDP client strictly for an explicitly provided isolated browser session.

    Security invariants:
    - Refuses any non-loopback WebSocket URL (only `127.0.0.1`, `::1`, `localhost`).
    - Never scans ports, never queries/attaches to user's browser, never launches browsers.
    - Verifies `location.href` prefix & viewport size before dispatching input events.
    - Dispatches `Input.dispatchMouseEvent` directly into the page (works on owner-drawn
      `<canvas>` controls and DOM buttons) with ZERO OS mouse movement or focus steal.
    """

    def __init__(
        self,
        ws_url: str,
        *,
        expected_url_prefix: str = "",
        timeout_s: float = 4.0,
    ) -> None:
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws" or (parsed.hostname or "").lower() not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError(f"仅允许绑定本机 loopback 隔离会话 ws:// URL，拒绝：{ws_url}")
        if not expected_url_prefix:
            raise ValueError("隔离网页会话必须指定 expected_url_prefix 以复验目标身份")
        self.ws_url = ws_url
        self.expected_url_prefix = expected_url_prefix
        self.timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._msg_id = 0
        self._bound_viewport: Optional[Tuple[int, int]] = None

    def _next_id(self) -> int:
        with self._lock:
            self._msg_id += 1
            return self._msg_id

    async def _call_seq(self, commands: list[Tuple[str, Dict[str, Any]]]) -> list[Dict[str, Any]]:
        import websockets  # Optional lazy import; already installed in project venv

        results: list[Dict[str, Any]] = []
        async with websockets.connect(self.ws_url, open_timeout=self.timeout_s, close_timeout=1.5, max_size=8 * 1024 * 1024) as ws:
            for method, params in commands:
                mid = self._next_id()
                await ws.send(json.dumps({"id": mid, "method": method, "params": params}))
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=self.timeout_s)
                    msg = json.loads(raw)
                    if msg.get("id") == mid:
                        if "error" in msg:
                            raise RuntimeError(f"cdp_error:{method}:{msg['error']}")
                        results.append(msg.get("result") or {})
                        break
        return results

    def _run_seq(self, commands: list[Tuple[str, Dict[str, Any]]]) -> list[Dict[str, Any]]:
        return asyncio.run(self._call_seq(commands))

    def _eval_js(self, expr: str) -> Any:
        res = self._run_seq([
            ("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": False})
        ])
        return ((res[0].get("result") or {}).get("value")) if res else None

    def inspect_state(self) -> Dict[str, Any]:
        info = self._eval_js(
            "(() => ({href: location.href, w: innerWidth, h: innerHeight, scrollY: window.scrollY, "
            "dpr: devicePixelRatio || 1, text: (document.body ? document.body.innerText : '').slice(0, 4000)}))()"
        )
        if not isinstance(info, dict):
            return {"ok": False, "reason": "cdp_state_unavailable"}
        text = str(info.get("text") or "")
        return {
            "ok": True,
            "href": str(info.get("href") or ""),
            "viewport": (int(info.get("w") or 0), int(info.get("h") or 0)),
            "dpr": float(info.get("dpr") or 1.0),
            "scroll_y": float(info.get("scrollY") or 0.0),
            "text_hash": hashlib.sha256(text.encode("utf-8", errors="ignore")).hexdigest()[:16],
        }

    def capture_signature(self) -> str:
        """Read-only signature combining DOM text hash, scrollY, and screenshot hash."""
        try:
            res = self._run_seq([
                ("Runtime.evaluate", {
                    "expression": "(() => ({href: location.href, y: window.scrollY, t: (document.body ? document.body.innerText : '').slice(0, 4000)}))()",
                    "returnByValue": True,
                }),
                ("Page.captureScreenshot", {"format": "png"}),
            ])
            meta = (res[0].get("result") or {}).get("value") or {}
            img_b64 = str(res[1].get("data") or "")
            raw = json.dumps(meta, sort_keys=True, ensure_ascii=False) + "|" + hashlib.sha256(img_b64.encode("ascii")).hexdigest()
            return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
        except Exception:
            st = self.inspect_state()
            if not st.get("ok"):
                return ""
            return f"{st.get('text_hash')}|{st.get('scroll_y')}"

    def verify_identity(self) -> Tuple[bool, Dict[str, Any], str]:
        try:
            st = self.inspect_state()
        except Exception as exc:
            return False, {}, f"not_sent:cdp_connect_failed:{exc}"
        if not st.get("ok"):
            return False, st, "not_sent:cdp_state_unavailable"
        href = st["href"]
        if not href.startswith(self.expected_url_prefix):
            return False, st, "not_sent:cdp_origin_mismatch"
        vp = st["viewport"]
        if vp[0] <= 0 or vp[1] <= 0:
            return False, st, "not_sent:cdp_viewport_invalid"
        if self._bound_viewport is not None and vp != self._bound_viewport:
            return False, st, "not_sent:cdp_viewport_changed"
        self._bound_viewport = vp
        return True, st, ""

    def screen_to_css(
        self,
        screen_xy: Tuple[int, int],
        client_rect_screen: Tuple[int, int, int, int],
        *,
        state: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, Tuple[float, float], str]:
        """Map physical desktop coordinates inside a browser client rect to CSS viewport coordinates."""
        st = state
        if st is None:
            ok_id, st, err_id = self.verify_identity()
            if not ok_id:
                return False, (0.0, 0.0), err_id
        vp = st.get("viewport") or (0, 0)
        vw, vh = int(vp[0] or 0), int(vp[1] or 0)
        dpr = max(0.25, float(st.get("dpr") or 1.0))
        cl, ct, cr, cb = client_rect_screen
        cw, ch = cr - cl, cb - ct
        if vw <= 0 or vh <= 0 or cw <= 0 or ch <= 0:
            return False, (0.0, 0.0), "not_sent:cdp_viewport_invalid"
        vp_phys_w = vw * dpr
        vp_phys_h = vh * dpr
        # Headless or exact-matched viewport has zero chrome offset; visible Chromium places tabs/toolbar above content.
        if abs(cw - vw) <= 2 and abs(ch - vh) <= 2 and abs(dpr - 1.0) < 0.01:
            css_x = float(screen_xy[0] - cl)
            css_y = float(screen_xy[1] - ct)
        else:
            left_off = max(0.0, (cw - vp_phys_w) / 2.0)
            top_off = max(0.0, ch - vp_phys_h)
            css_x = (float(screen_xy[0] - cl) - left_off) / dpr
            css_y = (float(screen_xy[1] - ct) - top_off) / dpr
        if not (0.0 <= css_x < float(vw) and 0.0 <= css_y < float(vh)):
            return False, (css_x, css_y), "not_sent:cdp_point_out_of_viewport"
        return True, (css_x, css_y), ""

    def dispatch_click(
        self,
        target_hwnd: int,
        css_x: float,
        css_y: float,
        *,
        button: str = "left",
        clicks: int = 1,
        pre_check: Optional[Callable[[], Tuple[bool, str]]] = None,
    ) -> DeliveryReceipt:
        import websockets

        lx, ly = int(round(css_x)), int(round(css_y))
        if button not in ("left", "right") or clicks not in (1, 2):
            return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, f"not_sent:unsupported_click:{button}x{clicks}")
        ok_id, st, err_id = self.verify_identity()
        if not ok_id:
            return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, err_id)
        vp = st["viewport"]
        if not (0 <= css_x < vp[0] and 0 <= css_y < vp[1]):
            return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, "not_sent:cdp_point_out_of_viewport")

        if pre_check is not None:
            ok_pre, why_pre = pre_check()
            if not ok_pre:
                return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, why_pre or "not_sent:precheck_failed")

        async def _send_click() -> DeliveryReceipt:
            pressed = False
            any_sent = False
            try:
                async with websockets.connect(self.ws_url, open_timeout=self.timeout_s, close_timeout=1.5) as ws:
                    async def _cmd(method: str, params: Dict[str, Any]) -> None:
                        mid = self._next_id()
                        await ws.send(json.dumps({"id": mid, "method": method, "params": params}))
                        while True:
                            raw = await asyncio.wait_for(ws.recv(), timeout=self.timeout_s)
                            msg = json.loads(raw)
                            if msg.get("id") == mid:
                                if "error" in msg:
                                    raise RuntimeError(f"cdp_error:{method}:{msg['error']}")
                                return

                    await _cmd("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": css_x, "y": css_y})
                    for click_idx in range(1, clicks + 1):
                        if pre_check is not None:
                            ok_p, why_p = pre_check()
                            if not ok_p:
                                if any_sent:
                                    return DeliveryReceipt("isolated_cdp", False, True, True, False, target_hwnd, 0, "CDP", (lx, ly), 0, f"partial_cdp_click:aborted_before_click_{click_idx}:{why_p}")
                                return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, why_p or "not_sent:precheck_failed")
                        await _cmd("Input.dispatchMouseEvent", {"type": "mousePressed", "x": css_x, "y": css_y, "button": button, "clickCount": click_idx})
                        pressed = True
                        any_sent = True
                        await _cmd("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": css_x, "y": css_y, "button": button, "clickCount": click_idx})
                        pressed = False
                    return DeliveryReceipt("isolated_cdp", True, True, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, "posted_unverified:isolated_cdp")
            except Exception as exc:
                if pressed or any_sent:
                    if pressed:
                        try:
                            self.release_held_mouse(css_x, css_y, button=button)
                        except Exception:
                            pass
                    return DeliveryReceipt("isolated_cdp", False, True, True, False, target_hwnd, 0, "CDP", (lx, ly), 0, f"partial_cdp_click:{exc}")
                return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, f"not_sent:cdp_click_failed:{exc}")

        return asyncio.run(_send_click())

    def release_held_mouse(self, css_x: float = 0.0, css_y: float = 0.0, *, button: str = "left") -> bool:
        try:
            self._run_seq([
                ("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": css_x, "y": css_y, "button": button, "clickCount": 1})
            ])
            return True
        except Exception:
            return False

    def dispatch_wheel(
        self,
        target_hwnd: int,
        css_x: float,
        css_y: float,
        delta_y: float,
        *,
        pre_check: Optional[Callable[[], Tuple[bool, str]]] = None,
    ) -> DeliveryReceipt:
        lx, ly = int(round(css_x)), int(round(css_y))
        ok_id, st, err_id = self.verify_identity()
        if not ok_id:
            return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, err_id)
        vp = st["viewport"]
        if not (0 <= css_x < vp[0] and 0 <= css_y < vp[1]):
            return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, "not_sent:cdp_point_out_of_viewport")
        if pre_check is not None:
            ok_pre, why_pre = pre_check()
            if not ok_pre:
                return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, why_pre or "not_sent:precheck_failed")
        try:
            self._run_seq([
                ("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": css_x, "y": css_y, "deltaX": 0, "deltaY": float(delta_y)})
            ])
            return DeliveryReceipt("isolated_cdp", True, True, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, "posted_unverified:isolated_cdp")
        except Exception as exc:
            return DeliveryReceipt("isolated_cdp", False, False, False, False, target_hwnd, 0, "CDP", (lx, ly), 0, f"not_sent:cdp_wheel_failed:{exc}")
