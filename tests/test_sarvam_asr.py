"""Unit tests for core.asr_backend.sarvam_asr (offline, mocked HTTP)."""

import io
import os
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from core.asr_backend import sarvam_asr as sasr
from core.utils import sarvam_client as sc


def _make_wav_bytes(seconds=2.0, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


DIARIZED_RESPONSE = {
    "language_code": "hi-IN",
    "transcript": "नमस्ते भाई कैसा है मैं बढ़िया हूं",
    "diarized_transcript": {
        "entries": [
            {"transcript": "नमस्ते भाई कैसा है", "start_time_seconds": 0.0, "end_time_seconds": 1.6, "speaker_id": "0"},
            {"transcript": "मैं बढ़िया हूं", "start_time_seconds": 1.8, "end_time_seconds": 3.0, "speaker_id": "1"},
        ]
    },
    "words": [
        {"text": "नमस्ते", "start": 0.0, "end": 0.5},
        {"text": "भाई", "start": 0.55, "end": 0.9},
        {"text": "कैसा", "start": 0.95, "end": 1.3},
        {"text": "है", "start": 1.32, "end": 1.6},
        {"text": "मैं", "start": 1.8, "end": 2.1},
        {"text": "बढ़िया", "start": 2.15, "end": 2.65},
        {"text": "हूं", "start": 2.68, "end": 3.0},
    ],
}


class _FakeResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text
        self.headers = {}

    def json(self):
        return self._body


class _FakeBatchSession:
    def __init__(self, final_state="Completed"):
        self.final_state = final_state
        self.calls = []
        self.status_polls = 0

    def request(self, method, url, headers=None, json=None, data=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers or {}, "json": json, "data": data})
        if method == "POST" and url.endswith("/speech-to-text/job/v1"):
            return _FakeResponse(202, {"job_id": "job-123", "job_state": "Accepted", "storage_container_type": "Azure_V1"})
        if method == "POST" and url.endswith("/upload-files"):
            fname = json["files"][0]
            return _FakeResponse(200, {"upload_urls": {fname: {"file_url": f"https://storage.blob.core.windows.net/in/{fname}?sas=1"}}})
        if method == "PUT" and "blob.core.windows.net/in/" in url:
            return _FakeResponse(201, text="")
        if method == "POST" and url.endswith("/job-123/start"):
            return _FakeResponse(200, {"job_state": "Pending"})
        if method == "GET" and url.endswith("/job-123/status"):
            self.status_polls += 1
            if self.status_polls == 1:
                return _FakeResponse(200, {"job_id": "job-123", "job_state": "Running"})
            return _FakeResponse(200, {
                "job_id": "job-123",
                "job_state": self.final_state,
                "error_message": "boom" if self.final_state == "Failed" else None,
                "job_details": [{"outputs": [{"file_name": "0.json"}]}],
            })
        if method == "POST" and url.endswith("/download-files"):
            return _FakeResponse(200, {"download_urls": {"0.json": {"file_url": "https://storage.blob.core.windows.net/out/0.json?sas=2"}}})
        if method == "GET" and "blob.core.windows.net/out/0.json" in url:
            return _FakeResponse(200, DIARIZED_RESPONSE)
        raise AssertionError(f"Unexpected call: {method} {url}")


class SarvamAsrTests(unittest.TestCase):
    def test_build_job_parameters_enforces_keyterm_limits(self):
        terms = [f"term_{i}_" + ("x" * 70) for i in range(60)]
        params = sasr.build_job_parameters(language="auto", num_speakers=2, keyterms=terms)
        self.assertEqual(params["model"], "saaras:v4")
        self.assertEqual(params["language_code"], "unknown")
        self.assertTrue(params["with_diarization"])
        self.assertEqual(params["timestamp_granularity"], "word")
        self.assertEqual(params["num_speakers"], 2)
        self.assertEqual(len(params["keyterms"]), 50)
        self.assertTrue(all(len(t) <= 64 for t in params["keyterms"]))

    def test_saaras2whisper_preserves_speakers_words_and_offset(self):
        converted = sasr.saaras2whisper(DIARIZED_RESPONSE, offset=10.0)
        self.assertEqual(converted["language"], "hi")
        self.assertEqual(len(converted["segments"]), 2)
        seg0, seg1 = converted["segments"]
        self.assertEqual(seg0["speaker_id"], "0")
        self.assertEqual(seg1["speaker_id"], "1")
        self.assertEqual(seg0["start"], 10.0)
        self.assertEqual(seg0["end"], 11.6)
        self.assertEqual([w["word"] for w in seg0["words"]], ["नमस्ते", "भाई", "कैसा", "है"])
        self.assertEqual(seg1["words"][0]["start"], 11.8)

    def test_saaras2whisper_legacy_timestamps_and_plain_transcript_fallback(self):
        legacy = {
            "language_code": "ta-IN",
            "transcript": "vanakkam nanba",
            "timestamps": {"words": ["vanakkam", "nanba"], "start_time_seconds": [0.1, 0.7], "end_time_seconds": [0.6, 1.2]},
        }
        res = sasr.saaras2whisper(legacy)
        self.assertEqual(res["language"], "ta")
        self.assertEqual(len(res["segments"][0]["words"]), 2)

        plain = {"language_code": "mr-IN", "transcript": "नमस्कार"}
        res_plain = sasr.saaras2whisper(plain)
        self.assertEqual(res_plain["segments"][0]["text"], "नमस्कार")

    def test_batch_lifecycle_upload_poll_download_and_cache(self):
        audio = _make_wav_bytes(seconds=4.0)
        session = _FakeBatchSession()

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SARVAM_API_KEY": "sk-asr"}, clear=True):
            cache = sc.SarvamCache(tmp)
            limiter = sc.TokenBucket(6000, sleeper=lambda _: None)
            logger = sc.UsageLogger(Path(tmp) / "usage.jsonl")

            res1 = sasr.run_batch_transcription(
                audio,
                filename="hero.wav",
                language="hi",
                with_diarization=True,
                num_speakers=2,
                cache=cache,
                rate_limiter=limiter,
                usage_logger=logger,
                http_session=session,
                sleeper=lambda _: None,
            )
            calls_after_first = len(session.calls)
            res2 = sasr.run_batch_transcription(
                audio,
                filename="hero.wav",
                language="hi",
                with_diarization=True,
                num_speakers=2,
                cache=cache,
                rate_limiter=limiter,
                usage_logger=logger,
                http_session=session,
                sleeper=lambda _: None,
            )

            self.assertEqual(res1, res2)
            self.assertEqual(len(session.calls), calls_after_first)  # cache hit = zero extra calls

            # Verify pre-signed PUT never leaks API key and sets Azure header.
            put_call = next(c for c in session.calls if c["method"] == "PUT")
            self.assertNotIn("api-subscription-key", put_call["headers"])
            self.assertEqual(put_call["headers"]["x-ms-blob-type"], "BlockBlob")

            # Verify download-files received filename from job_details[].outputs[].file_name
            dl_call = next(c for c in session.calls if c["url"].endswith("/download-files"))
            self.assertEqual(dl_call["json"]["files"], ["0.json"])

            summary = logger.summarize()
            self.assertEqual(summary["calls"], 2)
            self.assertEqual(summary["cache_hits"], 1)
            # 4 seconds diarized at ₹45/hr = ₹0.05
            self.assertAlmostEqual(summary["total_inr"], 0.05, places=4)

    def test_failed_batch_job_raises(self):
        session = _FakeBatchSession(final_state="Failed")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SARVAM_API_KEY": "sk-asr"}, clear=True):
            with self.assertRaisesRegex(sc.SarvamAPIError, "failed"):
                sasr.run_batch_transcription(
                    _make_wav_bytes(),
                    cache=sc.SarvamCache(tmp),
                    rate_limiter=sc.TokenBucket(6000, sleeper=lambda _: None),
                    usage_logger=sc.UsageLogger(Path(tmp) / "usage.jsonl"),
                    http_session=session,
                    sleeper=lambda _: None,
                )

    def test_missing_api_key_fails_before_http(self):
        session = _FakeBatchSession()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(sc.SarvamConfigError, "SARVAM_API_KEY"):
                sasr.run_batch_transcription(
                    _make_wav_bytes(),
                    cache=sc.SarvamCache(tmp),
                    rate_limiter=sc.TokenBucket(6000, sleeper=lambda _: None),
                    usage_logger=sc.UsageLogger(Path(tmp) / "usage.jsonl"),
                    http_session=session,
                    sleeper=lambda _: None,
                )
        self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
