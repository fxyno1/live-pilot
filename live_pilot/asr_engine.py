"""
Pluggable local CPU ONNX ASR engine for Live Pilot v0.5 (`sherpa-onnx` 2.0.4).

Supports:
- `sensevoice` (baseline: `%LOCALAPPDATA%\\MiniSkydive\\models\\sensevoice`)
- `whisper-turbo` (`D:\\LivePilotModels\\whisper-turbo-int8`)
- `qwen3-asr` (`D:\\LivePilotModels\\qwen3-asr-0.6b-int8`, with dynamic `hotwords=`!)

All backends run cleanly on CPU threads, keeping 100% of RTX 4060 8GB VRAM free for the
decision/vision model (`gemma4:e2b` / `qwen3-vl:4b`).
"""

from __future__ import annotations

import os
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np

from .assistant_local import MicVad

DEFAULT_MODELS_DIR = Path(os.environ.get("LIVE_PILOT_ASR_DIR", r"D:\LivePilotModels"))
DEFAULT_SENSEVOICE_DIR = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    / "MiniSkydive"
    / "models"
    / "sensevoice"
)


@dataclass(frozen=True)
class ASRResult:
    text: str
    backend: str
    elapsed_ms: float
    language: str = ""


def read_wav_pcm16(wav_path: Path) -> tuple[bytes, int]:
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    return raw, sr


def _pcm16_to_float32(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def available_asr_backends(models_root: Path = DEFAULT_MODELS_DIR) -> List[str]:
    out: List[str] = []
    if (DEFAULT_SENSEVOICE_DIR / "model.int8.onnx").is_file():
        out.append("sensevoice")
    wt = models_root / "whisper-turbo-int8"
    if (wt / "turbo-encoder.int8.onnx").is_file() and (wt / "turbo-decoder.int8.onnx").is_file():
        out.append("whisper-turbo")
    qa = models_root / "qwen3-asr-0.6b-int8"
    if (qa / "encoder.int8.onnx").is_file() and (qa / "decoder.int8.onnx").is_file():
        out.append("qwen3-asr")
    return out


class LocalASREngine:
    """Unified thread-safe local ASR wrapper with dynamic context hotwords."""

    def __init__(
        self,
        backend: str = "auto",
        *,
        models_root: Path = DEFAULT_MODELS_DIR,
        num_threads: int = 8,
        hotwords_provider: Optional[Callable[[], Sequence[str]]] = None,
    ) -> None:
        self.models_root = Path(models_root)
        self.num_threads = max(1, int(num_threads))
        self.hotwords_provider = hotwords_provider
        self._lock = threading.Lock()
        self._recognizer: Any = None
        self.backend = self._resolve_backend(backend)
        self.vad = MicVad(hangover_ms=640, start_ms=64)
        self.load_ms = 0.0

    def _resolve_backend(self, requested: str) -> str:
        avail = available_asr_backends(self.models_root)
        self.requested_backend = str(requested or "auto")
        if requested and requested != "auto":
            if requested in avail:
                return requested
            raise FileNotFoundError(f"ASR 模型 {requested} 尚未安装，当前可用：{avail}")
        # Prefer SenseVoice baseline first (sub-100ms, highest measured zh/en accuracy on local CPU);
        # qwen3-asr and whisper-turbo remain available by explicit selection or fallback.
        for pref in ("sensevoice", "qwen3-asr", "whisper-turbo"):
            if pref in avail:
                return pref
        raise FileNotFoundError("未找到任何本地 ASR 模型")

    def _ensure_loaded_locked(self) -> None:
        if self._recognizer is not None:
            return
        import sherpa_onnx
        t0 = time.perf_counter()
        if self.backend == "sensevoice":
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(DEFAULT_SENSEVOICE_DIR / "model.int8.onnx"),
                tokens=str(DEFAULT_SENSEVOICE_DIR / "tokens.txt"),
                num_threads=self.num_threads,
                use_itn=True,
                language="auto",
                provider="cpu",
            )
        elif self.backend == "whisper-turbo":
            d = self.models_root / "whisper-turbo-int8"
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=str(d / "turbo-encoder.int8.onnx"),
                decoder=str(d / "turbo-decoder.int8.onnx"),
                tokens=str(d / "turbo-tokens.txt"),
                language="",  # auto-detect zh/en mixed speech!
                task="transcribe",
                num_threads=self.num_threads,
                provider="cpu",
            )
        elif self.backend == "qwen3-asr":
            d = self.models_root / "qwen3-asr-0.6b-int8"
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(
                conv_frontend=str(d / "conv_frontend.onnx"),
                encoder=str(d / "encoder.int8.onnx"),
                decoder=str(d / "decoder.int8.onnx"),
                tokenizer=str(d),
                num_threads=self.num_threads,
                provider="cpu",
                max_total_len=512,
                max_new_tokens=96,
            )
        else:
            raise ValueError(f"未知 ASR 后端：{self.backend}")
        self.load_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    def warmup(self) -> float:
        with self._lock:
            self._ensure_loaded_locked()
            return self.load_ms

    def decode(self, pcm: bytes, sample_rate: int = 16000, *, hotwords: Optional[Sequence[str]] = None) -> str:
        return self.decode_detailed(pcm, sample_rate=sample_rate, hotwords=hotwords).text

    def decode_detailed(
        self,
        pcm: bytes,
        sample_rate: int = 16000,
        *,
        hotwords: Optional[Sequence[str]] = None,
    ) -> ASRResult:
        if not pcm:
            return ASRResult("", self.backend, 0.0)
        samples = _pcm16_to_float32(pcm)
        hw_list = list(hotwords) if hotwords is not None else (list(self.hotwords_provider()) if self.hotwords_provider else [])
        with self._lock:
            self._ensure_loaded_locked()
            t0 = time.perf_counter()
            if self.backend == "qwen3-asr" and hw_list:
                # Re-pass dynamic context hotwords cleanly per utterance via stream options if supported
                hw_str = ", ".join(str(x).strip() for x in hw_list[:32] if str(x).strip())
                if hw_str:
                    try:
                        stream = self._recognizer.create_stream(hotwords=hw_str)
                    except TypeError:
                        stream = self._recognizer.create_stream()
                else:
                    stream = self._recognizer.create_stream()
            else:
                stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, samples)
            self._recognizer.decode_stream(stream)
            text = str(getattr(stream.result, "text", "") or "").strip()
            lang = str(getattr(stream.result, "lang", "") or "")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return ASRResult(text=text, backend=self.backend, elapsed_ms=ms, language=lang)

    def listen(self, done, start, finish, ready, sensitivity=lambda: "轻声"):
        import sounddevice as sd
        self.vad.mode = sensitivity()
        self.vad.reset()
        with sd.RawInputStream(samplerate=16000, channels=1, dtype="int16", blocksize=512, latency="low") as mic:
            ready()
            token = None
            while not done.is_set():
                raw, overflow = mic.read(512)
                if done.is_set():
                    break
                if overflow:
                    raise RuntimeError("麦克风数据中断，请重新开启")
                self.vad.mode = sensitivity()
                for e in self.vad.feed(bytes(raw)):
                    if e.kind == "speech_start":
                        token = start()
                    if e.duration_ms > 30000:
                        raise RuntimeError("单句超过 30 秒，请分开说")
                    if e.kind == "speech_end" and token is not None:
                        finish(e.pcm, token)
                        token = None
