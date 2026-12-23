"""Windows double-click launcher.
Default launches the Skydive-style full-screen transparent overlay & floating bar.
Pass `--classic` to open the classic window with internal TXT/DOCX viewer.
"""
import ctypes
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    try:
        base = Path(__file__).resolve().parent
        os.chdir(base)
        pythonw = Path(r"E:\程序\MiniSkydive\.venv\Scripts\pythonw.exe")
        if Path(sys.prefix).resolve() != pythonw.parent.parent.resolve():
            import subprocess
            subprocess.Popen(
                [str(pythonw), "-B", "-X", "utf8", str(Path(__file__).resolve()), *sys.argv[1:]],
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        elif "--classic" in sys.argv[1:]:
            from live_pilot.assistant_app import main
            main()
        else:
            from live_pilot.skydive_overlay_app import main
            main()
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, str(exc)[:500], "Live Pilot 启动失败", 16)
