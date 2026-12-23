"""
Thin MCP stdio adapter (Phase 0B.1 UTF-8 hardened):
- Explicitly wraps process stdin/stdout/stderr buffers in UTF-8 so Chinese & Emoji work under default Windows GBK (PYTHONUTF8=0)
- Preserves custom TextIO streams injected directly in unit tests
- Exposes the 7 Live Pilot MCP tools over JSON-RPC 2.0 NDJSON stdio
"""

from __future__ import annotations

import argparse
import io
import json
import os
import secrets
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from .ipc import HostIPCClient

MCP_PROTOCOL_VERSION = "2024-11-05"

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "desktop_start_task",
        "description": "Delegate a high-level desktop goal to the single-instance Live Pilot host. Idempotent by request_id; returns state='busy' if another task holds desktop control.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "goal": {"type": "string"},
                "allowed_apps": {"type": "array", "items": {"type": "string"}},
                "policy": {"type": "string", "enum": ["dry-run", "review", "auto"]},
                "goal_spec": {"type": "object"},
            },
            "required": ["request_id", "goal", "allowed_apps"],
        },
    },
    {
        "name": "desktop_get_status",
        "description": "Query task state, current revision, pause_reason, pending local approval flag, and latest verification summary.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "desktop_update_task",
        "description": "Atomically freeze stale actions, increment revision (optimistic lock via expected_revision), and update goal/constraints.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "expected_revision": {"type": "integer"},
                "goal": {"type": "string"},
                "constraints": {"type": "array", "items": {"type": "string"}},
                "goal_spec": {"type": "object"},
            },
            "required": ["task_id", "expected_revision", "goal"],
        },
    },
    {
        "name": "desktop_pause_task",
        "description": "Pause the active desktop task and freeze undispatched actions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "desktop_resume_task",
        "description": "Resume a paused task if paused by agent or focus loss; denied if paused by local user takeover or emergency stop.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "expected_revision": {"type": "integer"},
            },
            "required": ["task_id", "expected_revision"],
        },
    },
    {
        "name": "desktop_cancel",
        "description": "Immediately freeze dispatch, revoke pending approvals, and stop backend execution. Idempotent; keeps desktop locked if backend shutdown times out.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "desktop_get_result",
        "description": "Get terminal state, independent UI evidence, communication_integrity, side_effects, and unfinished steps.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
]

TOOL_NAMES = {t["name"] for t in MCP_TOOLS}


def _utf8_stream(stream: TextIO, errors: str = "strict", write_mode: bool = False) -> TextIO:
    """Wrap standard process stream buffer in UTF-8 without breaking custom StringIO streams in unit tests."""
    buf = getattr(stream, "buffer", None)
    if buf is not None:
        return io.TextIOWrapper(
            buf,
            encoding="utf-8",
            errors=errors,
            newline="\n",
            line_buffering=write_mode,
        )
    return stream


class MCPStdioAdapter:
    def __init__(
        self,
        ipc_client: HostIPCClient,
        client_name: str = "mcp",
        stdin: Optional[TextIO] = None,
        stdout: Optional[TextIO] = None,
        stderr: Optional[TextIO] = None,
    ) -> None:
        self.ipc = ipc_client
        self.client_name = client_name
        self.stdin = stdin if stdin is not None else _utf8_stream(sys.stdin, errors="strict", write_mode=False)
        self.stdout = stdout if stdout is not None else _utf8_stream(sys.stdout, errors="strict", write_mode=True)
        self.stderr = stderr if stderr is not None else _utf8_stream(sys.stderr, errors="replace", write_mode=True)

    def _log(self, msg: str) -> None:
        self.stderr.write(f"[live-pilot-mcp:{self.client_name}] {msg}\n")
        self.stderr.flush()

    def _write(self, obj: Dict[str, Any]) -> None:
        self.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.stdout.flush()

    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if req_id is None:
            if method == "notifications/initialized":
                self._log("client initialized")
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "live-pilot-mcp", "version": "0.1.1-phase0b1"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            name = str(params.get("name", ""))
            arguments = dict(params.get("arguments") or {})
            if name not in TOOL_NAMES:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            if name == "desktop_start_task":
                arguments.setdefault("source", self.client_name)
            try:
                res = self.ipc.call(name, arguments)
                is_err = bool(res.get("error"))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                        "structuredContent": res,
                        "isError": is_err,
                    },
                }
            except Exception as exc:
                self._log(f"tool {name} failed: {exc}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32000, "message": str(exc)},
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    def serve_forever(self) -> None:
        self._log("adapter ready on stdio (utf-8)")
        for line in self.stdin:
            s = line.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except Exception as exc:
                self._write(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue
            resp = self.handle_message(msg)
            if resp is not None:
                self._write(resp)


def main() -> None:
    parser = argparse.ArgumentParser(description="Live Pilot thin MCP stdio adapter")
    parser.add_argument(
        "--descriptor",
        default=os.environ.get("LIVE_PILOT_IPC_DESCRIPTOR", r"E:\live-pilot-p0\runtime\host_ipc.json"),
        help="Path to single-instance LivePilotHost IPC descriptor JSON",
    )
    parser.add_argument("--client-name", default="mcp-client")
    parser.add_argument("--ipc-timeout", type=float, default=35.0, help="IPC timeout in seconds")
    args = parser.parse_args()

    # Bind unique session caller_id per MCP adapter process instance
    caller_id = f"{args.client_name}_{os.getpid()}_{secrets.token_hex(4)}"
    adapter = MCPStdioAdapter(
        ipc_client=HostIPCClient(Path(args.descriptor), timeout_sec=args.ipc_timeout, caller_id=caller_id),
        client_name=args.client_name,
    )
    adapter.serve_forever()


if __name__ == "__main__":
    main()
