"""Run locally with the launcher's Python. No system input, audio recording, or user documents."""
import json
import sys
import time
import tkinter as tk
from idlelib.editor import EditorWindow
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from live_pilot.assistant_app import App, Draft
from live_pilot.phase1c2_controller import NamedDesktopMutex


def run():
    root = tk.Tk()
    root.withdraw()
    editor = EditorWindow(root=root)
    editor.top.withdraw()
    app = App(root)
    app.draft = Draft(editor.text)
    start = time.monotonic()
    result = {}

    def finish():
        if app.demo_stop and time.monotonic()-start < 90:
            root.after(80, finish)
            return
        try:
            text = app.draft.content()
            events = app.demo_events
            stopped = any(item[0] == "stopped" and item[1] > 0 for item in events)
            done = any(item[0] == "done" for item in events)
            result.update(mode="IDLE EditorWindow, in-process isolated unsaved buffer",
                          events=events, text=text, log=app.history.get("1.0","end-1c"),
                          ok=bool(stopped and done and "机器学习" in text),
                          gpu_bytes=app.model._call("/api/ps")["models"][0]["size_vram"])
        finally:
            editor.text.delete("1.0","end")
            editor.set_saved(True)
            editor._close()
            app.shutdown()

    app.demo()
    root.after(80,finish)
    root.mainloop()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    mutex = NamedDesktopMutex()
    acquired, reason = mutex.acquire()
    if not acquired:
        raise SystemExit(reason)
    try:
        raise SystemExit(run())
    finally:
        mutex.release()
