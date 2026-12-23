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
import re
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

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_kernel32 = ctypes.windll.kernel32 if hasattr(ctypes, "windll") else None

_APP_ALIASES: Tuple[Tuple[Tuple[str, ...], str, str, Tuple[str, ...]], ...] = (
    # (spoken aliases, category, display_name, exe_names)
    (("文件资源管理器", "资源管理器", "文件夹", "我的电脑", "explorer"), "explorer", "文件资源管理器", ("explorer.exe",)),
    (("chatgpt", "gpt", "chat gpt", "openai"), "chat", "ChatGPT", ("chatgpt.exe",)),
    (("codex",), "chat", "Codex", ("codex.exe",)),
    (("claude",), "chat", "Claude", ("claude.exe",)),
    (("微信", "wechat", "weixin"), "chat", "微信", ("wechat.exe", "weixin.exe")),
    (("qq",), "chat", "QQ", ("qq.exe",)),
    (("飞书", "feishu", "lark"), "chat", "飞书", ("feishu.exe", "lark.exe")),
    (("钉钉", "dingtalk"), "chat", "钉钉", ("dingtalk.exe",)),
    (("slack",), "chat", "Slack", ("slack.exe",)),
    (("teams",), "chat", "Teams", ("ms-teams.exe", "teams.exe")),
    (("discord",), "chat", "Discord", ("discord.exe",)),
    (("telegram",), "chat", "Telegram", ("telegram.exe",)),
    (("记事本", "notepad", "文本编辑器"), "editor", "记事本", ("notepad.exe",)),
    (("word", "winword", "微软word"), "editor", "Word", ("winword.exe",)),
    (("wps", "wps文字"), "editor", "WPS", ("wps.exe",)),
    (("excel",), "editor", "Excel", ("excel.exe",)),
    (("cursor",), "editor", "Cursor", ("cursor.exe",)),
    (("vscode", "vs code", "code"), "editor", "VS Code", ("code.exe",)),
    (("写字板", "wordpad"), "editor", "写字板", ("wordpad.exe",)),
    (("notepad++",), "editor", "Notepad++", ("notepad++.exe",)),
    (("edge", "msedge"), "browser", "Edge", ("msedge.exe",)),
    (("chrome", "谷歌浏览器"), "browser", "Chrome", ("chrome.exe",)),
    (("firefox", "火狐"), "browser", "Firefox", ("firefox.exe",)),
    (("浏览器", "browser"), "browser", "浏览器", ("msedge.exe", "chrome.exe", "firefox.exe", "brave.exe")),
)

_BROWSER_EXES = {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe"}
_CHAT_TITLE_HINTS = (
    ("chatgpt", "ChatGPT"),
    ("codex", "Codex"),
    ("claude", "Claude"),
    ("slack", "Slack"),
    ("microsoft teams", "Teams"),
    ("discord", "Discord"),
    ("telegram", "Telegram"),
    ("微信", "微信"),
    ("飞书", "飞书"),
    ("钉钉", "钉钉"),
)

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
    exe_name: str = ""
    exe_path: str = ""
    app_category: str = ""
    display_app_name: str = ""


@dataclass(frozen=True)
class WindowResolution:
    status: str  # "matched" | "ambiguous" | "not_found" | "blocked"
    window: Optional[WindowInfo] = None
    choices: Tuple[WindowInfo, ...] = ()
    reason: str = ""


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


def get_process_image_info(pid: int) -> Tuple[str, str]:
    """Read-only lookup of `(exe_name_lower, exe_path)` via QueryFullProcessImageNameW."""
    if _kernel32 is None or not pid:
        return "", ""
    handle = None
    try:
        _kernel32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
        _kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return "", ""
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.wintypes.DWORD(len(buf))
        _kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.wintypes.HANDLE,
            ctypes.wintypes.DWORD,
            ctypes.wintypes.LPWSTR,
            ctypes.POINTER(ctypes.wintypes.DWORD),
        ]
        _kernel32.QueryFullProcessImageNameW.restype = ctypes.wintypes.BOOL
        if not _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return "", ""
        full_path = buf.value or ""
        exe_name = Path(full_path).name.lower() if full_path else ""
        return exe_name, full_path
    except Exception:
        return "", ""
    finally:
        if handle and _kernel32 is not None:
            try:
                _kernel32.CloseHandle(handle)
            except Exception:
                pass


def classify_app(exe_name: str, title: str, cls: str) -> Tuple[str, str]:
    """Classify a window into `(category, display_app_name)` without modifying or activating it."""
    exe = (exe_name or "").strip().lower()
    ttl = (title or "").strip()
    ttl_cf = ttl.casefold()
    c = (cls or "").strip()

    if c == "CabinetWClass":
        return "explorer", "文件资源管理器"
    if exe == "explorer.exe" and c != "CabinetWClass":
        return "other", "Windows"

    # Match exact exe first (ChatGPT.exe / Codex.exe / Notepad.exe / etc.)
    for _aliases, cat, disp, exes in _APP_ALIASES:
        if exe and exe in exes and cat != "explorer":
            # A browser tab showing ChatGPT/Codex should be treated as chat for planning.
            if cat == "browser" and exe in _BROWSER_EXES:
                for hint, hdisp in _CHAT_TITLE_HINTS:
                    if hint in ttl_cf:
                        return "chat", hdisp
            return cat, disp

    # Fallback on title when exe_name is unavailable (e.g., ApplicationFrameWindow / tests)
    for hint, hdisp in _CHAT_TITLE_HINTS:
        if hint in ttl_cf:
            return "chat", hdisp
    if c == "Notepad" or "记事本" in ttl or "notepad" in ttl_cf:
        return "editor", "记事本"
    if exe:
        stem = Path(exe).stem
        return "other", stem or exe
    return "other", (ttl[:24] if ttl else "未知应用")


def _normalize_window_query(raw: str) -> str:
    s = (raw or "").strip().strip("「」『』《》\"'“”‘’。！!，,？? ")
    s = s.removesuffix("窗口").removesuffix("应用").removesuffix("程序").removesuffix("软件").strip()
    return s


def resolve_open_window(
    query: str,
    windows: Sequence[WindowInfo],
    *,
    exclude_pids: Optional[Iterable[int]] = None,
    exclude_hwnds: Optional[Iterable[int]] = None,
) -> WindowResolution:
    """
    Match a spoken/typed target app or window name against ALREADY OPEN windows.
    Strict ambiguity guarantee: if 2+ windows tie at the best match tier, NEVER blindly pick one!
    """
    q_norm = _normalize_window_query(query)
    if not q_norm:
        return WindowResolution("not_found", reason="未指定要切换的窗口或应用名称")
    from .app_activation import key
    q_cf = q_norm.casefold()
    q_key = key(q_norm)
    if q_cf in {"pilot", "live pilot", "livepilot", "助手", "你自己", "自己", "当前窗口"}:
        return WindowResolution("blocked", reason="不能把 Live Pilot 自身或临时弹窗作为操作目标")

    ex_pids = {os.getpid()}
    if exclude_pids:
        ex_pids.update(int(p) for p in exclude_pids)
    ex_hwnds = {int(h) for h in (exclude_hwnds or ()) if h}

    pool: List[WindowInfo] = []
    for w in windows:
        if int(w.pid) in ex_pids or int(w.hwnd) in ex_hwnds:
            continue
        if w.cls in _IGNORED_CLASSES or w.title in _IGNORED_TITLES:
            continue
        if not w.exe_name and not w.app_category:
            cat, disp = classify_app("", w.title, w.cls)
            pool.append(WindowInfo(w.hwnd, w.pid, w.title, w.cls, w.is_minimized, "", "", cat, disp))
        elif not w.app_category or not w.display_app_name:
            cat, disp = classify_app(w.exe_name, w.title, w.cls)
            pool.append(WindowInfo(w.hwnd, w.pid, w.title, w.cls, w.is_minimized, w.exe_name, w.exe_path, w.app_category or cat, w.display_app_name or disp))
        else:
            pool.append(w)

    # Check if query maps to a known app alias
    matched_alias = None
    for aliases, cat, disp, exes in _APP_ALIASES:
        if q_key in {key(n) for n in (*aliases, disp)}:
            matched_alias = (aliases, cat, disp, set(exes))
            break

    # Tiered scoring: lower tier number = stronger identity match
    # 0: exact title match for a custom window name, never an application alias
    # 1: exact exe / class match for alias (e.g. ChatGPT.exe, CabinetWClass, Notepad)
    # 2: alias display/title match (e.g. browser tab titled "ChatGPT")
    # 3: title contains query substring
    # 4: exe stem contains query substring
    tiers: Dict[int, List[WindowInfo]] = {}

    def _add(tier: int, win: WindowInfo) -> None:
        bucket = tiers.setdefault(tier, [])
        if all(x.hwnd != win.hwnd for x in bucket):
            bucket.append(win)

    for w in pool:
        t_cf = (w.title or "").strip().casefold()
        exe_cf = (w.exe_name or "").strip().lower()
        exe_stem = Path(exe_cf).stem if exe_cf else ""
        disp_cf = (w.display_app_name or "").strip().casefold()

        if matched_alias is None and q_key and q_key in (key(exe_stem), key(disp_cf)):
            _add(0, w)
            continue
        if matched_alias is None and t_cf == q_cf:
            _add(0, w)
            continue
        if matched_alias is not None:
            aliases, cat, disp, exes = matched_alias
            if cat == "explorer" and w.cls == "CabinetWClass":
                _add(1, w)
                continue
            if cat == "explorer":
                # Don't confuse desktop/tray explorer.exe with a folder window!
                continue
            if exe_cf and exe_cf in exes:
                _add(1, w)
                continue
            if not exe_cf and cat == "editor" and disp == "记事本" and w.cls == "Notepad":
                _add(1, w)
                continue
            # A document can be called "ChatGPT" or "Edge". Do not deliver
            # another application's instructions to its editor on that basis.
            if exe_cf:
                if cat == "chat" and exe_cf in _BROWSER_EXES:
                    components = {s.strip() for s in re.split(r"\s+[-–—|·]\s+", t_cf)}
                    if disp.casefold() in components or any(al in components for al in aliases):
                        _add(2, w)
                continue
            if disp_cf == disp.casefold():
                _add(2, w)
                continue
            if any(al in t_cf for al in aliases if len(al) >= 2):
                _add(2, w)
                continue
        else:
            if disp_cf and disp_cf == q_cf:
                _add(1, w)
                continue
            if q_cf in t_cf:
                _add(3, w)
                continue
            if exe_stem and len(q_cf) >= 2 and q_cf in exe_stem:
                _add(4, w)
                continue

    if not tiers:
        return WindowResolution("not_found", reason=f"未找到已打开的「{q_norm}」窗口，请确认该应用已打开")

    best_tier = min(tiers)
    candidates = tiers[best_tier]
    # Filter minimized only if non-minimized matches exist at the exact same tier
    # (still disambiguate if multiple visible matches exist; never drop the only minimized match).
    visible_only = [w for w in candidates if not w.is_minimized]
    if visible_only:
        candidates = visible_only

    if len(candidates) == 1:
        win = candidates[0]
        label = win.display_app_name or win.title
        return WindowResolution("matched", window=win, reason=f"tier_{best_tier}:{label}")

    ordered = tuple(sorted(candidates, key=lambda w: ((w.display_app_name or "").casefold(), w.title.casefold(), w.hwnd)))
    return WindowResolution(
        "ambiguous",
        choices=ordered,
        reason=f"找到 {len(ordered)} 个匹配的「{q_norm}」窗口，请点击或说出编号选择",
    )


def enumerate_work_windows(
    *,
    exclude_pids: Optional[Iterable[int]] = None,
    exclude_hwnds: Optional[Iterable[int]] = None,
    include_consoles: bool = False,
    include_minimized: bool = False,
) -> List[WindowInfo]:
    """Enumerate visible top-level work windows in Z-order (front-to-back)."""
    if _user32 is None:
        return []
    excluded = {os.getpid()}
    if exclude_pids:
        excluded.update(int(p) for p in exclude_pids)
    ex_hwnds = {int(h) for h in (exclude_hwnds or ()) if h}
    out: List[WindowInfo] = []

    @ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)
    def _visit(hwnd: int, _lp: int) -> bool:
        if int(hwnd) in ex_hwnds:
            return True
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
        exe_name, exe_path = get_process_image_info(pid)
        cat, disp = classify_app(exe_name, title, cls)
        out.append(WindowInfo(
            hwnd=int(hwnd),
            pid=int(pid),
            title=title,
            cls=cls,
            is_minimized=is_min,
            exe_name=exe_name,
            exe_path=exe_path,
            app_category=cat,
            display_app_name=disp,
        ))
        return True

    _user32.EnumWindows(_visit, 0)
    return out


def find_last_active_work_window(
    *,
    history: Sequence[int] = (),
    exclude_pids: Optional[Iterable[int]] = None,
    exclude_hwnds: Optional[Iterable[int]] = None,
) -> Optional[WindowInfo]:
    """
    Pick the most recent valid work window before Pilot itself (excluding toolwindows/popups/Pilot).
    Checks `history` (most-recent-first) then falls back to Z-order top window.
    """
    wins = enumerate_work_windows(
        exclude_pids=exclude_pids,
        exclude_hwnds=exclude_hwnds,
        include_minimized=False,
    )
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
