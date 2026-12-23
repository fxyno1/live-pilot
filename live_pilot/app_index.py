"""
Dynamic local Windows application index & context-aware phonetic/fuzzy matcher (Live Pilot v0.5).

Sources (all read-only, zero hardcoded software whitelists):
- Currently open windows & running processes (`enumerate_work_windows` + `QueryFullProcessImageNameW`)
- Windows Start Menu AppsFolder (`Get-StartApps`)
- Desktop & Start Menu `.lnk` shortcuts (`DesktopDirectory`, `CommonDesktopDirectory`, `Programs`, `CommonPrograms`)
- Windows Registry installed programs (`Uninstall` keys & `App Paths`)

Features:
- Incremental TTL cache + optional JSON disk cache in `%LOCALAPPDATA%\\LivePilot\\app_index_cache.json`.
- Safe launch (`shell:AppsFolder\\<AppID>`, `.lnk`, or verified `.exe` path) — never executes arbitrary shell text.
- Phonetic & edit-distance candidate surfacing (English metaphone + Chinese pinyin + acronym + substring)
  so ASR confusions (e.g. 'age' near 'Edge') are passed to the LLM as candidates with match evidence,
  WITHOUT hardcoding any specific app replacement rules.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import threading
import time
import unicodedata
from ctypes import wintypes
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .app_handoff import WindowInfo, classify_app, enumerate_work_windows, get_process_image_info
from .assistant_local import check

_DEFAULT_CACHE_PATH = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    / "LivePilot"
    / "app_index_cache.json"
)
_BLOCKED_EXE_STEMS = re.compile(
    r"^(cmd|powershell|pwsh|wscript|cscript|rundll32|mshta|shutdown|unins.*|regedit|msiexec|setup|install)$",
    re.I,
)
_SKIP_LABEL_RE = re.compile(r"卸载|uninstall|unins\d|shutdown|关机|移除|readme|帮助|help|manual|release notes|license", re.I)
_EDITION_SUFFIX_RE = re.compile(r"\s+v?\d{1,4}(?:\.\d+)*(?:\s+\((?:x64|x86|64-bit|32-bit)\))?$", re.I)


def norm_key(name: str) -> str:
    s = unicodedata.normalize("NFKC", name or "").casefold()
    return re.sub(r"[\s·._:/\\-]+", "", s)


def strip_app_wrapper(query: str) -> str:
    s = (query or "").strip().strip('「」『』《》"\'“”‘’。！!，,？? ')
    s = re.sub(r"^(?:一下\s*)?(?:(?:桌面上?|开始菜单里?|电脑上的?|电脑里的?|我刚装的?)(?:的)?\s*)?", "", s)
    s = re.sub(r"(?:的)?(?:快捷方式|图标|应用程序|应用|软件|窗口|程序)$", "", s).strip()
    s = re.sub(r"\.exe$", "", s, flags=re.I)
    return s.strip()


@lru_cache(maxsize=4096)
def _phonetic_sig(text: str) -> str:
    """Compute a generic language-appropriate phonetic signature (no app-specific rules)."""
    k = norm_key(text)
    if not k or len(k) < 2:
        return ""
    try:
        import jellyfish
    except Exception:
        return ""
    if re.search(r"[\u3400-\u9fff]", k):
        try:
            from pypinyin import lazy_pinyin
            return "zh:" + "-".join(lazy_pinyin(k))
        except Exception:
            return ""
    if k.isascii() and k.isalpha() and len(k) >= 3:
        # Collapse initial vowel variance generically (e.g., E/A/I/O/U vowel-initial ASR drift).
        return "en:" + re.sub(r"^[AEIOU]", "V", jellyfish.metaphone(k))
    return ""


def _similarity_score(query: str, target: str) -> Tuple[float, str]:
    """Return `(score 0..1, match_reason)` using generic lexical + phonetic similarity."""
    q_raw = strip_app_wrapper(query)
    t_raw = (target or "").strip()
    qk = norm_key(q_raw)
    tk = norm_key(t_raw)
    if not qk or not tk:
        return 0.0, ""
    if qk == tk:
        return 1.0, "exact"

    t_base = _EDITION_SUFFIX_RE.sub("", t_raw).strip()
    tbk = norm_key(t_base)
    if tbk and qk == tbk:
        return 0.96, "exact_base"

    words = re.findall(r"[A-Za-z0-9]+|[\u3400-\u9fff]+", t_base)
    for w in words:
        wk = norm_key(w)
        if wk and qk == wk:
            return 0.90, f"word:{w}"
    if len(words) > 1:
        acronym = norm_key("".join(w[0] for w in words if w.isascii()))
        short_brand = norm_key("".join(w[0] for w in words[:-1] if w.isascii()) + words[-1])
        if acronym and qk == acronym:
            return 0.86, "acronym"
        if short_brand and qk == short_brand:
            return 0.88, "short_brand"

    # Generic substring match
    if len(qk) >= 2 and qk in tk:
        cov = len(qk) / max(1, len(tk))
        return 0.65 + 0.20 * cov, "substring"
    if len(tk) >= 3 and tk in qk:
        cov = len(tk) / max(1, len(qk))
        return 0.58 + 0.18 * cov, "reverse_substring"

    # Phonetic / edit-distance similarity (handles ASR homophones generically!)
    try:
        import jellyfish
        # Check against full base name AND individual words
        cands = [t_base] + [w for w in words if len(norm_key(w)) >= 2]
        best = (0.0, "")
        for cand in cands:
            ck = norm_key(cand)
            if not ck:
                continue
            dist = jellyfish.damerau_levenshtein_distance(qk, ck)
            max_len = max(len(qk), len(ck))
            lev_sim = 1.0 - dist / max(1, max_len)
            pq = _phonetic_sig(qk)
            pc = _phonetic_sig(ck)
            if pq and pc and pq == pc and dist <= max(2, max_len // 2):
                sc = max(0.80, 0.88 - 0.04 * dist)
                if sc > best[0]:
                    best = (sc, f"phonetic:{cand}")
            elif max_len >= 4 and dist <= 2 and lev_sim >= 0.66:
                sc = 0.62 + 0.22 * lev_sim
                if sc > best[0]:
                    best = (sc, f"edit:{cand}")
        return best
    except Exception:
        return 0.0, ""


@dataclass(frozen=True)
class InstalledAppEntry:
    name: str
    app_id: str
    source: str  # "start_apps" | "desktop_lnk" | "start_menu_lnk" | "registry"
    exe_name: str = ""
    exe_path: str = ""
    launch_target: str = ""  # "shell:AppsFolder\\..." | "*.lnk" | "*.exe"
    args_hash: int = 0
    mtime: float = 0.0


@dataclass(frozen=True)
class AppCandidate:
    name: str
    source: str
    app_id: str = ""
    exe_name: str = ""
    exe_path: str = ""
    launch_target: str = ""
    installed: bool = True
    running: bool = False
    hwnds: Tuple[int, ...] = ()
    window_titles: Tuple[str, ...] = ()
    minimized: bool = False
    match_score: float = 0.0
    match_reason: str = ""

    def to_compact_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "source": self.source,
            "app_id": self.app_id,
            "exe": self.exe_name,
            "installed": self.installed,
            "running": self.running,
            "hwnds": list(self.hwnds[:3]),
            "titles": [t[:48] for t in self.window_titles[:2]],
            "minimized": self.minimized,
            "score": round(self.match_score, 3),
            "reason": self.match_reason,
        }


def _scan_windows_catalog() -> List[InstalledAppEntry]:
    """Read Start Apps, Desktop/Start Menu .lnk shortcuts, and Registry app entries (fixed read-only script)."""
    ps = r"""
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$items = New-Object System.Collections.ArrayList

# 1. AppsFolder / StartApps
try {
    foreach ($a in @(Get-StartApps -ErrorAction SilentlyContinue)) {
        if ($a.Name -and $a.AppID) {
            [void]$items.Add([pscustomobject]@{
                Name = [string]$a.Name
                AppID = [string]$a.AppID
                Source = 'start_apps'
                Exe = ''
                Path = ''
                Launch = ('shell:AppsFolder\' + [string]$a.AppID)
                ArgsHash = 0
                Mtime = 0
            })
        }
    }
} catch {}

# 2. Desktop & Start Menu shortcuts
$ws = $null
try { $ws = New-Object -ComObject WScript.Shell } catch {}
if ($null -ne $ws) {
    $folders = @(
        @{ k='DesktopDirectory'; s='desktop_lnk'; rec=$false },
        @{ k='CommonDesktopDirectory'; s='desktop_lnk'; rec=$false },
        @{ k='Programs'; s='start_menu_lnk'; rec=$true },
        @{ k='CommonPrograms'; s='start_menu_lnk'; rec=$true }
    )
    foreach ($f in $folders) {
        $dir = [Environment]::GetFolderPath($f.k)
        if (-not $dir -or -not (Test-Path -LiteralPath $dir)) { continue }
        $links = Get-ChildItem -LiteralPath $dir -Filter '*.lnk' -File -Recurse:$f.rec -ErrorAction SilentlyContinue
        foreach ($ln in $links) {
            try {
                $sc = $ws.CreateShortcut($ln.FullName)
                $exe = [string]$sc.TargetPath
                if ($exe -notmatch '^[a-zA-Z]:\\.*\.exe$') { continue }
                $stem = [IO.Path]::GetFileNameWithoutExtension($exe)
                $mt = [double]([DateTimeOffset]$ln.LastWriteTimeUtc).ToUnixTimeSeconds()
                [void]$items.Add([pscustomobject]@{
                    Name = [string]$ln.BaseName
                    AppID = [string]$ln.FullName
                    Source = $f.s
                    Exe = ($stem + '.exe').ToLowerInvariant()
                    Path = $exe
                    Launch = [string]$ln.FullName
                    ArgsHash = [int]([string]$sc.Arguments).GetHashCode()
                    Mtime = $mt
                })
            } catch {}
        }
    }
}

# 3. Registry App Paths & Uninstall entries (exe-backed)
foreach ($rp in @(
    'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\*',
    'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\*'
)) {
    foreach ($k in @(Get-ItemProperty -Path $rp -ErrorAction SilentlyContinue)) {
        try {
            $exe = ([string]$k.'(default)').Trim('"')
            if ($exe -match '^[a-zA-Z]:\\.*\.exe$' -and (Test-Path -LiteralPath $exe)) {
                $stem = [IO.Path]::GetFileNameWithoutExtension($exe)
                [void]$items.Add([pscustomobject]@{
                    Name = $stem
                    AppID = $exe
                    Source = 'registry'
                    Exe = [IO.Path]::GetFileName($exe).ToLowerInvariant()
                    Path = $exe
                    Launch = $exe
                    ArgsHash = 0
                    Mtime = 0
                })
            }
        } catch {}
    }
}

foreach ($up in @(
    'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*',
    'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
)) {
    foreach ($u in @(Get-ItemProperty -Path $up -ErrorAction SilentlyContinue)) {
        try {
            $dn = [string]$u.DisplayName
            if (-not $dn) { continue }
            $di = ([string]$u.DisplayIcon).Split(',')[0].Trim().Trim('"')
            if ($di -match '^[a-zA-Z]:\\.*\.exe$' -and (Test-Path -LiteralPath $di)) {
                $exeName = [IO.Path]::GetFileName($di).ToLowerInvariant()
                [void]$items.Add([pscustomobject]@{
                    Name = $dn
                    AppID = $di
                    Source = 'registry'
                    Exe = $exeName
                    Path = $di
                    Launch = $di
                    ArgsHash = 0
                    Mtime = 0
                })
            }
        } catch {}
    }
}

ConvertTo-Json -Compress -Depth 3 -InputObject $items
"""
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=True,
    )
    raw = json.loads(proc.stdout or "[]")
    if isinstance(raw, dict):
        raw = [raw]
    entries: List[InstalledAppEntry] = []
    seen: set[Tuple[str, str]] = set()
    for row in raw:
        name = str(row.get("Name") or "").strip()
        app_id = str(row.get("AppID") or "").strip()
        exe_name = str(row.get("Exe") or "").strip().lower()
        exe_path = str(row.get("Path") or "").strip()
        launch = str(row.get("Launch") or "").strip()
        source = str(row.get("Source") or "start_apps")
        if not name or not app_id or not launch:
            continue
        if _SKIP_LABEL_RE.search(name):
            continue
        if exe_name and _BLOCKED_EXE_STEMS.match(Path(exe_name).stem):
            continue
        sig = (norm_key(name), norm_key(launch))
        if sig in seen:
            continue
        seen.add(sig)
        entries.append(
            InstalledAppEntry(
                name=name,
                app_id=app_id,
                source=source,
                exe_name=exe_name,
                exe_path=exe_path,
                launch_target=launch,
                args_hash=int(row.get("ArgsHash") or 0),
                mtime=float(row.get("Mtime") or 0.0),
            )
        )
    return entries


class AppIndex:
    """Thread-safe local application index with TTL + disk cache and dynamic context hotwords."""

    def __init__(
        self,
        *,
        ttl_s: float = 180.0,
        cache_path: Optional[Path] = _DEFAULT_CACHE_PATH,
        scanner: Callable[[], List[InstalledAppEntry]] = _scan_windows_catalog,
        window_enumerator: Callable[[], List[WindowInfo]] = enumerate_work_windows,
    ) -> None:
        self._ttl_s = float(ttl_s)
        self._cache_path = cache_path
        self._scanner = scanner
        self._window_enumerator = window_enumerator
        self._lock = threading.RLock()
        self._entries: List[InstalledAppEntry] = []
        self._last_scan_ts = 0.0
        self._recent_mentions: List[str] = []
        self._load_disk_cache()

    def _load_disk_cache(self) -> None:
        if not self._cache_path or not self._cache_path.is_file():
            return
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            rows = data.get("entries") or []
            if isinstance(rows, list) and rows:
                self._entries = [InstalledAppEntry(**r) for r in rows if isinstance(r, dict)]
                # Treat disk cache as stale enough to refresh gently in background, yet usable immediately!
                self._last_scan_ts = float(data.get("ts") or 0.0)
        except Exception:
            pass

    def _save_disk_cache(self) -> None:
        if not self._cache_path:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"ts": time.time(), "entries": [asdict(e) for e in self._entries]}
            self._cache_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def get_installed(self, *, force_refresh: bool = False) -> List[InstalledAppEntry]:
        with self._lock:
            now = time.time()
            if not force_refresh and self._entries and (now - self._last_scan_ts) < self._ttl_s:
                return list(self._entries)
        entries = self._scanner()
        with self._lock:
            self._entries = entries
            self._last_scan_ts = time.time()
            self._save_disk_cache()
            return list(self._entries)

    def refresh_async(self) -> None:
        threading.Thread(target=lambda: self.get_installed(force_refresh=True), daemon=True).start()

    def record_mention(self, name: str) -> None:
        s = (name or "").strip()
        if not s:
            return
        with self._lock:
            if s in self._recent_mentions:
                self._recent_mentions.remove(s)
            self._recent_mentions.append(s)
            if len(self._recent_mentions) > 20:
                del self._recent_mentions[:-20]

    def running_windows(self, *, exclude_hwnds: Iterable[int] = ()) -> List[WindowInfo]:
        ex_pids = {os.getpid()}
        ex_hwnds = {int(h) for h in exclude_hwnds if h}
        out: List[WindowInfo] = []
        try:
            raw_wins = self._window_enumerator(include_minimized=True)
        except TypeError:
            raw_wins = self._window_enumerator()
        for w in raw_wins:
            if int(w.pid) in ex_pids or int(w.hwnd) in ex_hwnds:
                continue
            out.append(w)
        return out

    def search_running(self, query: str = "", *, exclude_hwnds: Iterable[int] = ()) -> List[AppCandidate]:
        wins = self.running_windows(exclude_hwnds=exclude_hwnds)
        by_key: Dict[str, List[WindowInfo]] = {}
        for w in wins:
            k = (w.exe_name or w.display_app_name or w.title).lower()
            by_key.setdefault(k, []).append(w)

        cands: List[AppCandidate] = []
        for k, group in by_key.items():
            rep = group[0]
            label = rep.display_app_name or (Path(rep.exe_name).stem if rep.exe_name else rep.title[:32])
            if query:
                s_name, r_name = _similarity_score(query, label)
                s_exe, r_exe = _similarity_score(query, Path(rep.exe_name).stem) if rep.exe_name else (0.0, "")
                s_ttl = 0.0
                r_ttl = ""
                for w in group:
                    st, rt = _similarity_score(query, w.title)
                    if st > s_ttl:
                        s_ttl, r_ttl = st, f"title:{rt}"
                score, reason = max((s_name, r_name), (s_exe, f"exe:{r_exe}"), (s_ttl, r_ttl), key=lambda x: x[0])
                if score < 0.56:
                    continue
            else:
                score, reason = 0.5, "running"
            cands.append(
                AppCandidate(
                    name=label,
                    source="running",
                    exe_name=rep.exe_name,
                    exe_path=rep.exe_path,
                    installed=False,
                    running=True,
                    hwnds=tuple(int(w.hwnd) for w in group),
                    window_titles=tuple(w.title for w in group),
                    minimized=all(bool(w.is_minimized) for w in group),
                    match_score=score,
                    match_reason=reason,
                )
            )
        cands.sort(key=lambda c: (-c.match_score, c.name.casefold()))
        return cands

    def search_apps(
        self,
        query: str = "",
        *,
        source_filter: str = "",
        limit: int = 10,
        exclude_hwnds: Iterable[int] = (),
    ) -> List[AppCandidate]:
        """Unified search across running windows, Start Apps, Desktop/Start Menu shortcuts & Registry."""
        installed = self.get_installed()
        wins = self.running_windows(exclude_hwnds=exclude_hwnds)
        win_by_exe: Dict[str, List[WindowInfo]] = {}
        for w in wins:
            if w.exe_name:
                win_by_exe.setdefault(w.exe_name.lower(), []).append(w)

        merged: Dict[str, AppCandidate] = {}
        for e in installed:
            if source_filter and e.source != source_filter:
                continue
            if query:
                s_name, r_name = _similarity_score(query, e.name)
                s_exe, r_exe = _similarity_score(query, Path(e.exe_name).stem) if e.exe_name else (0.0, "")
                score, reason = (s_name, r_name) if s_name >= s_exe else (s_exe, f"exe:{r_exe}")
                if score < 0.56:
                    continue
            else:
                score, reason = 0.4, e.source

            matched_wins = win_by_exe.get(e.exe_name.lower(), []) if e.exe_name else []
            if not matched_wins and wins:
                # Match StartApp display name to running window display name
                nk = norm_key(_EDITION_SUFFIX_RE.sub("", e.name))
                matched_wins = [w for w in wins if nk and (norm_key(w.display_app_name) == nk)]

            # Deduplicate by executable or normalized base name, keeping highest score & richest launch target
            dedup_key = e.exe_name.lower() if e.exe_name else norm_key(_EDITION_SUFFIX_RE.sub("", e.name))
            cand = AppCandidate(
                name=e.name,
                source=e.source,
                app_id=e.app_id,
                exe_name=e.exe_name,
                exe_path=e.exe_path,
                launch_target=e.launch_target,
                installed=True,
                running=bool(matched_wins),
                hwnds=tuple(int(w.hwnd) for w in matched_wins),
                window_titles=tuple(w.title for w in matched_wins),
                minimized=bool(matched_wins) and all(bool(w.is_minimized) for w in matched_wins),
                match_score=score + (0.03 if matched_wins else 0.0) + (0.01 if e.source == "start_apps" else 0.0),
                match_reason=reason,
            )
            prev = merged.get(dedup_key)
            if prev is None or cand.match_score > prev.match_score:
                merged[dedup_key] = cand

        # Also include currently running apps that didn't match an installed entry
        if not source_filter:
            for rc in self.search_running(query, exclude_hwnds=exclude_hwnds):
                dk = rc.exe_name.lower() if rc.exe_name else norm_key(rc.name)
                if dk not in merged:
                    merged[dk] = rc

        # Sort by match score, then running first, then name
        ranked = sorted(
            merged.values(),
            key=lambda c: (-round(c.match_score, 3), 0 if c.running else 1, c.name.casefold()),
        )
        return ranked[: max(1, int(limit))]

    def dynamic_hotwords(
        self,
        *,
        screen_words: Sequence[str] = (),
        exclude_hwnds: Iterable[int] = (),
        limit: int = 48,
    ) -> List[str]:
        """Collect live dynamic hotwords from installed apps, open windows, screen text & recent mentions."""
        seen: set[str] = set()
        out: List[str] = []

        def _add(val: str) -> None:
            s = _EDITION_SUFFIX_RE.sub("", (val or "").strip()).strip()
            if not s or len(s) < 2 or len(s) > 28:
                return
            k = norm_key(s)
            if k in seen:
                return
            seen.add(k)
            out.append(s)

        with self._lock:
            for m in reversed(self._recent_mentions):
                _add(m)
        for w in self.running_windows(exclude_hwnds=exclude_hwnds):
            _add(w.display_app_name)
            if w.exe_name:
                _add(Path(w.exe_name).stem)
        for e in self._entries:
            _add(e.name)
            if len(out) >= limit:
                break
        for sw in screen_words:
            _add(sw)
            if len(out) >= limit:
                break
        return out[:limit]

    def phonetic_candidates_for_utterance(
        self,
        utterance: str,
        *,
        exclude_hwnds: Iterable[int] = (),
        limit: int = 6,
    ) -> List[AppCandidate]:
        """Surface installed/running apps that phonetically or lexically resemble tokens in `utterance`.
        Used ONLY as read-only context hints for the LLM — NEVER silently rewrites dictation!
        """
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9+._-]{1,24}|[\u4e00-\u9fff]{2,8}", utterance or "")
        # Also test adjacent English bigrams (e.g. 'anti gravity' -> 'Antigravity')
        eng = re.findall(r"[A-Za-z][A-Za-z0-9]*", utterance or "")
        for i in range(len(eng) - 1):
            tokens.append(eng[i] + eng[i + 1])
        stop = {"打开", "帮我", "一下", "关闭", "切换", "调出", "输入", "查找", "搜索", "点击", "双击", "右键", "滚动", "启动", "看看", "浏览器", "软件", "应用", "窗口", "那个", "刚才", "这个", "open", "the", "my", "to", "and"}
        best: Dict[str, AppCandidate] = {}
        for tok in tokens:
            if norm_key(tok) in stop or len(norm_key(tok)) < 2:
                continue
            for cand in self.search_apps(tok, limit=3, exclude_hwnds=exclude_hwnds):
                if cand.match_score < 0.72:
                    continue
                dk = cand.exe_name.lower() or norm_key(cand.name)
                prev = best.get(dk)
                if prev is None or cand.match_score > prev.match_score:
                    best[dk] = cand
        return sorted(best.values(), key=lambda c: -c.match_score)[:limit]

    def launch_app(self, launch_target: str, token: Any = None) -> Tuple[bool, str]:
        """Safely launch an indexed `shell:AppsFolder\\...`, `.lnk`, or `.exe` target (never arbitrary commands)."""
        if token is not None:
            check(token)
        tgt = (launch_target or "").strip()
        if not tgt:
            return False, "缺少启动目标"
        # Ensure the target actually came from our safe catalog or is a valid .lnk / existing .exe
        allowed_prefixes = ("shell:AppsFolder\\",)
        is_apps_folder = tgt.startswith(allowed_prefixes)
        is_lnk = tgt.lower().endswith(".lnk") and Path(tgt).is_file()
        is_exe = tgt.lower().endswith(".exe") and Path(tgt).is_file() and not _BLOCKED_EXE_STEMS.match(Path(tgt).stem)
        if not (is_apps_folder or is_lnk or is_exe):
            return False, f"已拒绝非法或不存在的启动目标：{tgt[:80]}"
        if ctypes.windll is None:
            return False, "非 Windows 平台不支持启动"
        execute = ctypes.windll.shell32.ShellExecuteW
        execute.restype = wintypes.HINSTANCE
        rc = int(execute(None, "open", tgt, None, None, 1) or 0)
        if rc <= 32:
            return False, f"ShellExecuteW 启动失败（code={rc}）"
        return True, f"launched:{tgt}"


def _is_same_pid(hwnd: int, expected_pid: int) -> bool:
    if not hasattr(ctypes, "windll") or not hwnd:
        return False
    api = ctypes.windll.user32
    wh = wintypes.HWND(int(hwnd))
    if not api.IsWindow(wh):
        return False
    if not expected_pid:
        return True
    actual_pid = wintypes.DWORD(0)
    api.GetWindowThreadProcessId(wh, ctypes.byref(actual_pid))
    return int(actual_pid.value) == int(expected_pid)


def get_window_rect(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    if not hasattr(ctypes, "windll") or not hwnd:
        return None
    rc = wintypes.RECT()
    if not ctypes.windll.user32.GetWindowRect(wintypes.HWND(int(hwnd)), ctypes.byref(rc)):
        return None
    if rc.right <= rc.left or rc.bottom <= rc.top:
        return None
    return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))


def _set_foreground_bypass_lock(wh: wintypes.HWND, target_hwnd: int) -> None:
    """Bring `wh` to top & foreground using documented thread-input attach (ZERO mouse/key injection)."""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    try:
        user32.AllowSetForegroundWindow(ctypes.c_int(-1))  # ASFW_ANY (best effort)
    except Exception:
        pass

    user32.SetForegroundWindow(wh)
    if int(user32.GetForegroundWindow() or 0) == target_hwnd:
        return

    fg = user32.GetForegroundWindow()
    cur_tid = int(kernel32.GetCurrentThreadId())
    fg_tid = int(user32.GetWindowThreadProcessId(fg, None)) if fg else 0
    tgt_tid = int(user32.GetWindowThreadProcessId(wh, None))
    attached: List[int] = []
    try:
        for tid in (fg_tid, tgt_tid):
            if tid and tid != cur_tid and tid not in attached:
                if user32.AttachThreadInput(cur_tid, tid, True):
                    attached.append(tid)
        # Pulse Z-order only when target is not already topmost, so we never strip WS_EX_TOPMOST
        ex_style = int(user32.GetWindowLongW(wh, -20))  # GWL_EXSTYLE
        flags = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
        if not (ex_style & 0x00000008):  # WS_EX_TOPMOST
            user32.SetWindowPos(wh, wintypes.HWND(-1), 0, 0, 0, 0, flags)
            user32.SetWindowPos(wh, wintypes.HWND(-2), 0, 0, 0, 0, flags)
        user32.BringWindowToTop(wh)
        user32.SetForegroundWindow(wh)
    finally:
        for tid in reversed(attached):
            try:
                user32.AttachThreadInput(cur_tid, tid, False)
            except Exception:
                pass


def activate_window_hwnd(hwnd: int, pid: int, token: Any = None, *, timeout_s: float = 1.5) -> bool:
    """Restore & bring a specific window to the ACTUAL foreground WITHOUT touching the user's mouse."""
    if token is not None:
        check(token)
    if not _is_same_pid(hwnd, pid):
        return False
    api = ctypes.windll.user32
    wh = wintypes.HWND(int(hwnd))
    target_hwnd = int(hwnd)
    if api.IsIconic(wh):
        api.ShowWindow(wh, 9)  # SW_RESTORE
    if token is not None:
        check(token)
    if int(api.GetForegroundWindow() or 0) != target_hwnd:
        _set_foreground_bypass_lock(wh, target_hwnd)
    deadline = time.monotonic() + timeout_s
    retried_attach = False
    while time.monotonic() < deadline:
        if token is not None:
            check(token)
        if not _is_same_pid(hwnd, pid):
            return False
        if int(api.GetForegroundWindow() or 0) == target_hwnd and not api.IsIconic(wh) and api.IsWindowVisible(wh):
            return True
        if not retried_attach and (deadline - time.monotonic()) < timeout_s * 0.5:
            retried_attach = True
            _set_foreground_bypass_lock(wh, target_hwnd)
        if token is not None:
            token.wait(0.05)
        else:
            time.sleep(0.05)
    # Honest result: NEVER claim "activated" when the window remained behind another window!
    return bool(
        int(api.GetForegroundWindow() or 0) == target_hwnd
        and api.IsWindowVisible(wh)
        and not api.IsIconic(wh)
    )


def minimize_window_hwnd(hwnd: int, pid: int) -> bool:
    if not _is_same_pid(hwnd, pid):
        return False
    ctypes.windll.user32.ShowWindowAsync(wintypes.HWND(int(hwnd)), 6)  # SW_MINIMIZE
    return True


def close_window_hwnd(hwnd: int, pid: int, token: Any = None, *, timeout_s: float = 1.5) -> Tuple[bool, str]:
    """Politely close a window via WM_CLOSE (ZERO mouse injection, ZERO process force-kill).

    Returns `(closed, status)` where status is one of:
    - `"closed"`: window handle is gone.
    - `"prompted"`: same-PID modal/owned popup appeared (e.g. unsaved changes prompt).
    - `"still_open"`: window ignored WM_CLOSE or hid to tray.
    - `"not_found"`: invalid hwnd or pid mismatch.
    - `"blocked_self"`: refused to close Live Pilot's own process window.
    """
    if token is not None:
        check(token)
    if not _is_same_pid(hwnd, pid):
        return False, "not_found"
    api = ctypes.windll.user32
    actual_pid = wintypes.DWORD(0)
    api.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(actual_pid))
    if int(actual_pid.value) == os.getpid():
        return False, "blocked_self"
    wh = wintypes.HWND(int(hwnd))
    if api.IsIconic(wh):
        api.ShowWindow(wh, 9)  # SW_RESTORE so user sees any unsaved-changes dialog
    api.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    api.PostMessageW.restype = wintypes.BOOL
    posted = bool(api.PostMessageW(wh, 0x0010, 0, 0))  # WM_CLOSE
    if not posted:
        return False, "post_failed"
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if token is not None:
            check(token)
        if not api.IsWindow(wh):
            return True, "closed"
        fg = int(api.GetForegroundWindow() or 0)
        if fg and fg != int(hwnd):
            fg_pid = wintypes.DWORD(0)
            api.GetWindowThreadProcessId(wintypes.HWND(fg), ctypes.byref(fg_pid))
            if int(fg_pid.value) == int(actual_pid.value):
                # Same process popped up a dialog (e.g. Save/Confirm) or switched owner window
                return False, "prompted"
        if token is not None:
            token.wait(0.05)
        else:
            time.sleep(0.05)
    if not api.IsWindow(wh):
        return True, "closed"
    return False, "still_open"
