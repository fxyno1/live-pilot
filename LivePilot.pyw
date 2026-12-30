"""Windows launcher for the overlay or the classic window."""
import ctypes
import os
import subprocess
import sys
from pathlib import Path


def launch():
    from live_pilot.paths import ROOT, launcher_python

    os.chdir(ROOT)
    target = launcher_python()
    # Keep the venv identity even when its interpreter is a symlink.
    relaunched = os.environ.pop("_LIVE_PILOT_LAUNCHER_CHILD", None)
    if relaunched and target.parent.parent.joinpath("pyvenv.cfg").is_file():
        if Path(sys.prefix) != target.parent.parent:
            raise RuntimeError("虚拟环境指向了其他 Python，请使用基础 Python 重新创建 .venv。")
    if target != Path(sys.executable) and not relaunched:
        subprocess.Popen(
            [str(target), "-B", "-X", "utf8", str(Path(__file__).resolve()), *sys.argv[1:]],
            cwd=ROOT,
            env={**os.environ, "_LIVE_PILOT_LAUNCHER_CHILD": "1"},
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return
    if "--classic" in sys.argv[1:]:
        from live_pilot.assistant_app import main
    else:
        from live_pilot.skydive_overlay_app import main
    main()


if __name__ == "__main__":
    try:
        launch()
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, str(exc)[:500], "Live Pilot 启动失败", 16)
