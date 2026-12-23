"""
Real external application handoff & work-window tracking for Live Pilot v0.3.

Responsibilities:
- Track valid work windows before Pilot activates, excluding Pilot itself,
  desktop/tray chrome, and transient popups.
- Check Windows file associations (`AssocQueryStringW`) honestly without faking support.
- Launch verified safe files inside `auth_root` in their real associated application
  (never arbitrary model strings), snapshot windows before launch, handle single-instance
  process/tab reuse and delayed windows, and verify document identity (title / UIA text)
  before rebinding the task controller to the new editor window.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .doc_actions import read_document_safe, validate_safe_path
from .observers.pure_visual_pilot import get_window_pid

_user32 = ctypes.windll.user32 if hasattr(ctypes, "windll") else None
_shlwapi = ctypes.windll.shlwapi if hasattr(ctypes, "windll") else None

_IGNORED_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "NotifyIconOverflowWindow",
    "Windows.UI.Core.CoreWindow",
    "Xaml_WindowedPopupClass",
    "Windows.UI.Input.InputSite.WindowClass",
    "SysShadow",
    "Tooltips_class32",
    "#32768",  # popup menu
    "MSCTFIME UI",
    "IME",
}

_IGNORED_TITLES = {"PopupHost", "Windows 输入体验", "Microsoft Text Input Application"}

_TRANSIENT_CONSOLES = {
    "ConsoleWindowClass",
    "CASCADIA_HOSTING_WINDOW_CLASS",
    "VirtualConsoleClass",
}

WS_EX_TOOLWINDOW = 0x00000080
ASSOCSTR_EXECUTABLE = 2
ASSOCSTR_FRIENDLYAPPNAME = 4


@dataclass(frozen=True)
class WindowInfo:
    hwnd: int
    pid: int
    title: str
    cls: str
    is_minimized: bool = False


@dataclass(frozen=True)
class HandoffResult:
    ok: bool
    launched: bool
    verified: bool
    target: Optional[WindowInfo] = None
    app_name: str = ""
    identity_evidence: str = ""
    reason: str = ""


def _win_text(fn, hwnd: int) -> str:
    if _user32 is None:
        return ""
    buf = ctypes.create_unicode_buffer(512)
    fn(hwnd, buf, len(buf))
    return buf.value


def enumerate_work_windows(
    *,
    exclude_pids: Optional[Iterable[int]] = None,
    include_consoles: bool = False,
    include_minimized: bool = False,
) -> List[WindowInfo]:
    """Enumerate visible top-level work windows in Z-order (front-to-back)."""
    if _user32 is None:
        return []
    excluded = {os.getpid()}
    if exclude_pids:
        excluded.update(int(p) for p in exclude_pids)
    out: List[WindowInfo] = []

    @ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def _visit(hwnd: int, _lp: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        ex = int(_user32.GetWindowLongW(hwnd, -20))
        if ex & WS_EX_TOOLWINDOW:
            return True
        is_min = bool(_user32.IsIconic(hwnd))
        if is_min and not include_minimized:
            return True
        pid = get_window_pid(hwnd)
        if not pid or pid in excluded:
            return True
        cls = _win_text(_user32.GetClassNameW, hwnd)
        if cls in _IGNORED_CLASSES:
            return True
        if not include_consoles and cls in _TRANSIENT_CONSOLES:
            return True
        title = _win_text(_user32.GetWindowTextW, hwnd).strip()
        if not title or title in _IGNORED_TITLES:
            return True
        out.append(WindowInfo(hwnd=int(hwnd), pid=int(pid), title=title, cls=cls, is_minimized=is_min))
        return True

    _user32.EnumWindows(_visit, 0)
    return out


def find_last_active_work_window(
    *,
    history: Sequence[int] = (),
    exclude_pids: Optional[Iterable[int]] = None,
) -> Optional[WindowInfo]:
    """
    Pick the most recent valid work window before Pilot itself (excluding toolwindows/popups/Pilot).
    Checks `history` (most-recent-first) then falls back to Z-order top window.
    """
    wins = enumerate_work_windows(exclude_pids=exclude_pids, include_minimized=False)
    by_hwnd = {w.hwnd: w for w in wins}
    for hwnd in history:
        if int(hwnd) in by_hwnd:
            return by_hwnd[int(hwnd)]
    return wins[0] if wins else None


def check_file_association(ext: str) -> Tuple[bool, str, str]:
    """
    Query Windows file association for `ext` (e.g. '.txt', '.docx').
    Returns `(has_assoc, executable_path, friendly_app_name)`.
    """
    if _shlwapi is None or not ext:
        return False, "", ""
    ext_norm = ext if ext.startswith(".") else "." + ext

    def _query(assoc_str: int) -> str:
        cch = ctypes.wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        _shlwapi.AssocQueryStringW.argtypes = [
            ctypes.wintypes.DWORD,
            ctypes.wintypes.DWORD,
            ctypes.wintypes.LPCWSTR,
            ctypes.wintypes.LPCWSTR,
            ctypes.wintypes.LPWSTR,
            ctypes.POINTER(ctypes.wintypes.DWORD),
        ]
        _shlwapi.AssocQueryStringW.restype = ctypes.c_long
        hr = _shlwapi.AssocQueryStringW(0, assoc_str, ext_norm, None, buf, ctypes.byref(cch))
        if hr == 0 and buf.value:
            return buf.value
        return ""

    exe = _query(ASSOCSTR_EXECUTABLE)
    app_name = _query(ASSOCSTR_FRIENDLYAPPNAME)
    if exe and Path(exe).exists():
        return True, exe, app_name or Path(exe).name
    return False, exe, app_name


def _matches_doc_identity(title: str, file_name: str, stem: str) -> bool:
    t = (title or "").casefold()
    fn = file_name.casefold()
    st = stem.casefold()
    return (fn in t) or (len(st) >= 2 and st in t)


def launch_associated_app_and_bind(
    file_path: str,
    auth_root: str,
    *,
    uia: Any = None,
    timeout_s: float = 5.0,
    is_cancelled: Optional[Callable[[], bool]] = None,
    launcher: Optional[Callable[[str], None]] = None,
    window_enumerator: Optional[Callable[[], List[WindowInfo]]] = None,
) -> HandoffResult:
    """
    Safely open `file_path` (strictly inside `auth_root`) in its real associated Windows app,
    wait for a new or reused window whose identity matches the document, and return `HandoffResult`.

    NEVER binds blindly to whatever random window happens to become foreground!
    """
    ok, err, resolved = validate_safe_path(
        file_path, auth_root, expect_folder=False, allow_non_readable_ext=True
    )
    if not ok or resolved is None:
        return HandoffResult(ok=False, launched=False, verified=False, reason=err)

    ext = resolved.suffix.lower()
    has_assoc, exe_path, app_name = check_file_association(ext)
    if launcher is None and not has_assoc:
        return HandoffResult(
            ok=False,
            launched=False,
            verified=False,
            app_name=app_name,
            reason=f"系统未配置 {ext or '该类型'} 文件的关联编辑器，无法在外部软件中打开",
        )

    enum_fn = window_enumerator or (lambda: enumerate_work_windows(include_minimized=False))
    before = {w.hwnd: w for w in enum_fn()}

    # Read a short reference snippet beforehand (if readable) so we can cross-check UIA text!
    expected_snippet = ""
    try:
        doc = read_document_safe(str(resolved), auth_root)
        for ln in doc.text.splitlines():
            s = ln.strip()
            if len(s) >= 4:
                expected_snippet = s[:32]
                break
    except Exception:
        expected_snippet = ""

    # Launch ONLY the validated resolved path
    try:
        if launcher is not None:
            launcher(str(resolved))
        else:
            os.startfile(str(resolved))
    except Exception as exc:
        return HandoffResult(
            ok=False,
            launched=False,
            verified=False,
            app_name=app_name,
            reason=f"启动外部应用失败：{exc}",
        )

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    stem = resolved.stem
    name = resolved.name

    while time.monotonic() < deadline:
        if is_cancelled is not None and is_cancelled():
            return HandoffResult(ok=False, launched=True, verified=False, app_name=app_name, reason="已取消外部窗口绑定")

        current = enum_fn()
        # 1. Prefer brand-new windows whose title matches the document name/stem
        new_wins = [w for w in current if w.hwnd not in before and w.cls != "CabinetWClass"]
        for w in new_wins:
            if _matches_doc_identity(w.title, name, stem):
                return HandoffResult(
                    ok=True,
                    launched=True,
                    verified=True,
                    target=w,
                    app_name=app_name or w.cls,
                    identity_evidence=f"new_window_title:{w.title}",
                )

        # 2. Check reused single-instance windows (e.g. tabbed Notepad or Word) whose title updated
        for w in current:
            if w.cls == "CabinetWClass":
                continue
            prev = before.get(w.hwnd)
            title_changed = (prev is None) or (prev.title != w.title)
            if title_changed and _matches_doc_identity(w.title, name, stem):
                return HandoffResult(
                    ok=True,
                    launched=True,
                    verified=True,
                    target=w,
                    app_name=app_name or w.cls,
                    identity_evidence=f"reused_window_title:{w.title}",
                )

        # 3. If UIA worker is provided and we have a new/candidate non-Explorer window, verify text snippet
        if uia is not None and expected_snippet:
            for w in new_wins:
                try:
                    info = uia.inspect_window(w.hwnd, w.pid)
                    snip = str(info.get("snippet", ""))
                    if info.get("ok") and expected_snippet in snip:
                        return HandoffResult(
                            ok=True,
                            launched=True,
                            verified=True,
                            target=w,
                            app_name=app_name or w.cls,
                            identity_evidence=f"uia_text_matched:{expected_snippet[:16]}",
                        )
                except Exception:
                    pass

        time.sleep(0.12)

    return HandoffResult(
        ok=False,
        launched=True,
        verified=False,
        app_name=app_name,
        reason=f"已发起在外部应用打开「{name}」，但未检测到匹配的文档窗口（可能正在加载或缺少激活授权），请在「操作窗口」中确认",
    )
