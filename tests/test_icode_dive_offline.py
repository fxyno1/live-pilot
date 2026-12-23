"""Offline integration test against the real untouched iCode Dive sidecar binary (--enable-mock-provider --bridge mock --policy dry-run)."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from live_pilot.backends.icode_dive_sidecar import DEFAULT_SIDECAR_EXE, ICodeDiveSidecarBackend
from live_pilot.backends.race_harness import SyntheticWindowObserver
from live_pilot.host import LivePilotHost
from live_pilot.ipc import HostIPCClient, HostIPCServer


@unittest.skipUnless(DEFAULT_SIDECAR_EXE.exists(), "iCode Dive sidecar binary not installed")
class TestICodeDiveOfflineIntegration(unittest.TestCase):
    def test_full_offline_mock_lifecycle_via_single_host_and_ipc(self) -> None:
        obs = SyntheticWindowObserver()
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            data_dir = Path(tmp) / "sidecar_mock_data"
            desc = Path(tmp) / "host_ipc.json"
            backend = ICodeDiveSidecarBackend(
                data_dir=data_dir,
                provider="mock",
                model="mock-live",
                bridge="mock",
                enable_mock_provider=True,
            )
            host = LivePilotHost(backend=backend, observer=obs)
            server = HostIPCServer(host, desc)
            server.start()
            try:
                client = HostIPCClient(desc)
                started = client.call(
                    "desktop_start_task",
                    {
                        "request_id": "offline_mock_01",
                        "goal": "点击草稿 A",
                        "allowed_apps": ["PilotTest.exe"],
                        "policy": "dry-run",
                        "goal_spec": {"mode": "draft_list", "selected": "草稿 A", "preview_open": False},
                    },
                )
                self.assertEqual(started["state"], "running")
                self.assertEqual(started["backend_capability"]["level"], 2)
                tid = started["task_id"]

                # Second client contention gets busy
                busy = client.call(
                    "desktop_start_task",
                    {"request_id": "offline_mock_02", "goal": "并发抢占", "allowed_apps": ["PilotTest.exe"], "policy": "dry-run"},
                )
                self.assertEqual(busy["state"], "busy")

                # Update task revision
                upd = client.call(
                    "desktop_update_task",
                    {"task_id": tid, "expected_revision": 1, "goal": "改为点击草稿 B", "constraints": ["别打开预览"]},
                )
                self.assertEqual(upd["revision"], 2)
                time.sleep(0.4)

                st = client.call("desktop_get_status", {"task_id": tid})
                self.assertEqual(st["revision"], 2)

                # Cancel cleanly and inspect result
                can = client.call("desktop_cancel", {"task_id": tid, "reason": "offline_test_done"})
                self.assertEqual(can["state"], "cancelled")
                self.assertTrue(can["backend_shutdown_confirmed"])

                res = client.call("desktop_get_result", {"task_id": tid})
                self.assertEqual(res["state"], "cancelled")
                self.assertTrue(any(ev.get("type") == "state" for ev in backend.observed_events))
                # Confirm isolated data_dir was used (files exist under tmp, not user AppData)
                written = list(data_dir.rglob("*.json*"))
                self.assertGreater(len(written), 0)
            finally:
                server.stop()

    def test_real_sidecar_pause_resume_rotates_session_id_and_drops_old_done(self) -> None:
        obs = SyntheticWindowObserver()
        with tempfile.TemporaryDirectory(dir=r"E:\live-pilot-p0") as tmp:
            data_dir = Path(tmp) / "sidecar_pr_data"
            backend = ICodeDiveSidecarBackend(
                data_dir=data_dir,
                provider="mock",
                model="mock-live",
                bridge="mock",
                enable_mock_provider=True,
            )
            host = LivePilotHost(backend=backend, observer=obs)
            s = host.desktop_start_task("pr_real_1", "选中草稿 A", ["PilotTest.exe"], policy="dry-run")
            tid = s["task_id"]
            sid1 = backend._session_id
            self.assertEqual(sid1, "live_1")

            p = host.desktop_pause_task(tid)
            r = host.desktop_resume_task(tid, p["revision"])
            self.assertEqual(r["state"], "running")
            sid2 = backend._session_id
            self.assertNotEqual(sid1, sid2)
            self.assertEqual(sid2, "live_2")

            # Late done from pre-pause live_1 MUST be dropped
            backend._dispatch_live_event({"sessionId": sid1, "type": "tool_call", "name": "done", "arguments": {}})
            self.assertEqual(host.desktop_get_status(tid)["state"], "running")

            can = host.desktop_cancel(tid)
            self.assertEqual(can["state"], "cancelled")
            self.assertTrue(can["backend_shutdown_confirmed"])


if __name__ == "__main__":
    unittest.main()
