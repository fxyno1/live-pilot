"""Explicit user requests to open or show an application, without sending input."""
import ctypes
import json
import re
import subprocess
import time
import unicodedata
from ctypes import wintypes
from functools import lru_cache

from .assistant_local import check
from .observers.pure_visual_pilot import get_window_pid


def key(name):
    name = unicodedata.normalize("NFKC", name).casefold()
    return re.sub(r"[\s·._-]+", "", name)


def app_name(query):
    name = query.strip().strip('「」“”"。！!，, ')
    name = re.sub(r"^(?:一下\s*)?(?:(?:桌面上?|开始菜单里?)(?:的)?\s*)?", "", name)
    name = re.sub(r"(?:的)?(?:快捷方式|图标|应用程序|应用|软件|窗口|程序)$", "", name).strip()
    name = re.sub(r"\.exe$", "", name, flags=re.I)
    if name.endswith("浏览器") and name[:-3].isascii() and name[:-3].strip():
        name = name[:-3]
    return name.strip()


def window_name(label):
    """Map a Start label back to the identities known by the window resolver."""
    from .app_handoff import _APP_ALIASES
    base = re.sub(r"\s+v?\d{2,4}(?:\.\d+)*(?:\s+\((?:x64|x86)\))?$", "", label, flags=re.I)
    words = re.findall(r"[A-Za-z0-9]+", base)
    for candidate in (base, words[-1] if len(words) > 1 and words[0].lower() in ("microsoft", "google") else ""):
        if not candidate:
            continue
        for aliases, _, display, _ in _APP_ALIASES:
            if key(candidate) in {key(n) for n in (*aliases, display)}:
                return display
    return base


@lru_cache(maxsize=1)
def _catalog(period):
    # Only fixed commands. Speech text never enters the shell.
    script = r"""
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$apps = @(Get-StartApps | Select-Object Name,AppID)
$w = New-Object -ComObject WScript.Shell
foreach ($folder in 'DesktopDirectory','CommonDesktopDirectory','Programs','CommonPrograms') {
    $path = [Environment]::GetFolderPath($folder)
    if (!$path) {continue}
    foreach ($link in Get-ChildItem -LiteralPath $path -Filter '*.lnk' -File -Recurse:($folder -like '*Programs') -ErrorAction SilentlyContinue) {
        try {
            $shortcut=$w.CreateShortcut($link.FullName)
            $exe=$shortcut.TargetPath
            if ($exe -notmatch '^[a-z]:\\.*\.exe$') {continue}
            $stem=[IO.Path]::GetFileNameWithoutExtension($exe)
            if ($stem -match '^(cmd|powershell|pwsh|wscript|cscript|rundll32|mshta|shutdown|unins.*|regedit|msiexec)$') {continue}
            $apps += [pscustomobject]@{Name=$link.BaseName;AppID=$link.FullName;Exe=$stem;Path=$exe;Args=$shortcut.Arguments.GetHashCode()}
        } catch {}
    }
}
ConvertTo-Json -Compress -InputObject $apps
"""
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
        capture_output=True, encoding='utf-8', errors='replace', timeout=12,
        creationflags=subprocess.CREATE_NO_WINDOW, check=True,
    )
    return json.loads(result.stdout)


def installed_apps():
    return _catalog(int(time.monotonic() // 60))


@lru_cache(maxsize=4096)
def phonetic(word):
    import jellyfish
    if re.search(r"[\u3400-\u9fff]", word):
        from pypinyin import lazy_pinyin
        return "zh:" + "-".join(lazy_pinyin(word))
    if not word.isascii() or not word.isalpha() or len(word) < 3:
        return ""
    return "en:" + re.sub("^[AEIOU]", "V", jellyfish.metaphone(word))


def sounds_similar(left, right):
    import jellyfish
    a, b = key(left), key(right)
    if not a or not b or a == b or abs(len(a)-len(b)) > 2:
        return False
    if min(len(a),len(b)) < 2 or jellyfish.damerau_levenshtein_distance(a,b) > 2:
        return False
    return bool(phonetic(a)) and phonetic(a) == phonetic(b)


def match_apps(query, rows):
    """Prefer exact product names, then edition-free names, then individual words."""
    wanted = key(app_name(query))
    if not wanted:
        return {}
    ranked = {}
    for row in rows:
        name, ident = row.get("Name", ""), row.get("AppID")
        if not ident or re.search(r"卸载|uninstall|unins\d|shutdown|关机|移除|unins000", name, re.I):
            continue
        base = re.sub(r"\s+v?\d{2,4}(?:\.\d+)*(?:\s+\((?:x64|x86)\))?$", "", name, flags=re.I)
        words = re.findall(r"[A-Za-z0-9]+",base)
        variants = [name,base,row.get("Exe","")]
        if len(words) > 1:
            variants.append("".join(w[0] for w in words[:-1]) + words[-1])
            variants.extend([words[-1], "".join(w[0] for w in words)])
        rank = next((i for i,v in enumerate(variants) if key(v)==wanted),None)
        if rank is None:
            if not any(sounds_similar(wanted,v) for v in variants if v):
                continue
            rank = 6
        ranked.setdefault((rank, ident.lower().endswith(".lnk")), {})[ident] = name
    if not ranked:
        return {}
    best = ranked[min(ranked)]
    # Identical shortcut labels from several profiles can reference one executable.
    if len(best) > 1 and all(k.endswith(".lnk") for k in best):
        if len({(row.get("Path"), row.get("Args")) for row in rows if row["AppID"] in best}) == 1 and all(
                row.get("Path") for row in rows if row["AppID"] in best):
            first = next(iter(best))
            return {first:best[first]}
    return best


def find_installed(query):
    rows = installed_apps()
    found = match_apps(query, rows)
    if not found:
        # Reuse the same multilingual application names as window routing.
        from .app_handoff import _APP_ALIASES
        for aliases, _, display, _ in _APP_ALIASES:
            if key(query) in {key(n) for n in (*aliases,display)}:
                for name in (display,*aliases):
                    found = match_apps(name,rows)
                    if found:
                        break
                break
    return found


def launch_installed(app_id, token):
    execute = ctypes.windll.shell32.ShellExecuteW
    execute.restype = wintypes.HINSTANCE
    check(token)
    target = app_id if app_id.lower().endswith('.lnk') else 'shell:AppsFolder\\' + app_id
    result = execute(None, 'open', target, None, None, 1)
    return (result or 0) > 32


def show_window(win, token):
    api = ctypes.windll.user32
    hwnd = wintypes.HWND(win.hwnd)
    check(token)
    if get_window_pid(win.hwnd) != win.pid:
        return False
    if api.IsIconic(hwnd):
        api.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
    check(token)
    if api.GetForegroundWindow() != win.hwnd:
        api.SetForegroundWindow(hwnd)
    deadline = time.monotonic() + 1.2
    while time.monotonic() < deadline:
        check(token)
        if get_window_pid(win.hwnd) != win.pid:
            return False
        if api.GetForegroundWindow() == win.hwnd and not api.IsIconic(hwnd) and api.IsWindowVisible(hwnd):
            return True
        token.wait(0.05)
    return False

