"""Portable defaults. Importing this module never launches programs or creates files."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
USER_DIR = Path.home() / ".live_pilot"
CONFIG = USER_DIR / "paths.json"
LOCAL = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData/Local")


def read_paths(config: Path) -> dict[str, str]:
    try:
        values = json.loads(config.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取路径配置 {config}: {exc}") from exc
    if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
        raise ValueError(f"{config} 应为路径名到字符串的 JSON 对象")
    return values


_LOCAL_PATHS = read_paths(CONFIG)


def configured_path(key: str, default: Path) -> Path:
    value = os.environ.get(key) or _LOCAL_PATHS.get(key)
    if not value:
        return default
    path = Path(os.path.expandvars(value)).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{key} 需要绝对路径，请检查环境变量或 {CONFIG}")
    return path


def launcher_python(root: Path = ROOT) -> Path:
    """Explicit override, repository venv, private fallback, current interpreter."""
    if not os.environ.get("LIVE_PILOT_PYTHON"):
        for name in ("pythonw.exe", "python.exe"):
            candidate = root / ".venv" / "Scripts" / name
            if candidate.is_file():
                return candidate
    target = configured_path("LIVE_PILOT_PYTHON", Path(sys.executable))
    if not target.is_file():
        raise FileNotFoundError(f"找不到 Python：{target}。请检查 LIVE_PILOT_PYTHON 或 {CONFIG}")
    return target


def installed_exe(relative: str) -> Path:
    """Look in Windows installation directories, never the working directory."""
    roots = [Path(os.environ[k]) for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")
             if os.environ.get(k)]
    roots += [LOCAL / "Programs", LOCAL]
    return next((p / relative for p in roots if (p / relative).is_file()), roots[0] / relative)


def ollama_models() -> Path:
    return configured_path("OLLAMA_MODELS", Path.home() / ".ollama/models")


WORK_DIR = configured_path("LIVE_PILOT_WORK_DIR", USER_DIR)
IPC_DESCRIPTOR = configured_path("LIVE_PILOT_IPC_DESCRIPTOR", WORK_DIR / "runtime/host_ipc.json")
