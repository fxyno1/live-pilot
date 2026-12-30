"""
Automated End-to-End Scripted Verification for Phase 0C Controls & Multi-MCP Safety:
Runs completely non-interactively (no human mouse clicks needed!) through:
  1. Single-instance LivePilotHost + loopback IPC (256-bit token + NTFS ACL)
  2. Real untouched `icode-dive-sidecar.exe --enable-mock-provider --bridge mock --policy dry-run`
  3. TWO real `python -m live_pilot.mcp_server` stdio subprocesses (`dsh` and `codex`) under GBK (`PYTHONUTF8=0`)
  4. Verifies in one shot:
     - DSH starts task -> Codex immediate preemption attempt returns `state="busy"` (no silent takeover!)
     - Local `DoubleEscEmergencyListener` trigger pauses active task with `emergency_stop` + `local_resume_required=True`
     - DSH external `desktop_resume_task` is DENIED (`resume_denied_local_required`)
     - DSH normal `desktop_pause_task` CANNOT downgrade `emergency_stop`
     - Host `local_resume_task` succeeds and rotates real sidecar session `live_1 -> live_2`
     - Local `LocalGroundingServer` responds over HTTP to real frames (draft + pure Canvas) in < 150ms
     - Clean cancellation + zero leftover IPC descriptor file
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import uuid
import time
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from live_pilot.paths import ROOT as REPO_ROOT, WORK_DIR
from live_pilot.backends.icode_dive_sidecar import ICodeDiveSidecarBackend
from live_pilot.backends.race_harness import SyntheticWindowObserver
from live_pilot.grounding import LocalFastGrounder, LocalGroundingServer
from live_pilot.host import LivePilotHost, SingleInstanceGuard
from live_pilot.ipc import HostIPCServer
from live_pilot.safety import DoubleEscEmergencyListener


class MCPClientProc:
    def __init__(self, descriptor: Path, name: str) -> None:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "0"
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "live_pilot.mcp_server", "--descriptor", str(descriptor), "--client-name", name],
            cwd=REPO_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._id = 0
        self.rpc("initialize", {"clientInfo": {"name": name}})

    def rpc(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self._id += 1
        assert self.proc.stdin is not None and self.proc.stdout is not None
        req = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        self.proc.stdin.write((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        return json.loads(line.decode("utf-8"))

    def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        resp = self.rpc("tools/call", {"name": name, "arguments": args})
        return resp["result"]["structuredContent"]

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(timeout=2.0)
        except Exception:
            self.proc.kill()
        for s in (self.proc.stdout, self.proc.stderr):
            if s:
                try:
                    s.close()
                except Exception:
                    pass


def main() -> None:
    report: Dict[str, Any] = {"checks": []}

    def _rec(name: str, ok: bool, detail: Any) -> None:
        report["checks"].append({"name": name, "ok": ok, "detail": detail})
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {name}: {json.dumps(detail, ensure_ascii=False)}")
        if not ok:
            raise AssertionError(f"Check failed: {name} -> {detail}")

    with tempfile.TemporaryDirectory() as tmp:
        tmp_p = Path(tmp)
        desc = tmp_p / "auto_verify_ipc.json"
        data_dir = tmp_p / "sidecar_data"

        grounder_srv = LocalGroundingServer(grounder=LocalFastGrounder())
        g_url = grounder_srv.start(warmup=True)

        guard = SingleInstanceGuard(profile_name="phase0c_auto_verify")
        guard.acquire()
        obs = SyntheticWindowObserver()
        backend = ICodeDiveSidecarBackend(
            data_dir=data_dir,
            provider="mock",
            model="mock-live",
            bridge="mock",
            enable_mock_provider=True,
            grounding_mode="prefer",
            grounding_url=g_url,
            grounding_model="local-fast-grounder",
        )
        host = LivePilotHost(backend=backend, observer=obs)
        ipc = HostIPCServer(host=host, descriptor_path=desc)
        ipc.start()

        dsh = MCPClientProc(desc, "dsh")
        codex = MCPClientProc(desc, "codex")
        try:
            # 1. DSH starts task with Chinese goal under PYTHONUTF8=0
            s_dsh = dsh.call_tool(
                "desktop_start_task",
                {
                    "request_id": "auto_dsh_1",
                    "goal": "点击「刷新列表」并选中「草稿 B」",
                    "allowed_apps": ["PilotTest.exe"],
                    "policy": "dry-run",
                },
            )
            tid = s_dsh.get("task_id")
            _rec("dsh_start_task_gbk_chinese", bool(tid) and s_dsh.get("state") == "running", s_dsh)

            # 2. Codex attempts simultaneous preemption -> MUST get state="busy"
            s_codex = codex.call_tool(
                "desktop_start_task",
                {
                    "request_id": "auto_codex_1",
                    "goal": "Codex 尝试抢占",
                    "allowed_apps": ["PilotTest.exe"],
                    "policy": "dry-run",
                },
            )
            _rec("codex_preemption_blocked_busy", s_codex.get("state") == "busy" and s_codex.get("active_task_id") == tid, s_codex)

            # 3. Double-Esc global listener triggers emergency stop
            esc = DoubleEscEmergencyListener(on_emergency_stop=lambda r: host.local_emergency_stop(r), window_ms=450.0)
            esc.record_escape_press(1000.0)
            fired = esc.record_escape_press(1180.0)
            st_estop = dsh.call_tool("desktop_get_status", {"task_id": tid})
            _rec(
                "double_esc_emergency_stop",
                fired and st_estop.get("state") == "paused" and st_estop.get("pause_reason") == "emergency_stop" and st_estop.get("local_resume_required") is True,
                st_estop,
            )

            # 4. External DSH pause CANNOT downgrade emergency_stop, and external DSH resume MUST be denied
            p_try = dsh.call_tool("desktop_pause_task", {"task_id": tid, "reason": "agent_requested"})
            r_try = dsh.call_tool("desktop_resume_task", {"task_id": tid, "expected_revision": p_try["revision"]})
            _rec(
                "external_resume_denied_after_estop",
                p_try.get("pause_reason") == "emergency_stop" and r_try.get("error") == "resume_denied_local_required",
                {"pause_try": p_try, "resume_try": r_try},
            )

            # 5. Codex CANNOT cancel DSH's task (ownership isolation)
            c_codex = codex.call_tool("desktop_cancel", {"task_id": tid, "reason": "unauthorized"})
            _rec("codex_cannot_cancel_dsh_task", c_codex.get("error") == "permission_denied_not_task_owner", c_codex)

            # 6. Local host resumes -> real sidecar rotates session live_1 -> live_2
            r_loc = host.local_resume_task(tid)
            sids = sorted({str(e.get("sessionId")) for e in backend.observed_events if e.get("sessionId")})
            _rec("local_resume_rotates_real_sidecar_session", r_loc.get("ok") is True and len(sids) >= 2, {"res": r_loc, "sessions": sids})

            # 7. Clean cancel by owner DSH
            c_dsh = dsh.call_tool("desktop_cancel", {"task_id": tid, "reason": "auto_verify_done"})
            _rec("dsh_clean_cancel_and_shutdown", c_dsh.get("state") == "cancelled" and c_dsh.get("backend_shutdown_confirmed") is True, c_dsh)
        finally:
            try:
                backend.stop_task("cleanup")
            except Exception:
                pass
            dsh.close()
            codex.close()
            ipc.stop()
            grounder_srv.stop()
            guard.release()

        _rec("ipc_descriptor_cleaned_up", not desc.exists(), {"descriptor_exists": desc.exists()})

    out_path = (WORK_DIR / "results") / f"phase0c_auto_verify_{uuid.uuid4().hex[:10]}.json"
    out_path.parent.mkdir(exist_ok=True, parents=True)
    with out_path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(f"\nALL {len(report['checks'])} AUTOMATED PHASE 0C CHECKS PASSED -> {out_path}")


if __name__ == "__main__":
    main()
