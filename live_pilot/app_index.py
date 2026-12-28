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
_LEADING_CMD_RE = re.compile(
    r"^(?:请|帮我|给我|帮忙|麻烦|现在|马上|立刻|先|再|然后|把|将|一下|\s)*"
    r"(?:打开|启动|开启|运行|关闭|关掉|退出|关一下|切到|切换到|切换|调出|显示|恢复|还原|置前|最小化|查找|搜索|查一下|看看|点一下|点击|双击|右键)?\s*"
    r"(?:一下\s*)?(?:(?:桌面上?|开始菜单里?|电脑上的?|电脑里的?|我刚装的?|刚才那个|那个|这个)(?:的)?\s*)*"
)
_PHONETIC_STOPWORDS = frozenset({
    "and", "for", "the", "with", "from", "into", "that", "this", "your",
    "app", "apps", "pro", "all", "new", "one", "set", "get", "run", "use",
    "web", "win", "x64", "x86", "bit", "user", "tool", "tools", "file",
})


def norm_key(name: str) -> str:
    raw = "".join(ch for ch in str(name or "") if unicodedata.category(ch) != "Cf")
    s = unicodedata.normalize("NFKC", raw).casefold()
    return re.sub(r"[\s·._:/\\-]+", "", s)


def strip_app_wrapper(query: str) -> str:
    s = (query or "").strip().strip('「」『』《》"\'“”‘’。！!，,？? ')
    s = _LEADING_CMD_RE.sub("", s)
    s = re.sub(r"(?:的)?(?:快捷方式|图标|应用程序|应用|软件|窗口|程序|一下)$", "", s).strip()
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
            if not ck or ck in _PHONETIC_STOPWORDS:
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
    alt_names: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AppCandidate:
    name: str
    source: str
    app_id: str = ""
    exe_name: str = ""
    exe_path: str = ""
    launch_target: str = ""
    alt_launch_targets: Tuple[str, ...] = ()
    alt_names: Tuple[str, ...] = ()
    installed: bool = True
    running: bool = False
    hwnds: Tuple[int, ...] = ()
    window_titles: Tuple[str, ...] = ()
    minimized: bool = False
    match_score: float = 0.0
    match_reason: str = ""

    def to_compact_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            "name": self.name,
            "source": self.source,
            "app_id": self.app_id,
            "exe": self.exe_name,
            "installed": self.installed,
            "running": self.running,
            "hwnds": list(self.hwnds[:5]),
            "titles": [t[:48] for t in self.window_titles[:3]],
            "minimized": self.minimized,
            "score": round(self.match_score, 3),
            "reason": self.match_reason,
        }
        if not self.running and self.launch_target:
            d["launch_target"] = self.launch_target
            if self.alt_launch_targets:
                d["alt_targets"] = list(self.alt_launch_targets[:3])
        return d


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
                $alts = @()
                if ($sc.Description) { $alts += [string]$sc.Description }
                try {
                    if (Test-Path -LiteralPath $exe) {
                        $vi = [System.Diagnostics.FileVersionInfo]::GetVersionInfo($exe)
                        if ($vi.FileDescription) { $alts += [string]$vi.FileDescription }
                        if ($vi.ProductName) { $alts += [string]$vi.ProductName }
                    }
                } catch {}
                [void]$items.Add([pscustomobject]@{
                    Name = [string]$ln.BaseName
                    AppID = [string]$ln.FullName
                    Source = $f.s
                    Exe = ($stem + '.exe').ToLowerInvariant()
                    Path = $exe
                    Launch = [string]$ln.FullName
                    ArgsHash = [int]([string]$sc.Arguments).GetHashCode()
                    Mtime = $mt
                    AltNames = $alts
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
        raw_alts = row.get("AltNames") or []
        alts_clean: List[str] = []
        if isinstance(raw_alts, list):
            for a in raw_alts:
                s = str(a or "").strip()
                if s and 2 <= len(s) <= 48 and norm_key(s) != norm_key(name) and s not in alts_clean:
                    alts_clean.append(s)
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
                alt_names=tuple(alts_clean[:4]),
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
                loaded: List[InstalledAppEntry] = []
                for r in rows:
                    if not isinstance(r, dict):
                        continue
                    alts = r.get("alt_names") or ()
                    loaded.append(
                        InstalledAppEntry(
                            name=str(r.get("name") or ""),
                            app_id=str(r.get("app_id") or ""),
                            source=str(r.get("source") or "start_apps"),
                            exe_name=str(r.get("exe_name") or ""),
                            exe_path=str(r.get("exe_path") or ""),
                            launch_target=str(r.get("launch_target") or ""),
                            args_hash=int(r.get("args_hash") or 0),
                            mtime=float(r.get("mtime") or 0.0),
                            alt_names=tuple(str(x) for x in alts) if isinstance(alts, (list, tuple)) else (),
                        )
                    )
                self._entries = loaded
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

    def search_running(
        self,
        query: str = "",
        *,
        exclude_hwnds: Iterable[int] = (),
        preloaded_windows: Optional[Sequence[WindowInfo]] = None,
    ) -> List[AppCandidate]:
        wins = list(preloaded_windows) if preloaded_windows is not None else self.running_windows(exclude_hwnds=exclude_hwnds)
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
        preloaded_windows: Optional[Sequence[WindowInfo]] = None,
    ) -> List[AppCandidate]:
        """Unified search across running windows, Start Apps, Desktop/Start Menu shortcuts & Registry."""
        installed = self.get_installed()
        wins = list(preloaded_windows) if preloaded_windows is not None else self.running_windows(exclude_hwnds=exclude_hwnds)
        win_by_exe: Dict[str, List[WindowInfo]] = {}
        for w in wins:
            if w.exe_name:
                win_by_exe.setdefault(w.exe_name.lower(), []).append(w)

        # Pre-index known exe names by normalized base product name so `start_apps` entries
        # (which have empty exe_name) merge cleanly with their matching `.lnk` / `registry` records
        # WITHOUT collapsing distinct products or versions (e.g. "Antigravity" vs "Antigravity IDE").
        base_to_exe: Dict[str, Tuple[str, str]] = {}
        exe_to_rich_base: Dict[str, str] = {}
        for e in installed:
            bk = norm_key(_EDITION_SUFFIX_RE.sub("", e.name))
            if e.exe_name and bk:
                base_to_exe.setdefault(bk, (e.exe_name.lower(), e.exe_path))
                stem_k = norm_key(Path(e.exe_name).stem)
                if bk != stem_k and e.args_hash == 0:
                    exe_to_rich_base.setdefault(e.exe_name.lower(), bk)

        merged: Dict[str, AppCandidate] = {}
        alt_targets_map: Dict[str, List[str]] = {}
        for e in installed:
            if source_filter and e.source != source_filter:
                continue
            bk = norm_key(_EDITION_SUFFIX_RE.sub("", e.name))
            eff_exe = e.exe_name.lower() if e.exe_name else (base_to_exe.get(bk, ("", ""))[0])
            eff_path = e.exe_path or (base_to_exe.get(bk, ("", ""))[1])
            if query:
                best_pair = _similarity_score(query, e.name)
                if eff_exe:
                    s_exe, r_exe = _similarity_score(query, Path(eff_exe).stem)
                    # Direct display-name match beats exe-only match; `.lnk` shortcuts with extra arguments
                    # targeting a generic host exe (e.g. "Error log" -> notepad.exe) are penalized on exe-only match.
                    exe_weight = 0.72 if e.args_hash != 0 else 0.94
                    s_exe_adj = s_exe * exe_weight
                    if s_exe_adj > best_pair[0]:
                        best_pair = (s_exe_adj, f"exe:{r_exe}")
                for an in e.alt_names:
                    s_alt, r_alt = _similarity_score(query, an)
                    if s_alt * 0.96 > best_pair[0]:
                        best_pair = (s_alt * 0.96, f"alt:{r_alt}")
                score, reason = best_pair
                if score < 0.56:
                    continue
            else:
                score, reason = 0.4, e.source

            matched_wins = win_by_exe.get(eff_exe, []) if eff_exe else []
            if not matched_wins and wins:
                matched_wins = [w for w in wins if bk and (norm_key(w.display_app_name) == bk)]
            # Avoid attaching e.g. Notepad windows to a MariaDB `.lnk` that passes an `.ini` arg to notepad.exe
            if e.args_hash != 0 and eff_exe and bk != norm_key(Path(eff_exe).stem) and not any(bk in norm_key(w.title) for w in matched_wins):
                matched_wins = []

            # Product-level dedup key: preserves distinct editions/versions ("Antigravity" vs "Antigravity IDE",
            # "Calculator" vs "Calculator (Ubuntu-20.04)"), while collapsing duplicate App Paths / Start / Desktop
            # entries of the same product and keeping alternate launch targets.
            if e.args_hash != 0:
                dedup_key = f"{bk}:{e.args_hash}"
            elif eff_exe and bk == norm_key(Path(eff_exe).stem) and eff_exe in exe_to_rich_base:
                dedup_key = exe_to_rich_base[eff_exe]
            else:
                dedup_key = bk or eff_exe

            if e.launch_target:
                al = alt_targets_map.setdefault(dedup_key, [])
                if e.launch_target not in al:
                    al.append(e.launch_target)

            cand = AppCandidate(
                name=e.name,
                source=e.source,
                app_id=e.app_id,
                exe_name=eff_exe,
                exe_path=eff_path,
                launch_target=e.launch_target,
                alt_names=e.alt_names,
                installed=True,
                running=bool(matched_wins),
                hwnds=tuple(int(w.hwnd) for w in matched_wins),
                window_titles=tuple(w.title for w in matched_wins),
                minimized=bool(matched_wins) and all(bool(w.is_minimized) for w in matched_wins),
                match_score=score + (0.03 if matched_wins else 0.0) + (0.01 if e.source == "start_apps" else 0.0),
                match_reason=reason,
            )
            prev = merged.get(dedup_key)
            if prev is None:
                merged[dedup_key] = cand
            else:
                # Keep the higher-scoring / richer-named representative while merging running hwnds & alt names
                choose_new = (
                    cand.match_score > prev.match_score
                    or (
                        abs(cand.match_score - prev.match_score) < 1e-6
                        and len(cand.name) > len(prev.name)
                    )
                )
                winner, loser = (cand, prev) if choose_new else (prev, cand)
                comb_hwnds = tuple(dict.fromkeys((*winner.hwnds, *loser.hwnds)))
                comb_titles = tuple(dict.fromkeys((*winner.window_titles, *loser.window_titles)))
                comb_alts = tuple(dict.fromkeys((*winner.alt_names, *loser.alt_names)))
                merged[dedup_key] = AppCandidate(
                    name=winner.name,
                    source=winner.source,
                    app_id=winner.app_id,
                    exe_name=winner.exe_name or loser.exe_name,
                    exe_path=winner.exe_path or loser.exe_path,
                    launch_target=winner.launch_target or loser.launch_target,
                    alt_names=comb_alts[:4],
                    installed=winner.installed or loser.installed,
                    running=bool(comb_hwnds),
                    hwnds=comb_hwnds,
                    window_titles=comb_titles,
                    minimized=bool(comb_hwnds) and winner.minimized and loser.minimized,
                    match_score=max(winner.match_score, loser.match_score),
                    match_reason=winner.match_reason,
                )

        # Attach preserved alternate launch targets (distinct from primary launch_target)
        for dk, c in list(merged.items()):
            extras = tuple(t for t in alt_targets_map.get(dk, []) if t != c.launch_target)
            if extras:
                merged[dk] = AppCandidate(
                    name=c.name,
                    source=c.source,
                    app_id=c.app_id,
                    exe_name=c.exe_name,
                    exe_path=c.exe_path,
                    launch_target=c.launch_target,
                    alt_launch_targets=extras[:4],
                    alt_names=c.alt_names,
                    installed=c.installed,
                    running=c.running,
                    hwnds=c.hwnds,
                    window_titles=c.window_titles,
                    minimized=c.minimized,
                    match_score=c.match_score,
                    match_reason=c.match_reason,
                )

        # Also include currently running apps that didn't match an installed entry
        if not source_filter:
            existing_exes = {c.exe_name.lower() for c in merged.values() if c.exe_name}
            for rc in self.search_running(query, exclude_hwnds=exclude_hwnds, preloaded_windows=wins):
                dk = norm_key(_EDITION_SUFFIX_RE.sub("", rc.name)) or rc.exe_name.lower()
                if dk not in merged and (not rc.exe_name or rc.exe_name.lower() not in existing_exes):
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
        preloaded_windows: Optional[Sequence[WindowInfo]] = None,
    ) -> List[AppCandidate]:
        """Surface installed/running apps that phonetically or lexically resemble tokens in `utterance`.
        Used ONLY as read-only context hints for the LLM — NEVER silently rewrites dictation!
        """
        raw_utt = (utterance or "").strip()
        # Never surface app phonetic hints during explicit literal dictation (e.g. "输入：age" or "切到记事本，键入：age").
        if re.match(r"^(?:请|帮我|给我)?(?:输入|打字|填入|填写|键入|听写)[:：]", raw_utt):
            return []
        dict_m = re.search(r"(?:^|[，,。；;\s])(?:请|帮我|给我)?(?:输入|打字|填入|填写|键入|听写)[:：]", raw_utt)
        if dict_m is not None:
            raw_utt = raw_utt[:dict_m.start()].strip()
            if not raw_utt:
                return []
        tokens: List[str] = []
        # 1. Stripped full utterance core (handles "关掉微信开发者工具" -> "微信开发者工具" cleanly!)
        stripped = strip_app_wrapper(raw_utt)
        if stripped and len(norm_key(stripped)) >= 2:
            tokens.append(stripped)
        # 2. English tokens + adjacent English bigrams (e.g. 'anti gravity' -> 'antigravity')
        eng = re.findall(r"[A-Za-z][A-Za-z0-9+._-]{1,24}", raw_utt)
        tokens.extend(eng)
        eng_words = re.findall(r"[A-Za-z][A-Za-z0-9]*", raw_utt)
        for i in range(len(eng_words) - 1):
            tokens.append(eng_words[i] + eng_words[i + 1])
        # 3. Chinese spans after stripping leading command verbs & trailing particles
        for zh_span in re.findall(r"[\u4e00-\u9fff]{2,16}", raw_utt):
            core = strip_app_wrapper(zh_span)
            if core and len(core) >= 2:
                tokens.append(core)
                # Also test tail substrings when a Chinese phrase has an unrecognized verb prefix (e.g. 2-char prefix)
                if len(core) >= 4:
                    tokens.append(core[2:])
            elif len(zh_span) >= 2:
                tokens.append(zh_span)

        stop = {
            "打开", "帮我", "一下", "关闭", "关掉", "退出", "切换", "切到", "调出", "输入",
            "查找", "搜索", "点击", "双击", "右键", "滚动", "启动", "看看", "最小化", "恢复",
            "浏览器", "软件", "应用", "窗口", "程序", "那个", "刚才", "这个",
            "open", "close", "switch", "the", "my", "to", "and", "app", "window",
        }
        seen_toks: set[str] = set()
        best: Dict[str, AppCandidate] = {}
        shared_wins: Optional[List[WindowInfo]] = list(preloaded_windows) if preloaded_windows is not None else None
        for tok in tokens:
            nk = norm_key(tok)
            if not nk or nk in stop or len(nk) < 2 or nk in seen_toks:
                continue
            seen_toks.add(nk)
            if shared_wins is None:
                shared_wins = self.running_windows(exclude_hwnds=exclude_hwnds)
            is_short_ascii = len(nk) <= 2 and nk.isascii()
            for cand in self.search_apps(tok, limit=3, exclude_hwnds=exclude_hwnds, preloaded_windows=shared_wins):
                if cand.match_score < 0.72:
                    continue
                if is_short_ascii and not cand.running:
                    cname_k = norm_key(cand.name)
                    if not (cname_k == nk or re.search(rf"(?:^|\b){re.escape(tok.lower())}(?:\b|$)", cand.name.lower())):
                        continue
                dk = norm_key(_EDITION_SUFFIX_RE.sub("", cand.name)) or cand.exe_name.lower()
                prev = best.get(dk)
                if prev is None or cand.match_score > prev.match_score:
                    best[dk] = cand
        return sorted(best.values(), key=lambda c: (-c.match_score, 0 if c.running else 1, c.name.casefold()))[:limit]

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


def get_process_integrity_level(pid: int) -> Optional[int]:
    """Return Windows Token Integrity Level RID (0x2000=Medium, 0x3000=High/Elevated), or None."""
    if not hasattr(ctypes, "windll") or not pid:
        return None
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TOKEN_QUERY = 0x0008
    TokenIntegrityLevel = 25
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not hproc:
        # Access denied on a higher-integrity or protected process itself indicates elevation/UIPI!
        err = int(kernel32.GetLastError() or 0)
        return 0x3000 if err == 5 else None
    htok = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htok)):
            err = int(kernel32.GetLastError() or 0)
            return 0x3000 if err == 5 else None
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(htok, TokenIntegrityLevel, None, 0, ctypes.byref(needed))
        if not needed.value:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(htok, TokenIntegrityLevel, buf, needed.value, ctypes.byref(needed)):
            return None
        # TOKEN_MANDATORY_LABEL starts with SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }
        sid_ptr = ctypes.c_void_p.from_buffer(buf).value
        if not sid_ptr:
            return None
        advapi32.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
        advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
        advapi32.GetSidSubAuthority.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
        cnt_p = advapi32.GetSidSubAuthorityCount(ctypes.c_void_p(sid_ptr))
        if not cnt_p or cnt_p.contents.value == 0:
            return None
        rid_p = advapi32.GetSidSubAuthority(ctypes.c_void_p(sid_ptr), int(cnt_p.contents.value) - 1)
        return int(rid_p.contents.value) if rid_p else None
    except Exception:
        return None
    finally:
        if htok.value:
            kernel32.CloseHandle(htok)
        kernel32.CloseHandle(hproc)


def is_window_elevated(hwnd: int, pid: int = 0) -> bool:
    """True when target window runs at higher Windows integrity level than current Live Pilot process (UIPI)."""
    if not hasattr(ctypes, "windll"):
        return False
    target_pid = int(pid or 0)
    if not target_pid and hwnd:
        dp = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(dp))
        target_pid = int(dp.value)
    if not target_pid or target_pid == os.getpid():
        return False
    cur_lvl = get_process_integrity_level(os.getpid())
    tgt_lvl = get_process_integrity_level(target_pid)
    if cur_lvl is None or tgt_lvl is None:
        return False
    return tgt_lvl > cur_lvl


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


def get_ms_since_last_user_input() -> Optional[float]:
    """Return milliseconds since the last physical keyboard/mouse input via GetLastInputInfo."""
    if not hasattr(ctypes, "windll"):
        return None
    try:
        lii = _LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        now_tick = int(ctypes.windll.kernel32.GetTickCount() & 0xFFFFFFFF)
        delta = (now_tick - int(lii.dwTime)) & 0xFFFFFFFF
        return float(delta)
    except Exception:
        return None


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


def get_foreground_focus_info() -> Dict[str, int]:
    """Inspect current foreground window & focused child control via GetGUIThreadInfo (read-only)."""
    if not hasattr(ctypes, "windll"):
        return {"fg_hwnd": 0, "fg_pid": 0, "focus_hwnd": 0, "caret_hwnd": 0}
    try:
        u = ctypes.windll.user32
        fg = int(u.GetForegroundWindow() or 0)
        if not fg:
            return {"fg_hwnd": 0, "fg_pid": 0, "focus_hwnd": 0, "caret_hwnd": 0}
        pid = wintypes.DWORD(0)
        tid = int(u.GetWindowThreadProcessId(wintypes.HWND(fg), ctypes.byref(pid)) or 0)
        gti = _GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if tid and u.GetGUIThreadInfo(tid, ctypes.byref(gti)):
            return {
                "fg_hwnd": fg,
                "fg_pid": int(pid.value),
                "focus_hwnd": int(gti.hwndFocus or 0),
                "caret_hwnd": int(gti.hwndCaret or 0),
            }
        return {"fg_hwnd": fg, "fg_pid": int(pid.value), "focus_hwnd": 0, "caret_hwnd": 0}
    except Exception:
        return {"fg_hwnd": 0, "fg_pid": 0, "focus_hwnd": 0, "caret_hwnd": 0}
