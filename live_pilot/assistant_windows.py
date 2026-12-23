"""Actions scoped to one explicitly selected foreground window."""
from __future__ import annotations

import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import io
import os
import re
from typing import Optional
from PIL import Image

from .app_handoff import enumerate_work_windows, get_process_image_info
from .assistant_local import check
from .doc_actions import (
    DocumentContent,
    ExplorerItem,
    Resolution,
    read_document_safe,
    resolve_explorer_target,
    validate_safe_path,
)
from .explorer_uia import ExplorerSnapshot, ExplorerUiaWorker
from .phase1c2_controller import Win32SystemOps
from .observers.pure_visual_pilot import PureVisualPilotObserver, get_client_rect_screen, get_window_pid

u = c.windll.user32
u.GetForegroundWindow.restype = w.HWND
u.GetAncestor.restype = w.HWND
u.GetWindowThreadProcessId.argtypes = w.HWND, c.POINTER(w.DWORD)
u.GetWindowThreadProcessId.restype = w.DWORD
u.GetWindowLongW.argtypes = w.HWND, c.c_int
u.GetWindowLongW.restype = w.LONG


@dataclass(frozen=True)
class Target:
    hwnd: int
    pid: int
    title: str
    cls: str
    exe_name: str = ""
    app_category: str = ""
    display_app_name: str = ""


def field(fn, hwnd):
    b = c.create_unicode_buffer(512)
    fn(hwnd, b, len(b))
    return b.value


def windows():
    return [
        Target(
            wi.hwnd,
            wi.pid,
            wi.title,
            wi.cls,
            exe_name=wi.exe_name,
            app_category=wi.app_category,
            display_app_name=wi.display_app_name,
        )
        for wi in enumerate_work_windows(include_minimized=False)
    ]


def active(t):
    return (u.GetForegroundWindow() == t.hwnd and u.IsWindowVisible(t.hwnd)
            and not u.IsIconic(t.hwnd) and get_window_pid(t.hwnd) == t.pid
            and field(u.GetClassNameW, t.hwnd) == t.cls)


def bring(t):
    if not u.IsWindow(t.hwnd) or get_window_pid(t.hwnd) != t.pid:
        raise RuntimeError("所选窗口已关闭，请重新选择")
    if u.IsIconic(t.hwnd):
        u.ShowWindowAsync(t.hwnd, 9)
    u.SetForegroundWindow(t.hwnd)


class GuiInfo(c.Structure):
    _fields_ = [("size", w.DWORD), ("flags", w.DWORD)] + [
        (k, w.HWND) for k in ("active", "focus", "capture", "menu", "move", "caret")
    ] + [("rect", w.RECT)]


def focus(t):
    gi = GuiInfo()
    gi.size = c.sizeof(gi)
    if not u.GetGUIThreadInfo(0, c.byref(gi)) or gi.active != t.hwnd or not gi.focus or gi.menu:
        raise RuntimeError("未确认输入焦点，请先点进编辑区")
    if u.GetAncestor(gi.focus, 2) != t.hwnd or get_window_pid(gi.focus) != t.pid:
        raise RuntimeError("焦点不属于目标窗口")
    if "edit" in field(u.GetClassNameW, gi.focus).lower() and u.GetWindowLongW(gi.focus, -16) & 0x20:
        raise RuntimeError("不向密码框输入")
    return gi.focus


class Key(c.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class Mouse(c.Structure):
    _fields_ = [("dx", w.LONG), ("dy", w.LONG), ("data", w.DWORD),
                ("flags", w.DWORD), ("time", w.DWORD), ("extra", c.c_size_t)]


class Payload(c.Union):
    _fields_ = [("key", Key), ("mouse", Mouse)]


class Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("payload", Payload)]


KEYS = {"上":38,"下":40,"左":37,"右":39,"首页":36,"末尾":35,"翻上页":33,"翻下页":34,
        "回车":13,"制表":9,"退格":8,"删除":46,"保存":83}


def key_events(key):
    code = KEYS[key]
    flags = int(33 <= code <= 40 or code == 46)
    def k(vk, f):
        return Input(1, Payload(key=Key(vk, 0, f)))
    pair = [k(code, flags), k(code, flags | 2)]
    return [k(17, 0), *pair, k(17, 2)] if key == "保存" else pair


def char_events(letter):
    raw = letter.encode("utf-16-le")
    return [Input(1, Payload(key=Key(0, int.from_bytes(raw[i:i+2], "little"), flag)))
            for i in range(0, len(raw), 2) for flag in (4, 6)]


def send(events):
    n = len(events)
    actual = u.SendInput(n, (Input*n)(*events), c.sizeof(Input))
    if actual != n:
        raise RuntimeError(f"输入回执 {actual}/{n}，已停止，请检查目标窗口和按键状态")


def text_point(query, lines):
    # Exact word spans only. A partial match inside one longer word has no reliable box.
    def norm(s):
        return re.sub(r"\s+", "", s).casefold()
    q = norm(query)
    found = []
    for line in lines:
        words = [w for w in line.get("words", []) if norm(w["text"])]
        for i in range(len(words)):
            txt = ""
            for j in range(i, len(words)):
                txt += norm(words[j]["text"])
                if not q.startswith(txt):
                    break
                if txt == q:
                    span = words[i:j+1]
                    x = (min(b["x"] for b in span) + max(b["x"]+b["w"] for b in span)) / 2
                    y = (min(b["y"] for b in span) + max(b["y"]+b["h"] for b in span)) / 2
                    found.append((round(x), round(y)))
                    break
    if len(found) > 1:
        raise ValueError("出现多个同名目标，已停止")
    return found[0] if found else None


def read_label(ocr, jpeg, label):
    result = ocr.recognize(jpeg)
    if not result.get("ok"):
        raise RuntimeError("本地 OCR 读取失败")
    p = text_point(label, result["lines"])
    if p:
        return p
    # White captions on colored buttons may disappear from a normal WinRT pass.
    # Keep the original dimensions and the same exact-match uniqueness constraint.
    with Image.open(io.BytesIO(jpeg)) as im:
        bw = im.convert("L").point(lambda v: 255 if v < 150 else 0)
        buf = io.BytesIO()
        bw.save(buf, format="PNG", compress_level=1)
    result = ocr.recognize(buf.getvalue())
    if not result.get("ok"):
        raise RuntimeError("高对比度 OCR 读取失败")
    return text_point(label, result["lines"])


class WindowActions:
    def __init__(self, target, model, grounder, gate, listener, ask):
        self.t, self.model, self.ocr = target, model, grounder.ocr
        self.gate, self.listener, self.ask = gate, listener, ask
        self.ops = Win32SystemOps(allow_real_input=True)
        self.viewer = PureVisualPilotObserver(target.pid, target.hwnd, grounder)
        self.rect = self.ops.get_client_rect_screen(target.hwnd)
        self.dpi = self.ops.get_window_dpi(target.hwnd)
        self.viewer.anchor_geometry()

    def guard(self):
        t = self.t
        if not self.listener.is_running or not active(t):
            raise RuntimeError("失焦或急停监听不可用，已停止")
        if (self.rect != self.ops.get_client_rect_screen(t.hwnd) or self.dpi <= 0
                or self.dpi != self.ops.get_window_dpi(t.hwnd)):
            raise RuntimeError("窗口位置、大小或缩放变化，已停止")
        if any(u.GetAsyncKeyState(k) & 0x8000 for k in (1,2,16,17,18,91,92)):
            raise RuntimeError("检测到手动操作，请松开鼠标和修饰键重试")

    def locate(self, action, token):
        # Give slow controls time to render. Never repeat an input.
        for i in range(4):
            check(token)
            self.guard()
            cap = self.viewer.capture_frame()
            if not cap.content_available or cap.dpi != self.dpi or cap.client_rect_screen != self.rect:
                raise RuntimeError("目标窗口不可见或被遮挡 " + cap.unavailable_reason)
            p = read_label(self.ocr, cap.jpeg_bytes, action.value)
            if p:
                return p, cap
            if action.op == "icon":
                x,y = self.model.icon(action.value, cap.jpeg_bytes, token)
                return (round(x*(cap.client_size[0]-1)/1000), round(y*(cap.client_size[1]-1)/1000)), cap
            if i < 3:
                token.wait(.105)
        raise ValueError("窗口里未找到唯一文字「" + action.value + "」")

    def perform(self, a, token):
        check(token)
        self.guard()
        t = self.t
        if a.op in ("click", "icon"):
            point, cap = self.locate(a, token)
            # The user sees the actual crop before authorizing a single external click.
            self.ask(token, "单击「"+a.value+"」", (cap.jpeg_bytes, point))
            new, frame = self.locate(a, token)
            if point != new or cap.client_size != frame.client_size:
                raise RuntimeError("目标在确认后发生变化，已取消")
            xy = (self.rect[0]+point[0], self.rect[1]+point[1])
            def click():
                if self.ops.check_target_point_occlusion(t.hwnd, self.rect, point, None, *frame.client_size)[0]:
                    raise RuntimeError("点击处被遮挡")
                self.guard()
                check(token)
                ok, reason = self.ops.send_left_click(*xy)
                if not ok:
                    raise RuntimeError(reason)
            self.gate.run(token, click)
        elif a.op == "scroll":
            def wheel():
                self.guard()
                pos = w.POINT()
                if not u.GetCursorPos(c.byref(pos)):
                    raise RuntimeError("无法确认鼠标位置")
                l,b,r,d = self.rect
                if not (l <= pos.x < r and b <= pos.y < d and u.GetAncestor(u.WindowFromPoint(pos), 2) == t.hwnd):
                    raise RuntimeError("请把鼠标移到目标窗口的滚动区域")
                send([Input(0, Payload(mouse=Mouse(0, 0, 360 if a.value=="上" else -360, 0x800)))])
            self.gate.run(token, wheel)
        elif a.op in ("type", "key"):
            original = focus(t)
            if a.op == "type":
                text = a.value.replace("\n", " ")
                self.ask(token, "在当前焦点输入以下文字，可能替换选区\n\n"+text, None)
                batches = (char_events(ch) for ch in text)
            else:
                if a.value in {"回车","删除","保存","退格"}:
                    self.ask(token, "按键「"+a.value+"」\n可能提交、覆盖或删除内容", None)
                batches = [key_events(a.value)]
            for events in batches:
                def emit():
                    self.guard()
                    if focus(t) != original:
                        raise RuntimeError("输入焦点变化，已停止")
                    check(token)
                    send(events)
                self.gate.run(token, emit)
                token.wait(.023)
        else:
            raise ValueError("未知动作")
        token.wait(.12)
        check(token)


class ControlActionError(RuntimeError):
    """Keep the worker's exact result separate from localized text and user labels."""

    def __init__(self, message: str, result: dict):
        super().__init__(message)
        self.uia_code = result.get("error", "unknown")
        self.outcome_unknown = bool(result.get("outcome_unknown", False))
        self.uia_result = dict(result)


class BackgroundWindowActions:
    """
    v0.2 independent background executor:
    - ZERO `SendInput`, ZERO `SetCursorPos`, ZERO `SetForegroundWindow`, ZERO clipboard hijack!
    - Reads cursor position ONLY while a mouse button is held down to yield to the user inside target HWND.
    - Operates Windows Explorer via real item identity (`Shell.Application`) + UIA `SelectionItemPattern`
      and other apps strictly via UIA (`Invoke` / `Select` / `Toggle` / `Scroll` / `Value`).
    - Yields to the user if the user is actively holding a mouse button inside the target window.
    - Never silently falls back to global mouse/keyboard input when a background operation is unsupported.
    """

    def __init__(
        self,
        target: Target,
        grounder,
        gate,
        listener,
        ask,
        uia: ExplorerUiaWorker,
        *,
        auth_root: str = "",
        on_pointer=None,
        on_document_opened=None,
        on_ambiguous=None,
        on_folder_changed=None,
    ) -> None:
        self.t = target
        self.grounder = grounder
        self.ocr = grounder.ocr
        self.gate = gate
        self.listener = listener
        self.ask = ask
        self.uia = uia
        self.auth_root = auth_root
        self.on_pointer = on_pointer
        self.on_document_opened = on_document_opened
        self.on_ambiguous = on_ambiguous
        self.on_folder_changed = on_folder_changed
        self.viewer = PureVisualPilotObserver(target.pid, target.hwnd, grounder)
        self.last_trace: list[dict] = []

    def _rescale_bbox_to_local_client(
        self,
        bbox_client: Optional[tuple],
        src_client_size: Optional[tuple],
    ) -> tuple[Optional[tuple], Optional[tuple]]:
        if bbox_client is None:
            return None, None
        crect = get_client_rect_screen(self.t.hwnd)
        lw = max(1, crect[2] - crect[0])
        lh = max(1, crect[3] - crect[1])
        if src_client_size and src_client_size[0] > 0 and src_client_size[1] > 0:
            sx = lw / src_client_size[0]
            sy = lh / src_client_size[1]
            bc = (
                int(round(bbox_client[0] * sx)),
                int(round(bbox_client[1] * sy)),
                int(round(bbox_client[2] * sx)),
                int(round(bbox_client[3] * sy)),
            )
        else:
            bc = tuple(int(v) for v in bbox_client)
        bs = (crect[0] + bc[0], crect[1] + bc[1], crect[0] + bc[2], crect[1] + bc[3])
        return bc, bs

    def _emit_pointer(
        self,
        state: str,
        label: str,
        *,
        bbox_client: Optional[tuple] = None,
        bbox_screen: Optional[tuple] = None,
    ) -> None:
        if not self.on_pointer:
            return
        client_xy = None
        screen_xy = None
        if bbox_client is not None:
            # In wide Explorer Details-view rows, anchor the pointer arrow cleanly near the filename text
            w_box = bbox_client[2] - bbox_client[0]
            px = bbox_client[0] + min(68, max(12, w_box // 2)) if w_box > 180 else (bbox_client[0] + bbox_client[2]) // 2
            py = (bbox_client[1] + bbox_client[3]) // 2
            client_xy = (px, py)
        if client_xy is not None:
            crect = get_client_rect_screen(self.t.hwnd)
            screen_xy = (crect[0] + client_xy[0], crect[1] + client_xy[1])
        elif bbox_screen is not None:
            screen_xy = ((bbox_screen[0] + bbox_screen[2]) // 2, (bbox_screen[1] + bbox_screen[3]) // 2)
        self.on_pointer(state, label, client_xy, bbox_client, screen_xy, bbox_screen)

    def guard_window_alive(self) -> None:
        t = self.t
        if not self.listener.is_running:
            raise RuntimeError("急停监听不可用，已停止")
        if not u.IsWindow(t.hwnd) or get_window_pid(t.hwnd) != t.pid or field(u.GetClassNameW, t.hwnd) != t.cls:
            raise RuntimeError("目标窗口已关闭或被替换，请重新选择")
        if t.exe_name:
            live_exe, _ = get_process_image_info(t.pid)
            if live_exe and live_exe != t.exe_name.lower():
                raise RuntimeError("目标进程身份已变化，已停止")
        # Yield to user if they are actively clicking/dragging inside this exact window!
        if any(u.GetAsyncKeyState(k) & 0x8000 for k in (1, 2)):
            pos = w.POINT()
            if u.GetCursorPos(c.byref(pos)):
                hit = u.WindowFromPoint(pos)
                root = int(u.GetAncestor(hit, 2) or hit or 0) if hit else 0
                if root == t.hwnd:
                    raise RuntimeError("检测到你正在操作该窗口，已让出控制")

    def _binding_kw(self) -> dict:
        if isinstance(self.uia, ExplorerUiaWorker):
            return {"expected_class": self.t.cls, "expected_exe": self.t.exe_name}
        return {}

    def _locate_ocr_fallback(self, name: str):
        cap = self.viewer.capture_frame()
        if not cap.jpeg_bytes:
            return None, None
        p = read_label(self.ocr, cap.jpeg_bytes, name)
        if not p:
            return None, None
        bbox_cl = (max(0, p[0] - 48), max(0, p[1] - 14), min(cap.client_size[0], p[0] + 48), min(cap.client_size[1], p[1] + 14))
        crect = cap.client_rect_screen
        bbox_sc = (crect[0] + bbox_cl[0], crect[1] + bbox_cl[1], crect[0] + bbox_cl[2], crect[1] + bbox_cl[3])
        return bbox_cl, bbox_sc

    def open_resolved_item(
        self,
        item: ExplorerItem,
        token,
        *,
        mode: str = "open_document",
        auth_root: str = "",
        src_client_size: Optional[tuple] = None,
    ) -> dict:
        check(token)
        self.guard_window_alive()
        root_dir = auth_root or self.auth_root
        if not root_dir:
            raise ValueError("未获取到授权文件夹路径，请先选择资源管理器文件夹窗口")

        bbox_cl, bbox_sc = self._rescale_bbox_to_local_client(item.bbox_client, src_client_size)
        if bbox_cl is None:
            bbox_cl, bbox_sc = self._locate_ocr_fallback(item.name)

        self._emit_pointer("moving", f"定位 {item.name}", bbox_client=bbox_cl, bbox_screen=bbox_sc)
        token.wait(0.08)
        check(token)
        self.guard_window_alive()

        # Validate readable format BEFORE poking Explorer selection when opening a document
        if mode != "click_item" and not item.is_folder and mode != "open_folder":
            ok_fmt, err_fmt, _ = validate_safe_path(item.path, root_dir, expect_folder=False, allow_non_readable_ext=False)
            if not ok_fmt:
                self._emit_pointer("failed", err_fmt[:24], bbox_client=bbox_cl, bbox_screen=bbox_sc)
                raise ValueError(err_fmt)

        # Perform REAL background UIA SelectionItemPattern.Select() (no mouse move, no focus steal!)
        self._emit_pointer("selecting", f"选中 {item.name}", bbox_client=bbox_cl, bbox_screen=bbox_sc)

        def _do_select():
            check(token)
            self.guard_window_alive()
            return self.uia.select_item(self.t.hwnd, self.t.pid, item.name, item.stem)

        sel_res = self.gate.run(token, _do_select)
        self.last_trace.append({"op": "select_item", "item": item.name, "method": sel_res.get("method", ""), "res": sel_res})
        if sel_res.get("ok"):
            bc = sel_res.get("bbox_client")
            cs = sel_res.get("client_size")
            if isinstance(bc, list) and len(bc) == 4:
                src_sz = (int(cs[0]), int(cs[1])) if isinstance(cs, list) and len(cs) == 2 else src_client_size
                bbox_cl, bbox_sc = self._rescale_bbox_to_local_client(tuple(int(v) for v in bc), src_sz)

        if mode == "click_item":
            if not sel_res.get("ok"):
                msg = f"后台选中失败（未动你的鼠标）：{sel_res.get('error', 'unknown')}"
                self._emit_pointer("failed", msg, bbox_client=bbox_cl, bbox_screen=bbox_sc)
                raise RuntimeError(msg)
            self._emit_pointer("success", f"已选中 {item.name}", bbox_client=bbox_cl, bbox_screen=bbox_sc)
            return {"status": "selected", "item": item.name, "path": item.path, "uia": sel_res}

        if item.is_folder or mode == "open_folder":
            ok, err, resolved_dir = validate_safe_path(item.path, root_dir, expect_folder=True, allow_non_readable_ext=True)
            if not ok or resolved_dir is None:
                self._emit_pointer("failed", err, bbox_client=bbox_cl, bbox_screen=bbox_sc)
                raise ValueError(err)
            self._emit_pointer("opening", f"进入文件夹 {item.name}", bbox_client=bbox_cl, bbox_screen=bbox_sc)

            def _do_nav():
                check(token)
                self.guard_window_alive()
                return self.uia.navigate_explorer(self.t.hwnd, self.t.pid, str(resolved_dir))

            nav_res = self.gate.run(token, _do_nav)
            if not nav_res.get("ok"):
                msg = f"后台进入文件夹失败：{nav_res.get('error', 'unknown')}"
                self._emit_pointer("failed", msg, bbox_client=bbox_cl, bbox_screen=bbox_sc)
                raise RuntimeError(msg)
            # Re-verify Explorer actually navigated to the target directory!
            token.wait(0.25)
            check(token)
            verify_snap = self.uia.inspect_explorer(self.t.hwnd, self.t.pid)
            if not verify_snap.ok or os.path.normcase(os.path.normpath(verify_snap.folder_path)) != os.path.normcase(os.path.normpath(str(resolved_dir))):
                msg = f"未能确认已进入文件夹「{item.name}」"
                self._emit_pointer("failed", msg, bbox_client=bbox_cl, bbox_screen=bbox_sc)
                raise RuntimeError(msg)
            if self.on_folder_changed:
                self.on_folder_changed(str(resolved_dir))
            self._emit_pointer("success", f"已进入 {item.name}", bbox_client=bbox_cl, bbox_screen=bbox_sc)
            return {"status": "folder_opened", "item": item.name, "path": str(resolved_dir), "uia": sel_res}

        # Open document in non-activating built-in read-only viewer & verify content identity!
        self._emit_pointer("opening", f"正在打开 {item.name}", bbox_client=bbox_cl, bbox_screen=bbox_sc)
        try:
            doc = read_document_safe(item.path, root_dir)
        except ValueError as err:
            self._emit_pointer("failed", str(err), bbox_client=bbox_cl, bbox_screen=bbox_sc)
            raise

        check(token)
        if self.on_document_opened is None:
            self._emit_pointer("failed", "文档查看器不可用", bbox_client=bbox_cl, bbox_screen=bbox_sc)
            raise RuntimeError("助手内文档查看器未就绪")
        rendered_ok = bool(self.on_document_opened(doc))
        if not rendered_ok:
            msg = f"未能确认文档已显示：{doc.name}"
            self._emit_pointer("failed", msg, bbox_client=bbox_cl, bbox_screen=bbox_sc)
            raise RuntimeError(msg)
        self._emit_pointer("success", f"已打开 {doc.name} ✓", bbox_client=bbox_cl, bbox_screen=bbox_sc)
        return {
            "status": "document_opened_internal",
            "viewer_mode": doc.viewer_mode,
            "name": doc.name,
            "path": doc.path,
            "sha256_prefix": doc.sha256_prefix,
            "size_bytes": doc.size_bytes,
            "uia_selected": bool(sel_res.get("ok")),
            "uia_error": sel_res.get("error", ""),
        }

    def perform(self, action, token) -> dict:
        check(token)
        self.guard_window_alive()
        op, val = action.op, action.value

        if op in ("open_document", "open_selected", "open_folder", "click_item", "click"):
            bkw = self._binding_kw()
            snap = self.uia.inspect_explorer(self.t.hwnd, self.t.pid, **bkw)
            if snap.ok and snap.is_explorer:
                root_dir = self.auth_root or snap.folder_path
                if not self.auth_root:
                    self.auth_root = snap.folder_path
                res_mode = "click_item" if op == "click" else op
                # Check if `click` matches an Explorer toolbar button rather than a file item
                res: Resolution = resolve_explorer_target(
                    val,
                    snap.items,
                    snap.selected_items,
                    root_dir,
                    mode=res_mode,
                )
                if op == "click" and res.status == "not_found":
                    inv = self.gate.run(token, lambda: self.uia.invoke_control(self.t.hwnd, self.t.pid, val, **bkw))
                    if inv.get("ok"):
                        cs = inv.get("client_size")
                        src_sz = (int(cs[0]), int(cs[1])) if isinstance(cs, list) and len(cs) == 2 else snap.client_size
                        bc, bs = self._rescale_bbox_to_local_client(inv.get("bbox_client"), src_sz)
                        self._emit_pointer("success", f"已后台触发 {val}", bbox_client=bc, bbox_screen=bs)
                        return {"status": "invoked", "control": val, "uia": inv}
                    msg = f"后台独立模式未找到「{val}」或不支持后台点击（未动你的鼠标）"
                    self._emit_pointer("failed", msg)
                    raise ControlActionError(msg, inv)

                if res.status == "ambiguous":
                    self._emit_pointer("waiting", f"重名待选择（{len(res.choices)}项）")
                    if self.on_ambiguous:
                        self.on_ambiguous(res.choices, res_mode, root_dir)
                    return {"status": "ambiguous", "choices": [x.display_label for x in res.choices], "reason": res.reason}

                if res.status == "no_selection":
                    # Helpful hint if a folder literally named "文档" exists
                    has_doc_dir = any(it.is_folder and it.name == "文档" for it in snap.items)
                    hint = res.reason + ("；检测到当前目录有「文档」文件夹，如想进入请说「进入文档文件夹」" if has_doc_dir else "")
                    self._emit_pointer("failed", "未选中文档")
                    raise ValueError(hint)

                if res.status in ("blocked", "not_found"):
                    self._emit_pointer("failed", res.reason[:24])
                    raise ValueError(res.reason)

                assert res.item is not None
                return self.open_resolved_item(
                    res.item, token, mode=res_mode, auth_root=root_dir, src_client_size=snap.client_size,
                )

            # Non-Explorer window: UIA Invoke / Select / Toggle ONLY (never falls back to SendInput!)
            if op in ("open_document", "open_selected", "open_folder", "click_item"):
                msg = "当前选定窗口不是资源管理器文件夹，如需操作文件请先说「切到文件资源管理器」"
                self._emit_pointer("failed", "需选择文件夹窗口")
                raise ValueError(msg)
            inv = self.gate.run(token, lambda: self.uia.invoke_control(self.t.hwnd, self.t.pid, val, **bkw))
            if not inv.get("ok"):
                msg = f"后台独立模式不支持点击「{val}」：{inv.get('error', 'unknown')}（未动你的鼠标）"
                self._emit_pointer("failed", msg[:24])
                raise ControlActionError(msg, inv)
            cs = inv.get("client_size")
            src_sz = (int(cs[0]), int(cs[1])) if isinstance(cs, list) and len(cs) == 2 else None
            bc, bs = self._rescale_bbox_to_local_client(inv.get("bbox_client"), src_sz)
            self._emit_pointer("success", f"已后台点击 {val}", bbox_client=bc, bbox_screen=bs)
            return {"status": "invoked", "control": val, "uia": inv}

        if op == "scroll":
            bkw = self._binding_kw()
            def _do_scroll():
                check(token)
                self.guard_window_alive()
                return self.uia.scroll(self.t.hwnd, self.t.pid, val, **bkw)

            sr = self.gate.run(token, _do_scroll)
            if not sr.get("ok"):
                msg = f"后台独立模式不支持滚动此窗口：{sr.get('error', 'unknown')}（未动你的鼠标）"
                self._emit_pointer("failed", msg[:24])
                raise ControlActionError(msg, sr)
            self._emit_pointer("success", f"已后台向{val}滚动")
            return {"status": "scrolled", "direction": val, "uia": sr}

        if op == "type":
            bkw = self._binding_kw()
            if isinstance(self.uia, ExplorerUiaWorker):
                bkw["no_overwrite"] = True
            self.ask(token, f"在「{self.t.title[:40]}」目标输入框通过 UIA 安全填入以下文字（不抢焦点、不覆盖已有内容、不自动发送、不按回车）：\n\n{val}", None)
            def _do_val():
                check(token)
                self.guard_window_alive()
                return self.uia.set_value(self.t.hwnd, self.t.pid, val, **bkw)

            vr = self.gate.run(token, _do_val)
            if not vr.get("ok"):
                err_code = vr.get("error", "unknown")
                if err_code == "uia_target_not_empty":
                    msg = f"目标输入框已有内容（{vr.get('existing_len', 0)} 字），为避免覆盖未写入"
                elif err_code == "uia_value_target_ambiguous":
                    msg = "检测到多个可写输入框，无法唯一确定安全写入目标"
                elif vr.get("outcome_unknown"):
                    msg = "UIA 写入结果未知，已停止且不会重试或改用键盘输入"
                else:
                    msg = f"后台独立模式不支持向此控件安全写入：{err_code}（未动你的鼠标）"
                self._emit_pointer("failed", msg[:24])
                raise ControlActionError(msg, vr)
            cs = vr.get("client_size")
            src_sz = (int(cs[0]), int(cs[1])) if isinstance(cs, list) and len(cs) == 2 else None
            bc, bs = self._rescale_bbox_to_local_client(vr.get("bbox_client"), src_sz)
            verified = bool(vr.get("verified"))
            if verified:
                self._emit_pointer("success", "已通过 UIA 安全填入（未发送）", bbox_client=bc, bbox_screen=bs)
                return {"status": "typed_uia", "verified": True, "filled": True, "sent": False, "uia": vr}
            self._emit_pointer("waiting", "已写入但未核验（未重试）", bbox_client=bc, bbox_screen=bs)
            return {"status": "typed_uia_unverified", "verified": False, "filled": True, "sent": False, "uia": vr}

        if op in ("key", "icon"):
            msg = f"后台独立模式不支持{'全局按键' if op == 'key' else '图标坐标点击'}（未动你的鼠标，请使用明确的文档/控件名称）"
            self._emit_pointer("failed", "后台不支持该动作")
            raise ValueError(msg)

        raise ValueError(f"不支持的动作：{op}")
