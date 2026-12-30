"""Portable path and launcher checks. No desktop or existing settings are modified."""
import json
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from live_pilot import paths


class PortablePaths(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "测试 项目"
        self.root.mkdir()
        env = patch.dict(os.environ, {"LIVE_PILOT_PYTHON": "", "OLLAMA_MODELS": ""})
        env.start()
        self.addCleanup(env.stop)
        local = patch.object(paths, "_LOCAL_PATHS", {})
        local.start()
        self.addCleanup(local.stop)

    def test_interpreter_priority(self):
        self.assertEqual(paths.launcher_python(self.root), Path(sys.executable))
        external = self.root / "external.exe"
        external.touch()
        paths._LOCAL_PATHS["LIVE_PILOT_PYTHON"] = str(external)
        self.assertEqual(paths.launcher_python(self.root), external)
        scripts = self.root / ".venv/Scripts"
        scripts.mkdir(parents=True)
        for name in ["python.exe", "pythonw.exe"]:
            (scripts / name).touch()
            self.assertEqual(paths.launcher_python(self.root), scripts / name)
        os.environ["LIVE_PILOT_PYTHON"] = str(external)
        self.assertEqual(paths.launcher_python(self.root), external)
        external.unlink()
        with self.assertRaises(FileNotFoundError):
            paths.launcher_python(self.root)

    def test_config_and_override(self):
        cfg = self.root / "paths.json"
        self.assertEqual(paths.read_paths(cfg), {})
        cfg.write_text(json.dumps({"OLLAMA_MODELS": str(self.root)}), encoding="utf-8-sig")
        paths._LOCAL_PATHS.update(paths.read_paths(cfg))
        self.assertEqual(paths.ollama_models(), self.root)
        os.environ["OLLAMA_MODELS"] = str(self.root / "other")
        self.assertEqual(paths.ollama_models(), self.root / "other")
        os.environ["OLLAMA_MODELS"] = "relative"
        with self.assertRaises(ValueError):
            paths.ollama_models()
        cfg.write_text("[]", encoding="utf8")
        with self.assertRaises(ValueError):
            paths.read_paths(cfg)

    def test_classic_relaunch(self):
        script = paths.ROOT / "LivePilot.pyw"
        target = self.root / "pythonw.exe"
        target.touch()
        os.environ["LIVE_PILOT_PYTHON"] = str(target)
        os.environ.pop("_LIVE_PILOT_LAUNCHER_CHILD", None)
        launch = runpy.run_path(str(script))["launch"]
        with patch("os.chdir"), patch("subprocess.Popen") as proc, patch.object(
            sys, "argv", [str(script), "--classic"]
        ):
            launch()
            proc.assert_called_once()
            self.assertEqual(proc.call_args.args[0], [
                str(target), "-B", "-X", "utf8", str(script), "--classic"
            ])

    def test_no_personal_config(self):
        with patch.dict(os.environ, {"USERPROFILE": str(self.root), "HOME": str(self.root),
                                     "LOCALAPPDATA": str(self.root / "local"),
                                     "LIVE_PILOT_WORK_DIR": "", "LIVE_PILOT_IPC_DESCRIPTOR": ""}):
            config = runpy.run_path(str(paths.ROOT / "live_pilot/paths.py"))
            self.assertEqual(config["WORK_DIR"], self.root / ".live_pilot")
            self.assertEqual(config["IPC_DESCRIPTOR"], self.root / ".live_pilot/runtime/host_ipc.json")
            self.assertFalse(config["WORK_DIR"].exists())
