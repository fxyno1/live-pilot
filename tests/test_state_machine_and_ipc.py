"""Tests for SingleInstanceGuard, 8-state machine, local IPC auth, and real multi-client MCP stdio adapters."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from live_pilot.backends.race_harness import RaceHarnessBackend, SyntheticWindowObserver
from live_pilot.host import LivePilotHost, SingleInstanceError, SingleInstanceGuard
from live_pilot.ipc import HostIPCClient, HostIPCServer
from live_pilot.protocol import ALLOWED_TRANSITIONS, TaskState


class MCPSubprocessClient:
    """Drives a real `python -m live_pilot.mcp_server` child process over stdio."""

    def __init__(self, descriptor: Path, client_name: str) -> None:
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "live_pilot.mcp_server",
                "--descriptor",
                str(descriptor),
                "--client-name",
                client_name,
            ],
            cwd=r"E:\live-pilot",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._id = 0

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        req: dict = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            req["params"] = params
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read() if self.proc.stderr else ""
            raise RuntimeError(f"MCP subprocess closed stdout unexpectedly. stderr={err}")
        return json.loads(line)

    def call_tool(self, name: str, arguments: dict) -> dict:
        resp = self.request("tools/call", {"name": name, "arguments": arguments})
        if "error" in resp:
            raise RuntimeError(f"MCP error: {resp['error']}")
        return resp["result"]["structuredContent"]

    def close(self) -> str:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=3.0)
        except Exception:
            self.proc.kill()
        err = ""
        if self.proc.stderr:
            try:
                err = self.proc.stderr.read()
            finally:
                self.proc.stderr.close()
        if self.proc.stdout:
            self.proc.stdout.close()
        return err


class TestStateMachineAndIPC(unittest.TestCase):
    def test_single_instance_mutex_blocks_duplicate_host(self) -> None:
        profile = f"unit_test_mutex_{id(self)}"
        g1 = SingleInstanceGuard(profile)
        g2 = SingleInstanceGuard(profile)
        g1.acquire()
        try:
            with self.assertRaises(SingleInstanceError):
                g2.acquire()
        finally:
            g1.release()
        # After release, re-acquire succeeds
        g2.acquire()
        g2.release()

    def test_eight_state_transition_table_enforced(self) -> None:
        self.assertEqual(len(TaskState), 8)
        self.assertIn(TaskState.WAITING_APPROVAL, ALLOWED_TRANSITIONS[TaskState.RUNNING])
        self.assertIn(TaskState.CANCELLING, ALLOWED_TRANSITIONS[TaskState.WAITING_APPROVAL])
        self.assertEqual(ALLOWED_TRANSITIONS[TaskState.SUCCEEDED], set())
        self.assertEqual(ALLOWED_TRANSITIONS[TaskState.CANCELLED], set())
        self.assertEqual(ALLOWED_TRANSITIONS[TaskState.FAILED], set())

        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)
        res = host.desktop_start_task("req_sm1", "test", ["PilotTest.exe"])
        task = host._tasks[res["task_id"]]
        with self.assertRaises(ValueError):
            # Illegal jump directly from RUNNING -> CANCELLED without CANCELLING
            host._transition(task, TaskState.CANCELLED)
        host.desktop_cancel(res["task_id"])

    def test_ipc_rejects_bad_token_and_blocks_local_only_methods(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            desc = Path(tmp) / "host_ipc.json"
            server = HostIPCServer(host, desc)
            server.start()
            try:
                # 1. Valid client succeeds on ping, rejected on local-only method
                client = HostIPCClient(desc)
                self.assertTrue(client.call("ping")["pong"])
                denied = client.call("local_resolve_approval", {"request_id": "x", "allow": True})
                self.assertEqual(denied.get("error"), "method_not_exposed_over_ipc")

                # 2. Tampered token rejected as unauthorized
                bad_desc = Path(tmp) / "bad_ipc.json"
                raw = json.loads(desc.read_text(encoding="utf-8"))
                raw["token"] = "wrong-token"
                bad_desc.write_text(json.dumps(raw), encoding="utf-8")
                bad_client = HostIPCClient(bad_desc)
                with self.assertRaises(RuntimeError) as ctx:
                    bad_client.call("ping")
                self.assertIn("unauthorized", str(ctx.exception))
            finally:
                server.stop()

    def test_dual_mcp_stdio_clients_share_single_host_and_enforce_7_tools(self) -> None:
        obs = SyntheticWindowObserver()
        backend = RaceHarnessBackend(obs)
        host = LivePilotHost(backend, obs)

        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            desc = Path(tmp) / "host_ipc.json"
            server = HostIPCServer(host, desc)
            server.start()
            c1 = MCPSubprocessClient(desc, "dsh")
            c2 = MCPSubprocessClient(desc, "codex")
            try:
                # Initialize & verify exact 7 MCP tools (no external approval tool!)
                init1 = c1.request("initialize", {"clientInfo": {"name": "dsh"}})
                self.assertEqual(init1["result"]["serverInfo"]["name"], "live-pilot-mcp")
                tools_resp = c1.request("tools/list")
                tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
                self.assertEqual(
                    tool_names,
                    {
                        "desktop_start_task",
                        "desktop_get_status",
                        "desktop_update_task",
                        "desktop_pause_task",
                        "desktop_resume_task",
                        "desktop_cancel",
                        "desktop_get_result",
                    },
                )

                # Client 1 starts task (idempotent replay check)
                s1 = c1.call_tool(
                    "desktop_start_task",
                    {"request_id": "r_shared_1", "goal": "选中草稿 B", "allowed_apps": ["PilotTest.exe"]},
                )
                self.assertEqual(s1["state"], "running")
                tid = s1["task_id"]
                s1_dup = c1.call_tool(
                    "desktop_start_task",
                    {"request_id": "r_shared_1", "goal": "选中草稿 B", "allowed_apps": ["PilotTest.exe"]},
                )
                self.assertEqual(s1_dup["task_id"], tid)
                self.assertTrue(s1_dup["idempotent_replay"])

                # Client 2 tries to grab desktop -> MUST get 'busy'
                s2 = c2.call_tool(
                    "desktop_start_task",
                    {"request_id": "r_shared_2", "goal": "抢占任务", "allowed_apps": ["PilotTest.exe"]},
                )
                self.assertEqual(s2["state"], "busy")
                self.assertEqual(s2["active_task_id"], tid)

                # Client 1 pauses and resumes (agent_requested is resumable via MCP)
                p1 = c1.call_tool("desktop_pause_task", {"task_id": tid})
                self.assertEqual(p1["state"], "paused")
                r1 = c1.call_tool("desktop_resume_task", {"task_id": tid, "expected_revision": p1["revision"]})
                self.assertEqual(r1["state"], "running")

                # Local user takeover -> MCP resume MUST be denied
                tk = host.local_user_takeover()
                self.assertEqual(tk["pause_reason"], "user_takeover")
                denied = c1.call_tool("desktop_resume_task", {"task_id": tid, "expected_revision": tk["revision"]})
                self.assertEqual(denied["error"], "resume_denied_local_required")

                # Local host resumes -> Client 1 cancels cleanly (idempotent)
                host.local_resume_task(tid)
                can1 = c1.call_tool("desktop_cancel", {"task_id": tid})
                self.assertEqual(can1["state"], "cancelled")
                self.assertTrue(can1["backend_shutdown_confirmed"])
                can2 = c1.call_tool("desktop_cancel", {"task_id": tid})
                self.assertEqual(can2["state"], "cancelled")
                self.assertTrue(can2["idempotent_replay"])

                # Now Client 2 can acquire desktop cleanly
                s2_ok = c2.call_tool(
                    "desktop_start_task",
                    {"request_id": "r_shared_3", "goal": "轮到第二个客户端", "allowed_apps": ["PilotTest.exe"]},
                )
                self.assertEqual(s2_ok["state"], "running")
                c2.call_tool("desktop_cancel", {"task_id": s2_ok["task_id"]})
            finally:
                c1.close()
                c2.close()
                server.stop()


if __name__ == "__main__":
    unittest.main()
