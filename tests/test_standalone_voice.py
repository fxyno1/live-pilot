"""Voice regression checks. No microphone, remote service, or interactive window."""
import ast
import hashlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from live_pilot import voice_models
from live_pilot.assistant_local import MicVad
from live_pilot.asr_engine import read_wav_pcm16
from live_pilot.paths import ROOT
from live_pilot.voice_activity import VoiceActivity


class StandaloneVoiceTests(unittest.TestCase):
    def test_no_external_agent_imports(self):
        for p in (ROOT / "live_pilot").rglob("*.py"):
            for node in ast.walk(ast.parse(p.read_text("utf-8-sig"))):
                if isinstance(node, ast.ImportFrom):
                    self.assertNotEqual((node.module or "").split(".")[0], "skydive_agent", p)
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name.split(".")[0], "skydive_agent", p)

    def test_stream_events_and_reset(self):
        model = Mock()
        vad = VoiceActivity(start_ms=128, hangover_ms=96, partial=True, model=model)
        def feed(score):
            model.probability.return_value = score
            return vad.feed(b"\x00\x10" * 512)
        for _ in range(3):
            self.assertFalse(feed(.9))
        self.assertFalse(feed(.1))
        events = [e for _ in range(14) for e in feed(.9)]
        self.assertEqual([e.kind for e in events], ["speech_start", "speech_partial"])
        self.assertEqual(events[0].duration_ms, 128)
        for _ in range(2):
            self.assertFalse(feed(.1))
        self.assertTrue(vad.in_speech)
        self.assertEqual(feed(.1)[0].kind, "speech_end")
        self.assertFalse(vad.in_speech)
        self.assertFalse(feed(.9))

    def test_real_silero_samples(self):
        vad = MicVad(enable_partial=True)
        self.assertEqual(vad.feed(bytes(32000)), [])
        for i in range(1, 4):
            vad.reset()
            pcm, rate = read_wav_pcm16(ROOT / f"live_pilot/voice_samples/{i}.wav")
            self.assertEqual(rate, 16000)
            events = vad.feed(pcm + bytes(32000))
            kinds = [e.kind for e in events]
            self.assertEqual(kinds.count("speech_start"), 1, i)
            self.assertEqual(kinds.count("speech_end"), 1, i)
            self.assertEqual(kinds[-1], "speech_end")
            self.assertLessEqual(len(events[-1].pcm), len(pcm) + 32000)

    def test_offline_and_existing_files(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, LIVE_PILOT_OFFLINE="1"), \
                patch.object(voice_models, "urlopen") as fetch:
            dest = Path(d)
            with self.assertRaises(FileNotFoundError):
                voice_models.ensure_sensevoice(dest)
            for name in voice_models.FILES:
                (dest / name).write_bytes(b"custom")
            self.assertEqual(voice_models.ensure_sensevoice(dest), dest)
            fetch.assert_not_called()

    def test_bad_download_is_never_installed(self):
        with tempfile.TemporaryDirectory() as d, patch.object(voice_models, "urlopen") as fetch:
            target = Path(d) / "tokens.txt"
            digest = hashlib.sha256(b"abc").hexdigest()
            fetch.return_value = io.BytesIO(b"bad")
            with self.assertRaises(ValueError):
                voice_models._download(target, 3, digest)
            self.assertEqual(list(Path(d).iterdir()), [])
            fetch.return_value = io.BytesIO(b"abc")
            voice_models._download(target, 3, digest)
            self.assertEqual(target.read_bytes(), b"abc")
