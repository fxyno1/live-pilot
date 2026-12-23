"""
Persistent PowerShell Worker for Windows Explorer item identity & UI Automation (UIA).

Operates strictly on the bound `(hwnd, pid)` in the **background** WITHOUT:
- `SendInput`
- `SetCursorPos`
- `SetForegroundWindow`
- Clipboard hijacking
- Extra pip packages (uses built-in `Shell.Application` + `UIAutomationClient`!).
"""

from __future__ import annotations

import json
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .doc_actions import ExplorerItem

_WORKER_PS_PATH = Path(__file__).with_name("explorer_uia_worker.ps1")


@dataclass(frozen=True)
class ExplorerSnapshot:
    ok: bool
    is_explorer: bool
    folder_path: str = ""
    items: Tuple[ExplorerItem, ...] = ()
    selected_items: Tuple[ExplorerItem, ...] = ()
    error: str = ""
    client_size: Optional[Tuple[int, int]] = None


class ExplorerUiaWorker:
    """Thread-safe persistent PowerShell worker for Explorer COM & UIA background control."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None

    def _ensure_started_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._close_locked()
        if not _WORKER_PS_PATH.is_file():
            raise RuntimeError(f"缺少 UIA 工作脚本: {_WORKER_PS_PATH}")
        proc = subprocess.Popen(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(_WORKER_PS_PATH),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert proc.stdout is not None
        ready_line = proc.stdout.readline()
        if not ready_line:
            err = proc.stderr.read() if proc.stderr else ""
            proc.kill()
            raise RuntimeError(f"UIA/Explorer 工作进程启动失败: {err.strip()[:240]}")
        ready = json.loads(ready_line)
        if not ready.get("ready"):
            proc.kill()
            raise RuntimeError(f"UIA/Explorer 不可用: {ready}")
        self._proc = proc

    def call(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        req_line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            for attempt in range(2):
                self._ensure_started_locked()
                assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
                try:
                    self._proc.stdin.write(req_line)
                    self._proc.stdin.flush()
                    resp_line = self._proc.stdout.readline()
                    if not resp_line:
                        raise RuntimeError("UIA/Explorer worker closed stdout")
                    return json.loads(resp_line)
                except Exception:
                    self._close_locked()
                    if attempt == 1:
                        raise
        raise RuntimeError("UIA/Explorer worker unreachable")

    def inspect_explorer(self, hwnd: int, pid: int) -> ExplorerSnapshot:
        res = self.call({"cmd": "inspect_explorer", "hwnd": int(hwnd), "pid": int(pid)})
        if not res.get("ok"):
            return ExplorerSnapshot(
                ok=False,
                is_explorer=bool(res.get("is_explorer", False)),
                error=str(res.get("error", "inspect_failed")),
            )
        items: List[ExplorerItem] = []
        selected: List[ExplorerItem] = []
        for raw in res.get("items") or []:
            bc = raw.get("bbox_client")
            bs = raw.get("bbox_screen")
            it = ExplorerItem(
                name=str(raw.get("name", "")),
                path=str(raw.get("path", "")),
                is_folder=bool(raw.get("is_folder", False)),
                is_link=bool(raw.get("is_link", False)),
                ext=str(raw.get("ext", "")),
                size_bytes=int(raw.get("size_bytes") or 0),
                bbox_client=tuple(int(v) for v in bc) if isinstance(bc, list) and len(bc) == 4 else None,
                bbox_screen=tuple(int(v) for v in bs) if isinstance(bs, list) and len(bs) == 4 else None,
                selected=bool(raw.get("selected", False)),
            )
            items.append(it)
            if it.selected:
                selected.append(it)
        cs = res.get("client_size")
        return ExplorerSnapshot(
            ok=True,
            is_explorer=True,
            folder_path=str(res.get("folder_path", "")),
            items=tuple(items),
            selected_items=tuple(selected),
            client_size=(int(cs[0]), int(cs[1])) if isinstance(cs, list) and len(cs) == 2 else None,
        )

    def select_item(self, hwnd: int, pid: int, name: str, stem: str = "") -> Dict[str, Any]:
        return self.call({"cmd": "uia_select_item", "hwnd": int(hwnd), "pid": int(pid), "name": name, "stem": stem})

    def invoke_control(self, hwnd: int, pid: int, name: str) -> Dict[str, Any]:
        return self.call({"cmd": "uia_invoke_control", "hwnd": int(hwnd), "pid": int(pid), "name": name})

    def scroll(self, hwnd: int, pid: int, direction: str) -> Dict[str, Any]:
        dir_tok = "up" if direction in ("上", "up") else "down"
        return self.call({"cmd": "uia_scroll", "hwnd": int(hwnd), "pid": int(pid), "direction": dir_tok})

    def set_value(self, hwnd: int, pid: int, value: str) -> Dict[str, Any]:
        return self.call({"cmd": "uia_set_value", "hwnd": int(hwnd), "pid": int(pid), "value": value})

    def navigate_explorer(self, hwnd: int, pid: int, path: str) -> Dict[str, Any]:
        return self.call({"cmd": "explorer_navigate", "hwnd": int(hwnd), "pid": int(pid), "path": path})

    def find_text(self, hwnd: int, pid: int, query: str) -> Dict[str, Any]:
        """Locate text inside an editor/browser via UIA TextPattern + ScrollIntoView."""
        return self.call({"cmd": "uia_find_text", "hwnd": int(hwnd), "pid": int(pid), "query": query})

    def inspect_window(self, hwnd: int, pid: int, query: str = "") -> Dict[str, Any]:
        """Inspect UIA state (editable text, focus, scrollability, optional control bbox)."""
        return self.call({"cmd": "uia_inspect_window", "hwnd": int(hwnd), "pid": int(pid), "query": query})

    def _close_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.write('{"cmd":"quit"}\n')
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.5)
        except Exception:
            proc.kill()
        for s in (proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()
