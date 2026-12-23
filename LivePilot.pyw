"""Windows double-click launcher. Does not record audio or enable external actions on launch."""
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
            subprocess.Popen([str(pythonw), "-B", "-X", "utf8", str(Path(__file__).resolve())],
                             creationflags=subprocess.CREATE_NO_WINDOW)
        else:
            from live_pilot.assistant_app import main
            main()
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, str(exc)[:500], "Live Pilot 启动失败", 16)
