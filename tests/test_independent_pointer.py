"""Offline, isolated regression tests proving Live Pilot v0.3 never moves/clicks/scrolls the OS mouse."""

from __future__ import annotations

import ast
import ctypes
import ctypes.wintypes
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from live_pilot.assistant_local import Action, Cancelled, Gate
from live_pilot.assistant_windows import Target
from live_pilot.independent_input import (
    DeliveryReceipt,
    DirectWindowMessageDriver,
    IsolatedBrowserCdpBackend,
    ResolvedChildTarget,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_MOUSEMOVE,
    WM_MOUSEWHEEL,
)
from live_pilot.input_monitor import PhysicalInputMonitor, PointerStateTracker
from live_pilot.task_controller import (
    ObservedFrame,
    UnifiedInputSubmitter,
    UnifiedTaskController,
    Win32RawInputDriver,
    _INPUT,
)


class _FakeKbdOnlyDriver:
    def __init__(self):
        self.calls = []
        self.fg = 100
        self.focus = 0
        self.alive = True
        self.visible = True
        self.iconic = False
        self.pid = 42
        self.rect = (100, 100, 900, 700)
        self.dpi = 144
        self.occluded = False

    def send_inputs(self, inputs):
        self.calls.append(list(inputs))
        return len(inputs), len(inputs)

    def get_foreground_hwnd(self): return self.fg
    def get_window_focus_hwnd(self, hwnd): return self.focus
    def is_window(self, hwnd): return self.alive
    def is_window_visible(self, hwnd): return self.visible
    def is_iconic(self, hwnd): return self.iconic
    def get_window_pid(self, hwnd): return self.pid
    def get_client_rect_screen(self, hwnd): return self.rect
    def get_window_dpi(self, hwnd): return self.dpi
    def check_occlusion(self, hwnd, rect, pt, csize): return (self.occluded, "foreign" if self.occluded else "")


class _FakeDirectDriver:
    def __init__(self, *, ok=True, partial=False, reason="posted_unverified:post_message", resolve_ok=True):
        self.ok = ok
        self.partial = partial
        self.reason = reason
        self.resolve_ok = resolve_ok
        self.click_calls = []
        self.wheel_calls = []
        self.release_calls = []

    def resolve_child_target(self, target_hwnd, target_pid, screen_xy):
        if not self.resolve_ok:
            return ResolvedChildTarget(False, target_hwnd, 0, 0, "", (0, 0), screen_xy, "child_identity_mismatch")
        return ResolvedChildTarget(
            True, target_hwnd, target_hwnd + 10, target_pid, "CustomChild",
            (screen_xy[0] - 100, screen_xy[1] - 100), screen_xy, "",
        )

    def post_click_sequence(self, resolved, *, pre_check=None):
        if not resolved.ok or not resolved.child_hwnd:
            return DeliveryReceipt("post_message", False, False, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, f"not_sent:{resolved.reason or 'child_unresolved'}")
        if pre_check is not None:
            ok_pre, why = pre_check()
            if not ok_pre:
                return DeliveryReceipt("post_message", False, False, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, why)
        self.click_calls.append(resolved)
        if not self.ok:
            return DeliveryReceipt("post_message", False, self.partial, self.partial, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 5, self.reason)
        return DeliveryReceipt("post_message", True, True, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, self.reason)

    def post_wheel(self, resolved, delta):
        if not resolved.ok or not resolved.child_hwnd:
            return DeliveryReceipt("post_message", False, False, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, f"not_sent:{resolved.reason or 'child_unresolved'}")
        self.wheel_calls.append((resolved, delta))
        if not self.ok:
            return DeliveryReceipt("post_message", False, False, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 5, self.reason)
        return DeliveryReceipt("post_message", True, True, False, False, resolved.root_hwnd, resolved.child_hwnd, resolved.child_class, resolved.local_xy, 0, self.reason)

    def release_held_mouse(self, child_hwnd, local_xy):
        self.release_calls.append((child_hwnd, local_xy))
        return True


def _make_frame(hwnd=100, pid=42, rect=(100, 100, 900, 700), dpi=144, fg=100, focus=0, fp="fp_a"):
    return ObservedFrame(
        task_version=1, pid=pid, hwnd=hwnd, frame_seq=1, capture_ts_ms=1.0,
        client_rect_screen=rect, client_size=(rect[2] - rect[0], rect[3] - rect[1]),
        dpi=dpi, monitor_rect=(0, 0, 1920, 1080), monitor_dpi=dpi,
        foreground_hwnd=fg, focus_hwnd=focus, is_visible=True, is_iconic=False,
        occluded=False, jpeg_bytes=b"fake_jpeg", frame_fingerprint=fp,
    )


class StaticNoSystemMouseTests(unittest.TestCase):
    def test_formal_path_contains_no_system_mouse_injection(self):
        base = Path("E:/live-pilot/live_pilot")
        forbidden_tokens = {
            "SetCursorPos",
            "mouse_event",
            "MOUSEEVENTF_MOVE",
            "MOUSEEVENTF_LEFTDOWN",
            "MOUSEEVENTF_LEFTUP",
            "MOUSEEVENTF_WHEEL",
            "MOUSEEVENTF_ABS_VIRTUAL_NOCOALESCE",
            "_mouse_move_input",
            "_mouse_button_input",
            "_MOUSEINPUT",
        }
        for rel in (
            "assistant_app.py",
            "skydive_overlay_app.py",
            "screen_agent.py",
            "task_controller.py",
            "independent_input.py",
            "pilot_pointer.py",
            "explorer_uia.py",
        ):
            src = (base / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)
            for node in ast.walk(tree):
                if isinstance(node, ast.Name):
                    self.assertNotIn(node.id, forbidden_tokens, f"{rel}:{node.id}")
                elif isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, forbidden_tokens, f"{rel}:{node.attr}")
                elif isinstance(node, ast.alias):
                    self.assertNotIn(node.name, forbidden_tokens, f"{rel}:{node.name}")

        # independent_input.py, skydive_overlay_app.py, and screen_agent.py must NEVER touch SendInput, SetForegroundWindow, or keybd_event
        for rel in ("independent_input.py", "skydive_overlay_app.py", "screen_agent.py"):
            mod_tree = ast.parse((base / rel).read_text(encoding="utf-8"))
            for node in ast.walk(mod_tree):
                if isinstance(node, (ast.Name, ast.Attribute)):
                    name = node.id if isinstance(node, ast.Name) else node.attr
                    self.assertNotIn(name, {"SendInput", "SetForegroundWindow", "keybd_event", "MagShowSystemCursor", "WindowActions"}, f"{rel}:{name}")

        # Win32RawInputDriver structurally rejects INPUT_MOUSE (type == 0)
        drv = Win32RawInputDriver()
        bad_ev = _INPUT(type=0)
        with self.assertRaisesRegex(RuntimeError, "forbidden_system_mouse_sendinput"):
            drv.send_inputs([bad_ev])

        # Launcher defaults to skydive_overlay_app.main and keeps --classic -> assistant_app.main; both paths are verified above.
        launcher = Path("E:/live-pilot/LivePilot.pyw").read_text(encoding="utf-8")
        self.assertIn("from live_pilot.skydive_overlay_app import main", launcher)
        self.assertIn("from live_pilot.assistant_app import main", launcher)


class SubmitterAndControllerRegressionTests(unittest.TestCase):
    def _stack(self, direct=None):
        gate = Gate()
        tracker = PointerStateTracker()
        mon = PhysicalInputMonitor(pointer_tracker=tracker, idle_threshold_ms=600.0, install_hooks=False)
        mon.start()
        drv = _FakeKbdOnlyDriver()
        direct = direct or _FakeDirectDriver()
        sub = UnifiedInputSubmitter(
            gate=gate, input_monitor=mon, pointer_tracker=tracker, driver=drv, direct_mouse_driver=direct,
        )
        return gate, tracker, mon, drv, direct, sub

    def test_auth_separation_mouse_never_authorizes_keyboard_and_vice_versa(self):
        gate, tracker, mon, drv, direct, sub = self._stack()
        try:
            tok = gate.change()
            sub.grant_authorization(1, 100, "独立窗口消息投递点击", kind="mouse")
            self.assertTrue(sub.is_authorized_for(100, kind="mouse"))
            self.assertFalse(sub.is_authorized_for(100, kind="keyboard"))
            ok_k, reason_k = sub.submit_key(token=tok, target_hwnd=100, target_pid=42, key_name="回车")
            self.assertFalse(ok_k)
            self.assertIn("unauthorized", reason_k)
            self.assertEqual(len(drv.calls), 0)

            sub.revoke_authorization()
            sub.grant_authorization(1, 100, "前景键盘输入", kind="keyboard")
            self.assertTrue(sub.is_authorized_for(100, kind="keyboard"))
            self.assertFalse(sub.is_authorized_for(100, kind="mouse"))
            ok_m, reason_m = sub.submit_click(
                token=tok, target_hwnd=100, target_pid=42,
                screen_xy=(250, 260), auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160),
            )
            self.assertFalse(ok_m)
            self.assertIn("unauthorized", reason_m)
            self.assertEqual(len(direct.click_calls), 0)
            self.assertEqual(len(drv.calls), 0)
        finally:
            mon.stop()

    def test_all_mouse_branches_emit_zero_sendinput_events(self):
        gate, tracker, mon, drv, direct, sub = self._stack()
        try:
            sub.grant_authorization(1, 100, "mouse", kind="mouse")
            tok = gate.change()
            # Success post (authorized + idle)
            ok, reason = sub.submit_click(
                token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260),
                auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160), auth_fg_hwnd=100,
            )
            self.assertTrue(ok)
            self.assertEqual(reason, "posted_unverified:post_message")
            # Wheel post (even when another window is foreground, focus unchanged since snapshot!)
            drv.fg = 888
            ok_w, reason_w = sub.submit_wheel(
                token=tok, target_hwnd=100, target_pid=42, screen_xy=(400, 300),
                auth_rect=drv.rect, auth_dpi=144, delta=-360, auth_fg_hwnd=888,
            )
            self.assertTrue(ok_w)
            self.assertEqual(reason_w, "posted_unverified:post_message")
            # Focus drifted mid-flight (both foreground HWND and inner focus HWND)
            ok_f, reason_f = sub.submit_wheel(
                token=tok, target_hwnd=100, target_pid=42, screen_xy=(400, 300),
                auth_rect=drv.rect, auth_dpi=144, delta=-360, auth_fg_hwnd=100,
            )
            self.assertFalse(ok_f)
            self.assertIn("focus_changed", reason_f)
            drv.focus = 909
            ok_fi, reason_fi = sub.submit_click(
                token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260),
                auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160), auth_fg_hwnd=888, auth_focus_hwnd=0,
            )
            self.assertFalse(ok_fi)
            self.assertIn("focus_changed", reason_fi)
            drv.focus = 0
            # Unsupported child identity
            direct.resolve_ok = False
            ok_u, reason_u = sub.submit_click(
                token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260),
                auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160), auth_fg_hwnd=888,
            )
            self.assertFalse(ok_u)
            self.assertIn("child_identity_mismatch", reason_u)
            # Release held inputs emits ZERO SendInput
            sub.release_pilot_held_inputs()
            self.assertEqual(len(drv.calls), 0)

            # Parallel physical mouse movement allowed when allow_parallel_user_mouse=True
            direct.resolve_ok = True
            mon.inject_test_event(kind="mouse", category="move", pt_xy=(777, 555), ts_ms=time.perf_counter() * 1000.0)
            ok_par, reason_par = sub.submit_click(
                token=tok, target_hwnd=100, target_pid=42, screen_xy=(250, 260),
                auth_rect=drv.rect, auth_dpi=144, point_px=(150, 160), auth_fg_hwnd=888,
                allow_parallel_user_mouse=True,
            )
            self.assertTrue(ok_par, reason_par)
            self.assertEqual(len(drv.calls), 0)
        finally:
            mon.stop()

    def test_controller_click_scroll_verified_unverified_and_no_swallow(self):
        gate, tracker, mon, drv, direct, sub = self._stack()
        try:
            # 1. Posted with NO frame change -> posted_unverified, ZERO retries, ZERO SendInput
            ctrl = UnifiedTaskController(
                gate=gate, grounder=Mock(ocr=Mock()), model=Mock(), uia=Mock(),
                listener=Mock(is_running=True), input_monitor=mon, pointer_tracker=tracker,
                submitter=sub, ask_confirm=Mock(), ask_desktop_auth=Mock(return_value=True),
                on_pointer=Mock(),
            )
            ctrl._locate_visual_target = Mock(return_value=((150, 160), (110, 140, 190, 180), _make_frame(fp="same"), "winrt_ocr"))
            ctrl.capture_observed_frame = Mock(return_value=_make_frame(fp="same"))
            actor = Mock(t=Target(100, 42, "Demo", "Static"))
            actor.perform.side_effect = RuntimeError("uia_control_not_found")

            _, res_unv = ctrl.execute_step(actor, Action("click", "自绘按钮"), gate.change())
            self.assertEqual(res_unv["status"], "posted_unverified")
            self.assertFalse(res_unv["verified"])
            self.assertFalse(res_unv["system_mouse_moved"])
            self.assertEqual(len(direct.click_calls), 1)
            self.assertEqual(len(drv.calls), 0)

            # 2. Posted WITH observable frame change -> clicked_independent, verified=True
            direct.click_calls.clear()
            ctrl._locate_visual_target = Mock(return_value=((150, 160), (110, 140, 190, 180), _make_frame(fp="before"), "winrt_ocr"))
            ctrl.capture_observed_frame = Mock(return_value=_make_frame(fp="after_changed"))
            _, res_ok = ctrl.execute_step(actor, Action("click", "自绘按钮"), gate.change())
            self.assertEqual(res_ok["status"], "clicked_independent")
            self.assertTrue(res_ok["verified"])
            self.assertFalse(res_ok["system_mouse_moved"])
            self.assertEqual(len(direct.click_calls), 1)
            self.assertEqual(len(drv.calls), 0)

            # 3. Target moved > 4px after auth -> cancelled, 0 posts
            direct.click_calls.clear()
            ctrl._locate_visual_target = Mock(side_effect=[
                ((150, 160), (110, 140, 190, 180), _make_frame(fp="b"), "winrt_ocr"),
                ((170, 160), (130, 140, 210, 180), _make_frame(fp="b"), "winrt_ocr"),
            ])
            with self.assertRaisesRegex(RuntimeError, "位置或缩放"):
                ctrl.execute_step(actor, Action("click", "自绘按钮"), gate.change())
            self.assertEqual(len(direct.click_calls), 0)

            # 4. User yield / ambiguity / window closed from UIA MUST NOT be swallowed into visual fallback!
            ctrl._locate_visual_target = Mock(side_effect=AssertionError("must not fall back"))
            for non_fallback_err in ("检测到你正在操作该窗口，已让出控制", "出现多个同名目标，已停止", "目标窗口已关闭或被替换"):
                actor.perform.side_effect = RuntimeError(non_fallback_err)
                with self.assertRaisesRegex(RuntimeError, non_fallback_err):
                    ctrl.execute_step(actor, Action("click", "按钮"), gate.change())

            # 5. Scroll unsupported by UIA -> independent wheel, verified vs unverified
            actor.perform.side_effect = RuntimeError("uia_scroll_unsupported")
            ctrl.capture_observed_frame = Mock(side_effect=[
                _make_frame(fp="s1"), _make_frame(fp="s1"), _make_frame(fp="s2"),
            ])
            _, sres = ctrl.execute_step(actor, Action("scroll", "下"), gate.change())
            self.assertEqual(sres["status"], "scrolled_independent")
            self.assertTrue(sres["verified"])
            self.assertFalse(sres["system_mouse_moved"])
            self.assertEqual(len(direct.wheel_calls), 1)
            self.assertEqual(len(drv.calls), 0)

            # 6. Declining authorization annotates only, zero delivery, zero SendInput
            sub.revoke_authorization()
            ctrl.ask_desktop_auth = Mock(return_value=False)
            direct.click_calls.clear()
            actor.perform.side_effect = RuntimeError("uia_control_not_found")
            ctrl._locate_visual_target = Mock(return_value=((150, 160), (110, 140, 190, 180), _make_frame(fp="x"), "winrt_ocr"))
            with self.assertRaisesRegex(ValueError, "未执行"):
                ctrl.execute_step(actor, Action("click", "自绘按钮"), gate.change())
            self.assertEqual(len(direct.click_calls), 0)
            self.assertEqual(len(drv.calls), 0)

            # 7. Unsupported delivery (UIPI access denied) reports honestly without retry
            sub.grant_authorization(1, 100, "mouse", kind="mouse")
            direct.ok = False
            direct.reason = "not_sent:wm_lbuttondown:access_denied_uipi"
            with self.assertRaisesRegex(RuntimeError, "access_denied_uipi"):
                ctrl.execute_step(actor, Action("click", "管理员按钮"), gate.change())
            self.assertEqual(len(direct.click_calls), 1)
            self.assertEqual(len(drv.calls), 0)
        finally:
            mon.stop()


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class InvisibleMessageOnlyWin32ControlTests(unittest.TestCase):
    """Real Win32 PostMessageW delivery into a self-owned INVISIBLE HWND_MESSAGE control."""

    def test_direct_post_message_reaches_invisible_control_without_moving_os_cursor(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        HWND_MESSAGE = ctypes.wintypes.HWND(-3)
        received = []

        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.wintypes.HWND, ctypes.wintypes.UINT, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM)

        user32.DefWindowProcW.argtypes = [ctypes.wintypes.HWND, ctypes.wintypes.UINT, ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
        user32.DefWindowProcW.restype = ctypes.c_ssize_t

        def _wnd_proc(hwnd, msg, wparam, lparam):
            if msg in (WM_MOUSEMOVE, WM_LBUTTONDOWN, WM_LBUTTONUP, 0x0203, 0x0204, 0x0205, WM_MOUSEWHEEL):
                lx = lparam & 0xFFFF
                ly = (lparam >> 16) & 0xFFFF
                delta = ctypes.c_short((wparam >> 16) & 0xFFFF).value if msg == WM_MOUSEWHEEL else 0
                received.append((int(msg), int(lx), int(ly), int(delta)))
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        class _WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", ctypes.wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", ctypes.wintypes.HINSTANCE),
                ("hIcon", ctypes.wintypes.HICON),
                ("hCursor", ctypes.wintypes.HANDLE),
                ("hbrBackground", ctypes.wintypes.HBRUSH),
                ("lpszMenuName", ctypes.wintypes.LPCWSTR),
                ("lpszClassName", ctypes.wintypes.LPCWSTR),
            ]

        proc_ref = WNDPROC(_wnd_proc)
        cls_name = f"LpInvisibleMsgCtrl_{os.getpid()}_{time.monotonic_ns()}"
        hinst = kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSW()
        wc.lpfnWndProc = proc_ref
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
        user32.RegisterClassW.restype = ctypes.wintypes.ATOM
        atom = user32.RegisterClassW(ctypes.byref(wc))
        self.assertTrue(bool(atom))

        hwnd = int(user32.CreateWindowExW(0, cls_name, "invisible", 0, 0, 0, 200, 120, HWND_MESSAGE, None, hinst, None))
        self.assertTrue(bool(hwnd))
        try:
            self.assertFalse(bool(user32.IsWindowVisible(ctypes.wintypes.HWND(hwnd))))
            cur_before = ctypes.wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(cur_before))

            # Run real message delivery through DirectWindowMessageDriver
            driver = DirectWindowMessageDriver()
            resolved = ResolvedChildTarget(True, hwnd, hwnd, os.getpid(), cls_name, (42, 33), (242, 233), "")
            r_click = driver.post_click_sequence(resolved)
            self.assertTrue(r_click.ok)
            self.assertTrue(r_click.posted)
            self.assertFalse(r_click.verified)  # Driver never fakes verification!
            r_wheel = driver.post_wheel(resolved, -360)
            self.assertTrue(r_wheel.ok)
            r_dbl = driver.post_click_sequence(resolved, button="left", clicks=2)
            self.assertTrue(r_dbl.ok)
            r_right = driver.post_click_sequence(resolved, button="right", clicks=1)
            self.assertTrue(r_right.ok)

            # Pump ONLY our own thread queue (no focus steal, no visibility, no OS cursor injection)
            msg = ctypes.wintypes.MSG()
            deadline = time.monotonic() + 0.5
            while len(received) < 12 and time.monotonic() < deadline:
                if user32.PeekMessageW(ctypes.byref(msg), ctypes.wintypes.HWND(hwnd), 0, 0, 1):
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                else:
                    time.sleep(0.005)

            cur_after = ctypes.wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(cur_after))
            self.assertEqual((cur_before.x, cur_before.y), (cur_after.x, cur_after.y))
            self.assertEqual(
                received,
                [
                    (WM_MOUSEMOVE, 42, 33, 0),
                    (WM_LBUTTONDOWN, 42, 33, 0),
                    (WM_LBUTTONUP, 42, 33, 0),
                    (WM_MOUSEWHEEL, 242, 233, -360),
                    (WM_MOUSEMOVE, 42, 33, 0),
                    (WM_LBUTTONDOWN, 42, 33, 0),
                    (WM_LBUTTONUP, 42, 33, 0),
                    (0x0203, 42, 33, 0),
                    (WM_LBUTTONUP, 42, 33, 0),
                    (WM_MOUSEMOVE, 42, 33, 0),
                    (0x0204, 42, 33, 0),
                    (0x0205, 42, 33, 0),
                ],
            )
        finally:
            user32.DestroyWindow(ctypes.wintypes.HWND(hwnd))
            user32.UnregisterClassW(cls_name, hinst)


class _LocalTestPageHandler(http.server.BaseHTTPRequestHandler):
    HTML = (
        "<!doctype html><html><head><meta charset='utf-8'><style>"
        "body{margin:0;padding:16px;font-family:sans-serif;height:1800px;background:#f8fafc}"
        "#btn{width:140px;height:40px;font-size:16px}"
        "#star{display:block;margin-top:16px;border:1px solid #cbd5e1}"
        "</style></head><body>"
        "<button id='btn'>提交</button>"
        "<div id='status'>btn=0 star=0</div>"
        "<canvas id='star' width='120' height='120'></canvas>"
        "<div id='noop' style='width:120px;height:40px;margin-top:16px;background:#e2e8f0'></div>"
        "<script>"
        "let b=0,s=0;"
        "const st=document.getElementById('status');"
        "document.getElementById('btn').onclick=()=>{b++;st.textContent='btn='+b+' star='+s;window.__btn=b;};"
        "const cv=document.getElementById('star');const ctx=cv.getContext('2d');"
        "function draw(){ctx.fillStyle=s%2?'#16a34a':'#f59e0b';ctx.fillRect(10,10,100,100);}"
        "draw();"
        "cv.addEventListener('click',()=>{s++;draw();st.textContent='btn='+b+' star='+s;window.__star=s;});"
        "</script></body></html>"
    ).encode("utf-8")

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(self.HTML)))
        self.end_headers()
        self.wfile.write(self.HTML)

    def log_message(self, _fmt, *_args):
        pass


def _find_chrome() -> str | None:
    for p in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ):
        if Path(p).is_file():
            return p
    return None


@unittest.skipUnless(_find_chrome(), "Local Chrome not installed")
class IsolatedHeadlessBrowserCdpTests(unittest.TestCase):
    """Completely isolated headless Chrome with temp profile & localhost-only page (zero user browser access)."""

    def test_rejects_non_loopback_cdp_url(self):
        with self.assertRaisesRegex(ValueError, "loopback"):
            IsolatedBrowserCdpBackend("ws://example.com:9222/devtools/page/1", expected_url_prefix="http://127.0.0.1")

    def test_headless_canvas_button_and_wheel_via_submitter_zero_system_mouse(self):
        # 1. Start local ephemeral HTTP test page on 127.0.0.1:0
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LocalTestPageHandler)
        page_port = server.server_address[1]
        page_url = f"http://127.0.0.1:{page_port}/test.html"
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        # 2. Pick ephemeral free port on 127.0.0.1 for our own isolated headless Chrome only
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            dbg_port = sock.getsockname()[1]
        prof_dir = tempfile.mkdtemp(prefix="lp_isolated_headless_")
        chrome = _find_chrome()
        proc = subprocess.Popen(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                f"--user-data-dir={prof_dir}",
                f"--remote-debugging-port={dbg_port}",
                "--remote-debugging-address=127.0.0.1",
                "--window-size=800,600",
                page_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ws_url = ""
            deadline = time.monotonic() + 10.0
            with httpx.Client(trust_env=False, timeout=2.0) as client:
                while time.monotonic() < deadline and not ws_url:
                    try:
                        resp = client.get(f"http://127.0.0.1:{dbg_port}/json/list")
                        if resp.status_code == 200:
                            for entry in resp.json():
                                if entry.get("type") == "page" and str(entry.get("url", "")).startswith(page_url):
                                    ws_url = entry.get("webSocketDebuggerUrl", "")
                                    break
                    except Exception:
                        pass
                    time.sleep(0.15)
            self.assertTrue(ws_url, "isolated headless Chrome target page not ready")

            cur_before = ctypes.wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(cur_before))

            cdp = IsolatedBrowserCdpBackend(ws_url, expected_url_prefix=f"http://127.0.0.1:{page_port}/")
            # Wait briefly for layout
            time.sleep(0.25)
            btn_xy = cdp._eval_js("(() => { const r = document.getElementById('btn').getBoundingClientRect(); return [r.left + r.width/2, r.top + r.height/2]; })()")
            star_xy = cdp._eval_js("(() => { const r = document.getElementById('star').getBoundingClientRect(); return [r.left + r.width/2, r.top + r.height/2]; })()")
            noop_xy = cdp._eval_js("(() => { const r = document.getElementById('noop').getBoundingClientRect(); return [r.left + r.width/2, r.top + r.height/2]; })()")
            vp = cdp.inspect_state()["viewport"]

            # Wire into REAL UnifiedInputSubmitter + UnifiedTaskController (fake keyboard driver proves 0 SendInput)
            gate = Gate()
            tracker = PointerStateTracker()
            mon = PhysicalInputMonitor(pointer_tracker=tracker, idle_threshold_ms=600.0, install_hooks=False)
            mon.start()
            drv = _FakeKbdOnlyDriver()
            drv.rect = (0, 0, vp[0], vp[1])
            sub = UnifiedInputSubmitter(gate=gate, input_monitor=mon, pointer_tracker=tracker, driver=drv)
            sub.register_isolated_cdp_session(100, cdp)
            try:
                ctrl = UnifiedTaskController(
                    gate=gate, grounder=Mock(ocr=Mock()), model=Mock(), uia=Mock(),
                    listener=Mock(is_running=True), input_monitor=mon, pointer_tracker=tracker,
                    submitter=sub, ask_confirm=Mock(), ask_desktop_auth=Mock(return_value=True),
                    on_pointer=Mock(),
                )
                actor = Mock(t=Target(100, 42, "Isolated Test Page", "Chrome_WidgetWin_1"))
                actor.perform.side_effect = RuntimeError("uia_control_not_found")

                # 1. Click regular DOM button -> verified True, ZERO SendInput
                bx, by = int(round(btn_xy[0])), int(round(btn_xy[1]))
                ctrl._locate_visual_target = Mock(return_value=((bx, by), (bx - 20, by - 10, bx + 20, by + 10), _make_frame(rect=drv.rect), "winrt_ocr"))
                ctrl.capture_observed_frame = Mock(return_value=_make_frame(rect=drv.rect))
                _, r_btn = ctrl.execute_step(actor, Action("click", "提交"), gate.change())
                self.assertEqual(r_btn["status"], "clicked_independent")
                self.assertTrue(r_btn["verified"])
                self.assertEqual(r_btn["delivery"], "isolated_cdp")
                self.assertEqual(cdp._eval_js("window.__btn || 0"), 1)

                # 2. Click owner-drawn <canvas> star icon (NO UIA!) -> verified True, ZERO SendInput
                sx, sy = int(round(star_xy[0])), int(round(star_xy[1]))
                ctrl._locate_visual_target = Mock(return_value=((sx, sy), (sx - 20, sy - 20, sx + 20, sy + 20), _make_frame(rect=drv.rect), "local_vlm"))
                _, r_star = ctrl.execute_step(actor, Action("icon", "星星"), gate.change())
                self.assertEqual(r_star["status"], "clicked_independent")
                self.assertTrue(r_star["verified"])
                self.assertEqual(cdp._eval_js("window.__star || 0"), 1)

                # 3. Click no-op region -> posted_unverified, verified=False, ZERO retries!
                nx, ny = int(round(noop_xy[0])), int(round(noop_xy[1]))
                ctrl._locate_visual_target = Mock(return_value=((nx, ny), (nx - 10, ny - 10, nx + 10, ny + 10), _make_frame(rect=drv.rect), "winrt_ocr"))
                _, r_noop = ctrl.execute_step(actor, Action("click", "空白区"), gate.change())
                self.assertEqual(r_noop["status"], "posted_unverified")
                self.assertFalse(r_noop["verified"])

                # 4. Scroll wheel -> window.scrollY > 0, verified=True, ZERO SendInput
                actor.perform.side_effect = RuntimeError("uia_scroll_unsupported")
                _, r_scr = ctrl.execute_step(actor, Action("scroll", "下"), gate.change())
                self.assertEqual(r_scr["status"], "scrolled_independent")
                self.assertTrue(r_scr["verified"])
                self.assertGreater(cdp._eval_js("window.scrollY"), 0)

                # 5. Origin mismatch refused!
                bad_cdp = IsolatedBrowserCdpBackend(ws_url, expected_url_prefix="http://127.0.0.1:1/")
                rec_bad = bad_cdp.dispatch_click(100, btn_xy[0], btn_xy[1])
                self.assertFalse(rec_bad.ok)
                self.assertIn("origin_mismatch", rec_bad.reason)

                cur_after = ctypes.wintypes.POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(cur_after))
                self.assertEqual((cur_before.x, cur_before.y), (cur_after.x, cur_after.y))
                self.assertEqual(len(drv.calls), 0)
            finally:
                mon.stop()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except Exception:
                proc.kill()
            server.shutdown()
            server.server_close()
            shutil.rmtree(prof_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
