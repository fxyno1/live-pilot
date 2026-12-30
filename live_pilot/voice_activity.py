"""Live Pilot's streaming 16 kHz mono PCM16 endpoint detector."""
from dataclasses import dataclass
from importlib.metadata import distribution

import numpy as np


@dataclass(frozen=True)
class SpeechEvent:
    kind: str
    pcm: bytes
    duration_ms: float


@dataclass
class VadSettings:
    speech_dbfs: float = -46.0
    silero_threshold: float = 0.46


class SileroStream:
    """Run the Silero v6 ONNX asset shipped in the faster-whisper wheel on CPU."""

    def __init__(self):
        import onnxruntime as ort

        model = distribution("faster-whisper").locate_file("faster_whisper/assets/silero_vad_v6.onnx")
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self.reset()

    def reset(self):
        self.context = np.zeros((1, 576), dtype=np.float32)
        self.h = np.zeros((1, 1, 128), dtype=np.float32)
        self.c = np.zeros_like(self.h)

    def probability(self, samples):
        self.context[0, 64:] = samples
        probs, self.h, self.c = self.session.run(None, {"input": self.context, "h": self.h, "c": self.c})
        self.context[0, :64] = samples[-64:]
        return float(probs.item())


class VoiceActivity:
    """Confirm sustained speech, emit bounded partials, and wait for the trailing pause."""

    def __init__(self, *, start_ms, hangover_ms, partial, model=None):
        self.cfg = VadSettings()
        self.model = model if model is not None else SileroStream()
        self.start_ms = start_ms
        self.hangover_ms = max(32, hangover_ms)
        self.partial = partial
        self.reset()

    def reset(self):
        self.model.reset()
        self.in_speech = False
        self.audio = bytearray()
        self.silence_ms = 0
        self.next_partial_ms = 420

    def feed(self, pcm: bytes) -> list[SpeechEvent]:
        if len(pcm) != 1024:
            raise ValueError("Expected 512 mono PCM16 samples")
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        probability = self.model.probability(samples)
        active = (probability >= self.cfg.silero_threshold and
                  np.mean(samples * samples) >= 10 ** (self.cfg.speech_dbfs / 10))
        if not self.in_speech and not active:
            self.audio.clear()
            return []
        self.audio.extend(pcm)
        duration = len(self.audio) // 32
        if not self.in_speech:
            if duration < self.start_ms:
                return []
            self.in_speech = True
            return [SpeechEvent("speech_start", bytes(self.audio), duration)]

        self.silence_ms = 0 if active else self.silence_ms + 32
        if self.silence_ms >= self.hangover_ms or duration >= 30_000:
            event = SpeechEvent("speech_end", bytes(self.audio), duration)
            self.reset()
            return [event]
        if self.partial and active and duration >= self.next_partial_ms:
            self.next_partial_ms = duration + 360
            return [SpeechEvent("speech_partial", bytes(self.audio), duration)]
        return []
