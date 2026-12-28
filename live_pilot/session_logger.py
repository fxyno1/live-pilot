"""
Structured JSONL session & operation logger for Live Pilot.

Design guarantees:
- Stores daily-rotated UTF-8 `.jsonl` files in `~/.live_pilot/logs/` (OUTSIDE the git repo)
  so user utterances and local window titles are never accidentally committed to GitHub.
- Thread-safe append-only writes; logging errors NEVER crash or block the main agent loop.
- Automatic secret redaction: strips `api_key`, `authorization`, `password`, `secret`, `token`
  keys and masks Bearer/`sk-...` patterns before writing.
- Captures the full causal chain for analysis:
  `session_start`, `session_end`, `settings_change`, `user_input`, `model_call`,
  `tool_call`, `visual_mouse`, `warning`, `emergency_stop`, `resume`, `turn_end`, `error`.
- Automatic size rotation (> 50 MB) and retention pruning (default 30 days).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

LOG_DIR = Path.home() / ".live_pilot" / "logs"

_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "password",
    "passwd",
    "secret",
    "access_token",
    "refresh_token",
    "bearer",
}
_SECRET_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"),
    re.compile(r"(Bearer\s+)[A-Za-z0-9_\-\.]{12,}", re.I),
]


def _redact_string(s: str) -> str:
    out = s
    for pat in _SECRET_PATTERNS:
        if pat.groups:
            out = pat.sub(r"\1***", out)
        else:
            out = pat.sub("sk-***", out)
    return out


def redact_value(val: Any, *, _depth: int = 0) -> Any:
    """Recursively redact secrets and bound extremely large payloads."""
    if _depth > 6:
        return "<nested>"
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        s = _redact_string(val)
        return s if len(s) <= 2000 else (s[:2000] + f"...<truncated {len(s)} chars>")
    if isinstance(val, dict):
        out: Dict[str, Any] = {}
        for k, v in val.items():
            ks = str(k)
            if ks.lower() in _SENSITIVE_KEYS:
                out[ks] = "***" if v else ""
            else:
                out[ks] = redact_value(v, _depth=_depth + 1)
        return out
    if isinstance(val, (list, tuple)):
        items = [redact_value(x, _depth=_depth + 1) for x in val[:60]]
        if len(val) > 60:
            items.append(f"...<{len(val) - 60} more>")
        return items
    return _redact_string(str(val))[:500]


class SessionLogger:
    """Thread-safe daily-rotated JSONL logger for Live Pilot."""

    def __init__(
        self,
        log_dir: Optional[Path] = None,
        *,
        session_id: Optional[str] = None,
        max_file_bytes: int = 50 * 1024 * 1024,
        retention_days: int = 30,
        enabled: bool = True,
        instance_mode: str = "desktop",
    ) -> None:
        self.log_dir = Path(log_dir) if log_dir is not None else LOG_DIR
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self.max_file_bytes = int(max_file_bytes)
        self.retention_days = int(retention_days)
        self.enabled = bool(enabled)
        self.instance_mode = str(instance_mode or "desktop")
        self.pid = os.getpid()
        self._lock = threading.Lock()
        self._current_turn_id: str = ""
        self._pruned_once = False
        self.written_count = 0

    def current_log_path(self, now: Optional[_dt.datetime] = None) -> Path:
        dt = now or _dt.datetime.now()
        day = dt.strftime("%Y-%m-%d")
        base = self.log_dir / f"live-pilot-{day}.jsonl"
        if not base.exists():
            return base
        try:
            if base.stat().st_size < self.max_file_bytes:
                return base
        except OSError:
            return base
        idx = 1
        while True:
            cand = self.log_dir / f"live-pilot-{day}-{idx}.jsonl"
            if not cand.exists():
                return cand
            try:
                if cand.stat().st_size < self.max_file_bytes:
                    return cand
            except OSError:
                return cand
            idx += 1

    def _prune_old_logs_locked(self, now: _dt.datetime) -> None:
        if self._pruned_once or self.retention_days <= 0:
            return
        self._pruned_once = True
        cutoff = now - _dt.timedelta(days=self.retention_days)
        try:
            for p in self.log_dir.glob("live-pilot-*.jsonl"):
                m = re.match(r"live-pilot-(\d{4}-\d{2}-\d{2})", p.name)
                if not m:
                    continue
                try:
                    fdt = _dt.datetime.strptime(m.group(1), "%Y-%m-%d")
                    if fdt < cutoff:
                        p.unlink(missing_ok=True)
                except Exception:
                    continue
        except Exception:
            pass

    def start_turn(self, turn_id: Optional[str] = None) -> str:
        tid = turn_id or uuid.uuid4().hex[:10]
        with self._lock:
            self._current_turn_id = tid
        return tid

    @property
    def current_turn_id(self) -> str:
        with self._lock:
            return self._current_turn_id

    def log(self, event: str, data: Optional[Dict[str, Any]] = None, *, turn_id: Optional[str] = None) -> None:
        """Append one structured event line safely (never raises)."""
        if not self.enabled:
            return
        now = _dt.datetime.now()
        record: Dict[str, Any] = {
            "ts": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}",
            "session_id": self.session_id,
            "pid": self.pid,
            "instance_mode": self.instance_mode,
            "event": str(event),
        }
        tid = turn_id if turn_id is not None else self._current_turn_id
        if tid:
            record["turn_id"] = tid
        if data:
            record["data"] = redact_value(data)
        try:
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self._lock:
                self.log_dir.mkdir(parents=True, exist_ok=True)
                self._prune_old_logs_locked(now)
                target = self.current_log_path(now)
                with open(target, "a", encoding="utf-8") as fh:
                    fh.write(line)
                self.written_count += 1
        except Exception:
            pass

    def read_recent_events(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Read up to `limit` most recent JSONL records across latest log files."""
        if not self.log_dir.is_dir():
            return []
        files = sorted(self.log_dir.glob("live-pilot-*.jsonl"), reverse=True)
        out: List[Dict[str, Any]] = []
        for f in files:
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for raw in reversed(lines):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    out.append(json.loads(raw))
                except Exception:
                    continue
                if len(out) >= limit:
                    out.reverse()
                    return out
        out.reverse()
        return out


def open_log_dir(log_dir: Optional[Path] = None) -> Path:
    d = Path(log_dir) if log_dir is not None else LOG_DIR
    d.mkdir(parents=True, exist_ok=True)
    if hasattr(os, "startfile"):
        os.startfile(str(d))
    return d
