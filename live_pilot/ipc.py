"""
Local IPC transport connecting multiple thin MCP stdio adapters to the single LivePilotHost:
- Loopback-only 127.0.0.1 ephemeral port + 256-bit per-session random auth token
- Assigns/propagates authenticated caller_id per IPC client so request_id and task ownership are isolated
- Descriptor file ACL restricted to current Windows user (via icacls where available)
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from .host import LivePilotHost


def _restrict_file_to_current_user(path: Path) -> None:
    """Best-effort Windows ACL restriction so only current user can read the IPC token file."""
    user = os.environ.get("USERNAME", "")
    if not user or os.name != "nt":
        return
    try:
        subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(M)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


class HostIPCServer:
    """Loopback NDJSON IPC server owned by the single-instance LivePilotHost."""

    def __init__(self, host: LivePilotHost, descriptor_path: Path) -> None:
        self.host = host
        self.descriptor_path = descriptor_path
        self.token = secrets.token_hex(32)
        self._sock: Optional[socket.socket] = None
        self._port: int = 0
        self._stop_ev = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._conn_seq = 0
        self._seq_lock = threading.Lock()

    @property
    def port(self) -> int:
        return self._port

    def start(self) -> Dict[str, Any]:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._port = int(self._sock.getsockname()[1])
        self._sock.listen(16)
        self._sock.settimeout(0.25)

        self.descriptor_path.parent.mkdir(parents=True, exist_ok=True)
        info = {
            "host": "127.0.0.1",
            "port": self._port,
            "pid": os.getpid(),
            "token": self.token,
        }
        self.descriptor_path.write_text(json.dumps(info, indent=2), encoding="utf-8")
        _restrict_file_to_current_user(self.descriptor_path)

        self._thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._thread.start()
        return {"host": "127.0.0.1", "port": self._port, "pid": os.getpid()}

    def stop(self) -> None:
        self._stop_ev.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            if self.descriptor_path.exists():
                self.descriptor_path.unlink()
        except Exception:
            pass

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_ev.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with self._seq_lock:
                self._conn_seq += 1
                conn_id = f"ipc_conn_{self._conn_seq}"
            t = threading.Thread(target=self._handle_client, args=(conn, conn_id), daemon=True)
            t.start()

    def _handle_client(self, conn: socket.socket, default_conn_id: str) -> None:
        with conn, conn.makefile("r", encoding="utf-8", errors="replace") as f_in, conn.makefile("w", encoding="utf-8") as f_out:
            for line in f_in:
                s = line.strip()
                if not s:
                    continue
                try:
                    req = json.loads(s)
                except Exception as exc:
                    f_out.write(json.dumps({"ok": False, "error": f"bad_json:{exc}"}) + "\n")
                    f_out.flush()
                    continue

                if req.get("token") != self.token:
                    f_out.write(json.dumps({"ok": False, "error": "unauthorized"}) + "\n")
                    f_out.flush()
                    return

                caller_id = str(req.get("caller_id") or default_conn_id)
                method = str(req.get("method", ""))
                params = dict(req.get("params") or {})
                resp = self._dispatch(method, params, caller_id)
                f_out.write(json.dumps({"ok": True, "result": resp}, ensure_ascii=False) + "\n")
                f_out.flush()

    def _dispatch(self, method: str, params: Dict[str, Any], caller_id: str) -> Dict[str, Any]:
        # Only the 7 MCP-facing methods + ping are exposed over IPC;
        # local-only approval / emergency-stop / fault-reset stay strictly inside host process!
        if method == "ping":
            return {"pong": True, "pid": os.getpid(), "caller_id": caller_id}
        if method == "desktop_start_task":
            return self.host.desktop_start_task(
                request_id=str(params.get("request_id", "")),
                goal=str(params.get("goal", "")),
                allowed_apps=list(params.get("allowed_apps") or []),
                policy=str(params.get("policy", "review")),
                source=str(params.get("source", caller_id)),
                caller_id=caller_id,
                goal_spec=params.get("goal_spec"),
            )
        if method == "desktop_get_status":
            return self.host.desktop_get_status(task_id=str(params.get("task_id", "")))
        if method == "desktop_update_task":
            return self.host.desktop_update_task(
                task_id=str(params.get("task_id", "")),
                expected_revision=int(params.get("expected_revision", -1)),
                goal=str(params.get("goal", "")),
                constraints=params.get("constraints"),
                goal_spec=params.get("goal_spec"),
                caller_id=caller_id,
            )
        if method == "desktop_pause_task":
            return self.host.desktop_pause_task(
                task_id=str(params.get("task_id", "")),
                reason=str(params.get("reason", "agent_requested")),
                caller_id=caller_id,
            )
        if method == "desktop_resume_task":
            return self.host.desktop_resume_task(
                task_id=str(params.get("task_id", "")),
                expected_revision=int(params.get("expected_revision", -1)),
                caller_id=caller_id,
            )
        if method == "desktop_cancel":
            return self.host.desktop_cancel(
                task_id=str(params.get("task_id", "")),
                reason=str(params.get("reason", "agent_cancelled")),
                caller_id=caller_id,
            )
        if method == "desktop_get_result":
            return self.host.desktop_get_result(task_id=str(params.get("task_id", "")))
        return {"error": "method_not_exposed_over_ipc", "method": method}


class HostIPCClient:
    """Thin IPC client used by MCP stdio adapters to talk to the single LivePilotHost."""

    def __init__(self, descriptor_path: Path, timeout_sec: float = 10.0, caller_id: Optional[str] = None) -> None:
        self.descriptor_path = descriptor_path
        self.timeout_sec = timeout_sec
        self.caller_id = caller_id or f"ipc_client_{secrets.token_hex(6)}"

    def _load_descriptor(self) -> Dict[str, Any]:
        if not self.descriptor_path.exists():
            raise ConnectionError(f"Live Pilot Host is not running (missing {self.descriptor_path})")
        return json.loads(self.descriptor_path.read_text(encoding="utf-8"))

    def call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        desc = self._load_descriptor()
        with socket.create_connection((desc["host"], int(desc["port"])), timeout=self.timeout_sec) as sock:
            sock.settimeout(self.timeout_sec)
            with sock.makefile("r", encoding="utf-8", errors="replace") as f_in, sock.makefile("w", encoding="utf-8") as f_out:
                payload = {
                    "token": desc["token"],
                    "caller_id": self.caller_id,
                    "method": method,
                    "params": params or {},
                }
                f_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
                f_out.flush()
                line = f_in.readline()
                if not line:
                    raise ConnectionError("IPC connection closed unexpectedly")
                msg = json.loads(line)
                if not msg.get("ok"):
                    raise RuntimeError(f"IPC error: {msg.get('error')}")
                return msg["result"]
