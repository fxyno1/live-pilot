"""Prepare the CPU voice model on demand, independently of desktop startup."""
import hashlib
import os
from pathlib import Path
import tempfile
import threading
from urllib.request import urlopen

from .paths import LOCAL, configured_path

DEFAULT_MODELS_DIR = configured_path("LIVE_PILOT_ASR_DIR", LOCAL / "LivePilot/models")
DEFAULT_SENSEVOICE_DIR = configured_path("LIVE_PILOT_SENSEVOICE_DIR", DEFAULT_MODELS_DIR / "sensevoice")
SOURCE = "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main"
FILES = {
    "tokens.txt": (315894, "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc"),
    "model.int8.onnx": (239233841, "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51"),
}
_LOCK = threading.Lock()


def ready(directory: Path) -> bool:
    return all((directory / name).is_file() and (directory / name).stat().st_size > 0 for name in FILES)


def _download(target: Path, size: int, checksum: str):
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        part = Path(temp) / target.name
        with urlopen(f"{SOURCE}/{target.name}", timeout=30) as response, part.open("wb") as out:
            while chunk := response.read(1024 * 1024):
                if out.tell() + len(chunk) > size:
                    raise ValueError("Unexpected size")
                out.write(chunk)
                digest.update(chunk)
        if part.stat().st_size != size or digest.hexdigest() != checksum:
            raise ValueError(f"Checksum mismatch: {target.name}")
        part.replace(target)


def ensure_sensevoice(directory: Path = DEFAULT_SENSEVOICE_DIR) -> Path:
    with _LOCK:
        if ready(directory):
            return directory
        if os.getenv("LIVE_PILOT_OFFLINE") == "1" or os.getenv("HF_HUB_OFFLINE") == "1":
            raise FileNotFoundError(f"离线模式需要本地 SenseVoice 模型和 tokens.txt：{directory}")
        directory.mkdir(parents=True, exist_ok=True)
        for name, (size, checksum) in FILES.items():
            target = directory / name
            if target.is_file() and target.stat().st_size:
                continue
            try:
                _download(target, size, checksum)
            except Exception as exc:
                raise RuntimeError(f"无法准备 {name}，请检查网络或手动安装到 {directory}：{exc}") from exc
    return directory


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Prepare Live Pilot speech models")
    parser.add_argument("--whisper", action="store_true", help="Also cache faster-whisper large-v3-turbo")
    args = parser.parse_args()
    print(ensure_sensevoice())
    if args.whisper:
        from faster_whisper.utils import download_model
        print(download_model("large-v3-turbo", cache_dir=str(DEFAULT_MODELS_DIR / "faster-whisper-cache"),
                             local_files_only=os.getenv("LIVE_PILOT_OFFLINE") == "1"))
