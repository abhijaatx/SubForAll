"""Unit tests for core.tts_backend.sarvam_tts (offline, mocked HTTP)."""

import base64
import io
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from core.tts_backend import sarvam_tts as stts
from core.utils import sarvam_client as sc


def _make_wav_bytes(frames=240, rate=24000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x01\x00" * frames)
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text
        self.headers = {}

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self, audio_bytes):
        self.audio_bytes = audio_bytes
        self.calls = []

    def request(self, method, url, headers=None, json=None, data=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        encoded = base64.b64encode(self.audio_bytes).decode("ascii")
        return _FakeResponse(200, {"request_id": "req-tts-1", "audios": [encoded]})


class SarvamTtsTests(unittest.TestCase):
    def test_distinct_voices_per_speaker_consistent_across_languages(self):
        v0 = stts.select_voice("SPEAKER_00", model="bulbul:v4-flash")
        v1 = stts.select_voice("SPEAKER_01", model="bulbul:v4-flash")
        self.assertNotEqual(v0, v1)
        self.assertEqual(v0, stts.select_voice("0", model="bulbul:v4-flash"))
        self.assertEqual(v1, stts.select_voice("speaker_1", model="bulbul:v4-flash"))

    def test_v3_bare_speaker_rejected_for_v4_flash(self):
        with self.assertRaisesRegex(sc.SarvamConfigError, "bulbul:v3"):
            stts.select_voice("0", model="bulbul:v4-flash", speaker_voices={"0": "shubh"})

    def test_missing_api_key_fails_without_http_call(self):
        session = _FakeSession(_make_wav_bytes())
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(sc.SarvamConfigError, "SARVAM_API_KEY"):
                stts.synthesize_bytes(
                    "வணக்கம்",
                    language="ta-IN",
                    cache=sc.SarvamCache(tmp),
                    rate_limiter=sc.TokenBucket(6000, sleeper=lambda _: None),
                    usage_logger=sc.UsageLogger(Path(tmp) / "usage.jsonl"),
                    http_session=session,
                )
        self.assertEqual(session.calls, [])

    def test_request_payload_decoding_cache_hit_and_cost_log(self):
        wav = _make_wav_bytes(frames=480)
        session = _FakeSession(wav)
        task_df = pd.DataFrame({"number": [1, 2], "speaker_id": ["0", "1"]})

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SARVAM_API_KEY": "sk-tts"}, clear=True):
            cache = sc.SarvamCache(tmp)
            limiter = sc.TokenBucket(6000, sleeper=lambda _: None)
            logger = sc.UsageLogger(Path(tmp) / "usage.jsonl")
            out1 = Path(tmp) / "1.wav"
            out2 = Path(tmp) / "2.wav"

            stts.sarvam_tts(
                "வணக்கம் நண்பா",
                str(out1),
                number=1,
                task_df=task_df,
                language="ta",
                model="bulbul:v4-flash",
                pace=1.1,
                cache=cache,
                rate_limiter=limiter,
                usage_logger=logger,
                http_session=session,
            )
            stts.sarvam_tts(
                "வணக்கம் நண்பா",
                str(out1),
                number=1,
                task_df=task_df,
                language="ta",
                model="bulbul:v4-flash",
                pace=1.1,
                cache=cache,
                rate_limiter=limiter,
                usage_logger=logger,
                http_session=session,
            )
            stts.sarvam_tts(
                "நான் நன்றாக இருக்கிறேன்",
                str(out2),
                number=2,
                task_df=task_df,
                language="ta",
                model="bulbul:v4-flash",
                cache=cache,
                rate_limiter=limiter,
                usage_logger=logger,
                http_session=session,
            )

            self.assertEqual(len(session.calls), 2)  # second call for line 1 was cached
            call0, call1 = session.calls
            self.assertEqual(call0["url"], "https://api.sarvam.ai/text-to-speech")
            self.assertEqual(call0["headers"]["api-subscription-key"], "sk-tts")
            self.assertEqual(call0["json"]["language_code"], "ta-IN")
            self.assertEqual(call0["json"]["model"], "bulbul:v4-flash")
            self.assertEqual(call0["json"]["pace"], 1.1)
            self.assertNotEqual(call0["json"]["speaker"], call1["json"]["speaker"])
            self.assertEqual(out1.read_bytes(), wav)
            self.assertEqual(out2.read_bytes(), wav)

            summary = logger.summarize()
            self.assertEqual(summary["calls"], 3)
            self.assertEqual(summary["cache_hits"], 1)
            self.assertGreater(summary["total_inr"], 0.0)

    def test_long_text_splits_and_concatenates_wav(self):
        wav = _make_wav_bytes(frames=100)
        session = _FakeSession(wav)
        long_text = ("This is a long sentence for chunked Bulbul synthesis. " * 60).strip()
        self.assertGreater(len(long_text), 2500)

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SARVAM_API_KEY": "sk-tts"}, clear=True):
            result = stts.synthesize_bytes(
                long_text,
                language="en-IN",
                cache=sc.SarvamCache(tmp),
                rate_limiter=sc.TokenBucket(6000, sleeper=lambda _: None),
                usage_logger=sc.UsageLogger(Path(tmp) / "usage.jsonl"),
                http_session=session,
            )
        self.assertGreaterEqual(len(session.calls), 2)
        with wave.open(io.BytesIO(result), "rb") as reader:
            self.assertEqual(reader.getnframes(), 100 * len(session.calls))

    def test_tts_provider_registered_without_storing_key_in_config(self):
        from core.st_utils.tts_settings import KEY_PATHS, PROVIDERS

        self.assertEqual(PROVIDERS["Sarvam AI"], ("sarvam",))
        self.assertNotIn("Sarvam AI", KEY_PATHS)


if __name__ == "__main__":
    unittest.main()
