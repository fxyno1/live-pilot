"""
Pluggable local CPU/GPU ASR engine for Live Pilot v0.6.8.

Supported backends:
- `hybrid`: Fast CPU SenseVoice-Small for low-latency streaming Partial transcripts (~50-115ms,
  0 VRAM) + GPU `faster-whisper` (`large-v3-turbo`, CUDA `int8_float16`, ~880 MiB VRAM on RTX 4060,
  ~220-330ms hot decode) with native dynamic `hotwords` + `initial_prompt` for Final transcripts.
  Automatically falls back cleanly to `qwen3-asr` -> `sensevoice` if CUDA/faster-whisper is unavailable.
- `faster-whisper`: Direct GPU/CPU `faster-whisper` (`large-v3-turbo`) with dynamic hotwords & prompt.
- `sensevoice`: CPU `sherpa-onnx` SenseVoice-Small int8 (default `language="zh"` to prevent Cantonese/EN
  drift on Mandarin/code-switched speech).
- `qwen3-asr`: CPU `sherpa-onnx` Qwen3-ASR-0.6B int8 with native dynamic `hotwords=`.
- `whisper-turbo`: CPU `sherpa-onnx` Whisper-Turbo int8 fallback.
- `auto`: Backward-compatible default resolving `sensevoice` first when installed.
"""

from __future__ import annotations

import os
import queue
import re
import sys
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .voice_models import DEFAULT_MODELS_DIR, DEFAULT_SENSEVOICE_DIR, ensure_sensevoice, ready
from .assistant_local import MicVad

DEFAULT_FASTER_WHISPER_CACHE = DEFAULT_MODELS_DIR / "faster-whisper-cache"

_CUDA_DLLS_REGISTERED = False
_CUDA_DLL_LOCK = threading.Lock()


def ensure_cuda_dlls_registered() -> List[str]:
    """Register pip-installed NVIDIA cuBLAS/cuDNN DLL directories on Windows (idempotent)."""
    global _CUDA_DLLS_REGISTERED
    with _CUDA_DLL_LOCK:
        if _CUDA_DLLS_REGISTERED:
            return []
        added: List[str] = []
        try:
            venv_site = Path(sys.executable).resolve().parent.parent / "Lib" / "site-packages" / "nvidia"
            if venv_site.is_dir():
                for bin_dir in sorted(venv_site.glob("*/bin")):
                    if bin_dir.is_dir():
                        s = str(bin_dir)
                        if hasattr(os, "add_dll_directory"):
                            try:
                                os.add_dll_directory(s)
                            except OSError:
                                pass
                        cur_path = os.environ.get("PATH", "")
                        if s not in cur_path:
                            os.environ["PATH"] = s + os.pathsep + cur_path
                        added.append(s)
        except Exception:
            pass
        _CUDA_DLLS_REGISTERED = True
        return added


def _faster_whisper_available(models_root: Path = DEFAULT_MODELS_DIR) -> bool:
    try:
        ensure_cuda_dlls_registered()
        import faster_whisper  # noqa: F401
        return True
    except Exception:
        return False


def _cuda_ready_for_ct2() -> bool:
    try:
        ensure_cuda_dlls_registered()
        import ctranslate2
        return int(ctranslate2.get_cuda_device_count() or 0) > 0
    except Exception:
        return False


@dataclass(frozen=True)
class ASRResult:
    text: str
    backend: str
    elapsed_ms: float
    language: str = ""
    is_partial: bool = False
    hotwords_count: int = 0
    avg_logprob: Optional[float] = None


def read_wav_pcm16(wav_path: Path) -> tuple[bytes, int]:
    with wave.open(str(wav_path), "rb") as wf:
        sr = wf.getframerate()
        n = wf.getnframes()
        raw = wf.readframes(n)
    return raw, sr


def _pcm16_to_float32(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int = 16000) -> bytes:
    """Fast linear PCM16 mono resampling when native microphone rate differs from 16kHz."""
    if not pcm or src_rate <= 0 or src_rate == dst_rate:
        return pcm
    arr = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if arr.size < 2:
        return pcm
    out_len = max(1, int(round(arr.size * float(dst_rate) / float(src_rate))))
    x_old = np.linspace(0.0, 1.0, arr.size, dtype=np.float32)
    x_new = np.linspace(0.0, 1.0, out_len, dtype=np.float32)
    res = np.interp(x_new, x_old, arr).clip(-32768.0, 32767.0).astype("<i2")
    return res.tobytes()


def sanitize_dynamic_hotwords(raw_words: Sequence[str], *, limit: int = 36) -> List[str]:
    """Filter, deduplicate, and bound dynamic context hotwords (never injects untrusted instructions)."""
    out: List[str] = []
    seen: set[str] = set()
    for w in raw_words or ():
        s = re.sub(r"[\r\n\t]+", " ", str(w or "")).strip()
        if not s or len(s) < 2 or len(s) > 28:
            continue
        # Reject full sentence-like strings or URLs/paths that could pollute ASR biasing
        if any(ch in s for ch in ("http://", "https://", "://", "\\", "{", "}", ";", "。", "？", "！")):
            continue
        k = s.casefold()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def available_asr_backends(models_root: Path = DEFAULT_MODELS_DIR) -> List[str]:
    out: List[str] = []
    if ready(DEFAULT_SENSEVOICE_DIR):
        out.append("sensevoice")
    if _faster_whisper_available(models_root):
        out.append("faster-whisper")
    wt = models_root / "whisper-turbo-int8"
    if (wt / "turbo-encoder.int8.onnx").is_file() and (wt / "turbo-decoder.int8.onnx").is_file():
        out.append("whisper-turbo")
    qa = models_root / "qwen3-asr-0.6b-int8"
    if (qa / "encoder.int8.onnx").is_file() and (qa / "decoder.int8.onnx").is_file():
        out.append("qwen3-asr")
    if "faster-whisper" in out or "sensevoice" in out or "qwen3-asr" in out:
        out.append("hybrid")
    return out


class LocalASREngine:
    """Unified thread-safe local ASR wrapper with dual-stage Partial/Final & dynamic context hotwords."""

    def __init__(
        self,
        backend: str = "auto",
        *,
        models_root: Path = DEFAULT_MODELS_DIR,
        num_threads: int = 8,
        hotwords_provider: Optional[Callable[[], Sequence[str]]] = None,
        sensevoice_language: str = "zh",
        whisper_model_name: str = "large-v3-turbo",
        hangover_ms: int = 960,
        start_ms: int = 128,
        enable_partial: bool = True,
    ) -> None:
        self.models_root = Path(models_root)
        self.num_threads = max(1, int(num_threads))
        self.hotwords_provider = hotwords_provider
        self.sensevoice_language = str(sensevoice_language or "zh")
        self.whisper_model_name = str(whisper_model_name or "large-v3-turbo")
        self._lock = threading.Lock()
        self._partial_lock = threading.Lock()
        self._recognizer: Any = None
        self._partial_recognizer: Any = None
        self._fw_model: Any = None
        self._fw_device: str = ""
        self._fw_failed: bool = False
        self.backend = self._resolve_backend(backend)
        self.vad = MicVad(
            hangover_ms=hangover_ms,
            start_ms=start_ms,
            enable_partial=enable_partial,
        )
        self.load_ms = 0.0
        self.partial_load_ms = 0.0
        self.overflow_count = 0

    def _resolve_backend(self, requested: str) -> str:
        avail = available_asr_backends(self.models_root)
        self.requested_backend = str(requested or "auto")
        req = (requested or "auto").strip().lower()
        cached_whisper = any((self.models_root / "faster-whisper-cache").rglob("model.bin"))
        needs_baseline = (req == "sensevoice" or
                          (req in {"hybrid", "auto"} and not cached_whisper
                           and not {"whisper-turbo", "qwen3-asr"}.intersection(avail)))
        if needs_baseline and "sensevoice" not in avail:
            ensure_sensevoice(DEFAULT_SENSEVOICE_DIR)
            avail.append("sensevoice")
        if req == "hybrid":
            if "faster-whisper" in avail and cached_whisper and _cuda_ready_for_ct2():
                return "hybrid"
            if "qwen3-asr" in avail:
                return "qwen3-asr"
            if "sensevoice" in avail:
                return "sensevoice"
            if "faster-whisper" in avail:
                return "faster-whisper"
            raise FileNotFoundError(f"ASR 混合后端不可用，当前可用：{avail}")
        if req and req != "auto":
            if req in avail:
                return req
            raise FileNotFoundError(f"ASR 模型 {requested} 尚未安装，当前可用：{avail}")
        # Preserve backward-compatible `auto` resolution ("sensevoice" first when installed)
        for pref in ("sensevoice", "qwen3-asr", "faster-whisper", "whisper-turbo"):
            if pref in avail:
                return pref
        raise FileNotFoundError("未找到任何本地 ASR 模型")

    def _load_sensevoice(self) -> Any:
        import sherpa_onnx
        return sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(DEFAULT_SENSEVOICE_DIR / "model.int8.onnx"),
            tokens=str(DEFAULT_SENSEVOICE_DIR / "tokens.txt"),
            num_threads=self.num_threads,
            use_itn=True,
            language=self.sensevoice_language,
            provider="cpu",
        )

    def _load_faster_whisper(self) -> Tuple[Any, str]:
        ensure_cuda_dlls_registered()
        from faster_whisper import WhisperModel
        cache_dir = self.models_root / "faster-whisper-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        local_only = os.getenv("LIVE_PILOT_OFFLINE") == "1" or any(cache_dir.rglob("model.bin"))
        if _cuda_ready_for_ct2():
            try:
                m = WhisperModel(
                    self.whisper_model_name,
                    device="cuda",
                    compute_type="int8_float16",
                    download_root=str(cache_dir),
                    local_files_only=local_only,
                )
                return m, "cuda:int8_float16"
            except Exception:
                pass
        m = WhisperModel(
            self.whisper_model_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=min(8, self.num_threads),
            download_root=str(cache_dir),
            local_files_only=local_only,
        )
        return m, "cpu:int8"

    def _ensure_partial_loaded_locked(self) -> None:
        if self._partial_recognizer is not None:
            return
        if ready(DEFAULT_SENSEVOICE_DIR):
            t0 = time.perf_counter()
            self._partial_recognizer = self._load_sensevoice()
            self.partial_load_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    def _ensure_loaded_locked(self) -> None:
        if self.backend in ("faster-whisper", "hybrid"):
            if self._fw_model is not None or self._fw_failed:
                return
            t0 = time.perf_counter()
            try:
                self._fw_model, self._fw_device = self._load_faster_whisper()
                # Fast 1-second warmup pass so first real user utterance has zero CUDA JIT spike
                segs, _ = self._fw_model.transcribe(
                    np.zeros(16000, dtype=np.float32),
                    language="zh",
                    beam_size=1,
                    best_of=1,
                    temperature=0.0,
                    condition_on_previous_text=False,
                    vad_filter=False,
                )
                list(segs)
                self.load_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                return
            except Exception:
                self._fw_failed = True
                # Graceful zero-crash fallback to SenseVoice CPU!
                if ready(DEFAULT_SENSEVOICE_DIR):
                    self._recognizer = self._load_sensevoice()
                    self.load_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    return
                raise

        if self._recognizer is not None:
            return
        import sherpa_onnx
        t0 = time.perf_counter()
        if self.backend == "sensevoice":
            self._recognizer = self._load_sensevoice()
        elif self.backend == "whisper-turbo":
            d = self.models_root / "whisper-turbo-int8"
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_whisper(
                encoder=str(d / "turbo-encoder.int8.onnx"),
                decoder=str(d / "turbo-decoder.int8.onnx"),
                tokens=str(d / "turbo-tokens.txt"),
                language="",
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
        if self.backend == "hybrid":
            with self._partial_lock:
                self._ensure_partial_loaded_locked()
        with self._lock:
            self._ensure_loaded_locked()
            return self.load_ms

    def _collect_hotwords(self, hotwords: Optional[Sequence[str]]) -> List[str]:
        raw = list(hotwords) if hotwords is not None else (list(self.hotwords_provider()) if self.hotwords_provider else [])
        return sanitize_dynamic_hotwords(raw, limit=32)

    def decode_partial(self, pcm: bytes, sample_rate: int = 16000) -> ASRResult:
        """Fast low-latency CPU partial preview during speech (never executes side effects)."""
        if not pcm or len(pcm) < 3200:
            return ASRResult("", "sensevoice_partial", 0.0, is_partial=True)
        if sample_rate != 16000:
            pcm = resample_pcm16(pcm, sample_rate, 16000)
            sample_rate = 16000
        samples = _pcm16_to_float32(pcm)
        with self._partial_lock:
            self._ensure_partial_loaded_locked()
            rec = self._partial_recognizer
            if rec is None:
                return ASRResult("", "partial_unavailable", 0.0, is_partial=True)
            t0 = time.perf_counter()
            stream = rec.create_stream()
            stream.accept_waveform(sample_rate, samples)
            rec.decode_stream(stream)
            text = str(getattr(stream.result, "text", "") or "").strip()
            lang = str(getattr(stream.result, "lang", "") or "")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return ASRResult(text=text, backend="sensevoice_partial", elapsed_ms=ms, language=lang, is_partial=True)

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
        if sample_rate != 16000:
            pcm = resample_pcm16(pcm, sample_rate, 16000)
            sample_rate = 16000
        samples = _pcm16_to_float32(pcm)
        hw_list = self._collect_hotwords(hotwords)

        with self._lock:
            self._ensure_loaded_locked()
            t0 = time.perf_counter()

            # Path 1: GPU/CPU faster-whisper (`large-v3-turbo`) with native hotwords & dynamic prompt
            fw_model = getattr(self, "_fw_model", None)
            if fw_model is not None and self.backend in ("faster-whisper", "hybrid"):
                hw_str = ", ".join(hw_list) if hw_list else None
                prompt_txt = "以下是普通话或中英文混合的桌面自然口语指令，请准确保留英文软件名、型号、数字与单位，使用简体中文。"
                if hw_list:
                    prompt_txt += " 常见上下文词：" + "、".join(hw_list[:16]) + "。"
                try:
                    segs, info = self._fw_model.transcribe(
                        samples,
                        language="zh",
                        beam_size=1,
                        best_of=1,
                        temperature=0.0,
                        condition_on_previous_text=False,
                        vad_filter=False,
                        initial_prompt=prompt_txt,
                        hotwords=hw_str,
                        no_speech_threshold=0.72,
                    )
                    seg_list = list(segs)
                    text = "".join(str(getattr(s, "text", "") or "") for s in seg_list).strip()
                    lps = [float(getattr(s, "avg_logprob", 0.0)) for s in seg_list if hasattr(s, "avg_logprob")]
                    avg_lp = round(sum(lps) / len(lps), 3) if lps else None
                    lang = str(getattr(info, "language", "zh") or "zh")
                    ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    return ASRResult(
                        text=text,
                        backend=f"faster-whisper({self._fw_device or 'cuda'})",
                        elapsed_ms=ms,
                        language=lang,
                        hotwords_count=len(hw_list),
                        avg_logprob=avg_lp,
                    )
                except Exception:
                    # Runtime fallback (e.g. sudden CUDA OOM) -> decode on CPU SenseVoice without losing the utterance!
                    if self._recognizer is None and ready(DEFAULT_SENSEVOICE_DIR):
                        self._recognizer = self._load_sensevoice()
                    if self._recognizer is None:
                        raise

            # Path 2: sherpa-onnx (qwen3-asr / sensevoice / whisper-turbo)
            if self.backend == "qwen3-asr" and hw_list:
                hw_str = ", ".join(hw_list)
                try:
                    stream = self._recognizer.create_stream(hotwords=hw_str)
                except TypeError:
                    stream = self._recognizer.create_stream()
            else:
                stream = self._recognizer.create_stream()
            stream.accept_waveform(sample_rate, samples)
            self._recognizer.decode_stream(stream)
            text = str(getattr(stream.result, "text", "") or "").strip()
            lang = str(getattr(stream.result, "lang", "") or "")
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            eff_backend = "sensevoice_fallback" if self.backend in ("faster-whisper", "hybrid") else self.backend
        return ASRResult(text=text, backend=eff_backend, elapsed_ms=ms, language=lang, hotwords_count=len(hw_list))

    @staticmethod
    def _select_input_stream_params(sd_mod: Any) -> Tuple[Optional[int], int]:
        """Prefer low-latency WASAPI default input device when available; otherwise fall back safely."""
        try:
            hostapis = sd_mod.query_hostapis()
            wasapi_idx = next(
                (i for i, h in enumerate(hostapis) if "wasapi" in str(h.get("name", "")).lower()),
                None,
            )
            if wasapi_idx is not None:
                def_in = int(hostapis[wasapi_idx].get("default_input_device", -1))
                if def_in >= 0:
                    dev_info = sd_mod.query_devices(def_in)
                    if int(dev_info.get("max_input_channels", 0)) >= 1:
                        sr = int(round(float(dev_info.get("default_samplerate") or 16000)))
                        return def_in, sr if sr in (16000, 44100, 48000) else 16000
        except Exception:
            pass
        return None, 16000

    def listen(
        self,
        done,
        start,
        finish,
        ready,
        sensitivity=lambda: "轻声",
        *,
        on_partial: Optional[Callable[[bytes, Any], None]] = None,
    ):
        """Callback-queued resilient microphone listener (survives transient overflows, resamples cleanly)."""
        import sounddevice as sd
        self.vad.mode = sensitivity()
        self.vad.reset()
        audio_q: "queue.Queue[bytes]" = queue.Queue(maxsize=128)
        dev_idx, native_sr = self._select_input_stream_params(sd)
        block_frames = max(256, int(round(native_sr * 0.032)))  # ~32ms frames

        def _audio_cb(indata, _frames, _time_info, status):
            if status:
                self.overflow_count += 1
            try:
                audio_q.put_nowait(bytes(indata))
            except queue.Full:
                self.overflow_count += 1
                try:
                    audio_q.get_nowait()
                    audio_q.put_nowait(bytes(indata))
                except Exception:
                    pass

        stream_kwargs: Dict[str, Any] = {
            "samplerate": native_sr,
            "channels": 1,
            "dtype": "int16",
            "blocksize": block_frames,
            "latency": "low",
            "callback": _audio_cb,
        }
        if dev_idx is not None:
            stream_kwargs["device"] = dev_idx

        try:
            ctx = sd.RawInputStream(**stream_kwargs)
        except Exception:
            # Fallback to default 16kHz host API if WASAPI exclusive/shared sample rate refused
            native_sr = 16000
            stream_kwargs.pop("device", None)
            stream_kwargs["samplerate"] = 16000
            stream_kwargs["blocksize"] = 512
            ctx = sd.RawInputStream(**stream_kwargs)

        with ctx:
            ready()
            token = None
            while not done.is_set():
                try:
                    raw = audio_q.get(timeout=0.08)
                except queue.Empty:
                    continue
                if done.is_set():
                    break
                pcm16k = resample_pcm16(raw, native_sr, 16000) if native_sr != 16000 else raw
                self.vad.mode = sensitivity()
                for e in self.vad.feed(pcm16k):
                    if e.kind == "speech_start":
                        token = start()
                    elif e.kind == "speech_partial" and token is not None and on_partial is not None:
                        try:
                            on_partial(e.pcm, token)
                        except Exception:
                            pass
                    if e.duration_ms > 30000:
                        if token is not None:
                            finish(e.pcm, token)
                            token = None
                        self.vad.reset()
                        break
                    if e.kind == "speech_end" and token is not None:
                        finish(e.pcm, token)
                        token = None
