"""CLI entrypoint to run the single-instance LivePilotHost with IPC server (0B mock default + 0C opt-in live)."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from pathlib import Path

from .paths import IPC_DESCRIPTOR, WORK_DIR
from .backends.icode_dive_sidecar import ICodeDiveSidecarBackend
from .backends.race_harness import SyntheticWindowObserver
from .host import LivePilotHost, SingleInstanceGuard
from .ipc import HostIPCServer
from .observers.win32_pilot_observer import Win32PilotWindowObserver
from .safety import DoubleEscEmergencyListener


def main() -> None:
    parser = argparse.ArgumentParser(description="Run single-instance Live Pilot Host")
    parser.add_argument("--profile", default="default")
    parser.add_argument(
        "--descriptor",
        default=str(IPC_DESCRIPTOR),
        help="Path to write local IPC descriptor JSON",
    )
    parser.add_argument(
        "--data-dir",
        default=str(WORK_DIR / "data/host_mock"),
        help="Isolated sidecar data directory (never defaults to user AppData)",
    )
    parser.add_argument("--provider", choices=["mock", "qwen", "gemini"], default="mock")
    parser.add_argument("--model", default="mock-live")
    parser.add_argument("--region", default="cn-beijing")
    parser.add_argument("--workspace-id", default="")
    parser.add_argument("--bridge", choices=["mock", "windows"], default="mock")
    parser.add_argument("--min-action-interval", default=None)
    parser.add_argument("--grounding-mode", choices=["off", "prefer", "require"], default=None)
    parser.add_argument("--grounding-url", default=None)
    parser.add_argument(
        "--enable-phase0c-live",
        action="store_true",
        help="Explicit opt-in required to enable real Windows bridge/provider (Phase 0C synthetic window testing)",
    )
    parser.add_argument("--pilot-url", default="http://127.0.0.1:18765", help="Authorized PilotTest control URL")
    parser.add_argument("--approval-ui", action="store_true", help="Launch MinimalApprovalWindow in host process")
    args = parser.parse_args()

    # Safety gate: refuse real bridge or cloud provider unless Phase 0C opt-in flag is explicitly provided
    if (args.bridge != "mock" or args.provider != "mock") and not args.enable_phase0c_live:
        sys.stderr.write("ERROR: --bridge windows and real providers require explicit --enable-phase0c-live opt-in.\n")
        sys.exit(2)

    guard = SingleInstanceGuard(profile_name=args.profile)
    guard.acquire()

    if args.enable_phase0c_live and args.bridge == "windows":
        observer = Win32PilotWindowObserver(pilot_base_url=args.pilot_url)
    else:
        observer = SyntheticWindowObserver()

    backend = ICodeDiveSidecarBackend(
        data_dir=Path(args.data_dir),
        provider=args.provider,
        model=args.model,
        region=args.region if args.provider != "mock" else "",
        workspace_id=args.workspace_id if args.provider != "mock" else "",
        bridge=args.bridge,
        enable_mock_provider=(args.provider == "mock"),
        min_action_interval=args.min_action_interval,
        grounding_mode=args.grounding_mode,
        grounding_url=args.grounding_url,
    )
    host = LivePilotHost(backend=backend, observer=observer)
    ipc = HostIPCServer(host=host, descriptor_path=Path(args.descriptor))
    info = ipc.start()

    esc_listener = DoubleEscEmergencyListener(on_emergency_stop=lambda reason: host.local_emergency_stop(reason))
    if args.enable_phase0c_live:
        esc_listener.start()

    sys.stderr.write(f"[live-pilot-host] started: {json.dumps(info)}\n")
    sys.stderr.flush()

    stop_flag = False

    def _handle_sig(_sig: int, _frame: object) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        if args.approval_ui:
            from .ui.approval_window import MinimalApprovalWindow

            ui = MinimalApprovalWindow(host=host)
            ui.run()
        else:
            while not stop_flag:
                time.sleep(0.2)
    finally:
        esc_listener.stop()
        ipc.stop()
        guard.release()


if __name__ == "__main__":
    main()
