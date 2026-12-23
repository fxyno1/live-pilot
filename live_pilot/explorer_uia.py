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
import queue
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .doc_actions import ExplorerItem

_WORKER_PS_PATH = Path(__file__).with_name("explorer_uia_worker.ps1")
_READ_ONLY_CMDS = frozenset({"inspect_explorer", "uia_inspect_window", "uia_find_text"})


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

    def _read_line_with_timeout(self, proc: subprocess.Popen[str], timeout_s: float) -> str:
        assert proc.stdout is not None
        box: queue.SimpleQueue[Any] = queue.SimpleQueue()

        def _reader() -> None:
            try:
                box.put(proc.stdout.readline())
            except Exception as exc:
                box.put(exc)

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        try:
            item = box.get(timeout=max(0.5, float(timeout_s)))
        except queue.Empty:
            raise TimeoutError("uia_worker_timeout")
        if isinstance(item, Exception):
            raise item
        return str(item or "")

    def call(self, payload: Dict[str, Any], *, timeout_s: float = 8.0) -> Dict[str, Any]:
        cmd = str(payload.get("cmd", ""))
        is_read_only = cmd in _READ_ONLY_CMDS
        max_attempts = 2 if is_read_only else 1
        req_line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._lock:
            for attempt in range(max_attempts):
                self._ensure_started_locked()
                assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
                proc = self._proc
                wrote = False
                try:
                    proc.stdin.write(req_line)
                    proc.stdin.flush()
                    wrote = True
                    resp_line = self._read_line_with_timeout(proc, timeout_s)
                    if not resp_line:
                        raise RuntimeError("UIA/Explorer worker closed stdout")
                    return json.loads(resp_line)
                except TimeoutError:
                    self._close_locked()
                    if is_read_only:
                        if attempt + 1 < max_attempts:
                            continue
                        return {"ok": False, "error": "uia_worker_timeout"}
                    # NEVER retry a mutating UIA operation whose outcome is unknown!
                    return {"ok": False, "error": "uia_worker_timeout", "outcome_unknown": wrote}
                except Exception as exc:
                    self._close_locked()
                    if is_read_only and attempt + 1 < max_attempts:
                        continue
                    if not is_read_only and wrote:
                        return {"ok": False, "error": "uia_worker_unknown", "outcome_unknown": True, "detail": str(exc)[:160]}
                    raise
        raise RuntimeError("UIA/Explorer worker unreachable")

    @staticmethod
    def _with_binding(payload: Dict[str, Any], *, expected_class: str = "", expected_exe: str = "") -> Dict[str, Any]:
        if expected_class:
            payload["expected_class"] = expected_class
        if expected_exe:
            payload["expected_exe"] = expected_exe
        return payload

    def inspect_explorer(self, hwnd: int, pid: int, *, expected_class: str = "", expected_exe: str = "") -> ExplorerSnapshot:
        res = self.call(self._with_binding(
            {"cmd": "inspect_explorer", "hwnd": int(hwnd), "pid": int(pid)},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))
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

    def select_item(self, hwnd: int, pid: int, name: str, stem: str = "", *, expected_class: str = "", expected_exe: str = "") -> Dict[str, Any]:
        return self.call(self._with_binding(
            {"cmd": "uia_select_item", "hwnd": int(hwnd), "pid": int(pid), "name": name, "stem": stem},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))

    def invoke_control(self, hwnd: int, pid: int, name: str, *, expected_class: str = "", expected_exe: str = "") -> Dict[str, Any]:
        return self.call(self._with_binding(
            {"cmd": "uia_invoke_control", "hwnd": int(hwnd), "pid": int(pid), "name": name},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))

    def scroll(self, hwnd: int, pid: int, direction: str, *, expected_class: str = "", expected_exe: str = "") -> Dict[str, Any]:
        dir_tok = "up" if direction in ("上", "up") else "down"
        return self.call(self._with_binding(
            {"cmd": "uia_scroll", "hwnd": int(hwnd), "pid": int(pid), "direction": dir_tok},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))

    def set_value(
        self,
        hwnd: int,
        pid: int,
        value: str,
        *,
        no_overwrite: bool = True,
        expected_class: str = "",
        expected_exe: str = "",
    ) -> Dict[str, Any]:
        return self.call(self._with_binding(
            {"cmd": "uia_set_value", "hwnd": int(hwnd), "pid": int(pid), "value": value, "no_overwrite": bool(no_overwrite)},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))

    def navigate_explorer(self, hwnd: int, pid: int, path: str, *, expected_class: str = "", expected_exe: str = "") -> Dict[str, Any]:
        return self.call(self._with_binding(
            {"cmd": "explorer_navigate", "hwnd": int(hwnd), "pid": int(pid), "path": path},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))

    def find_text(self, hwnd: int, pid: int, query: str, *, expected_class: str = "", expected_exe: str = "") -> Dict[str, Any]:
        """Locate text inside an editor/browser via UIA TextPattern + ScrollIntoView."""
        return self.call(self._with_binding(
            {"cmd": "uia_find_text", "hwnd": int(hwnd), "pid": int(pid), "query": query},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))

    def inspect_window(self, hwnd: int, pid: int, query: str = "", *, expected_class: str = "", expected_exe: str = "") -> Dict[str, Any]:
        """Inspect UIA state (editable text, control clues, scrollability, optional control bbox)."""
        return self.call(self._with_binding(
            {"cmd": "uia_inspect_window", "hwnd": int(hwnd), "pid": int(pid), "query": query},
            expected_class=expected_class,
            expected_exe=expected_exe,
        ))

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
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
        for s in (proc.stdout, proc.stderr):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._close_locked()
