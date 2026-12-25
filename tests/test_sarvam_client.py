"""Unit tests for core.utils.sarvam_client (offline, mocked HTTP)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from core.utils import sarvam_client as sc


class _FakeResponse:
    def __init__(self, status_code=200, body=None, text="", headers=None):
        self.status_code = status_code
        self._body = body
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._body


class _FakeSession:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, url, headers=None, json=None, data=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json, "data": data})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class SarvamClientTests(unittest.TestCase):
    def test_missing_or_placeholder_api_key_fails_clearly(self):
        for env in ({}, {"SARVAM_API_KEY": ""}, {"SARVAM_API_KEY": "YOUR_KEY_HERE"}):
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(sc.SarvamConfigError, "SARVAM_API_KEY"):
                    sc.get_api_key()

    def test_auth_headers_uses_api_subscription_key(self):
        with patch.dict(os.environ, {"SARVAM_API_KEY": "sk-test-123"}, clear=True):
            headers = sc.auth_headers()
        self.assertEqual(headers["api-subscription-key"], "sk-test-123")
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_normalize_language_codes(self):
        self.assertEqual(sc.normalize_language_code("hi"), "hi-IN")
        self.assertEqual(sc.normalize_language_code("தமிழ்"), "ta-IN")
        self.assertEqual(sc.normalize_language_code("Telugu"), "te-IN")
        self.assertEqual(sc.normalize_language_code("or"), "od-IN")
        self.assertEqual(sc.normalize_language_code("or-IN"), "od-IN")
        self.assertEqual(sc.normalize_language_code("auto", allow_auto=True, auto_value="unknown"), "unknown")
        self.assertTrue(sc.is_core_language("mr"))
        self.assertFalse(sc.is_core_language("as-IN"))
        with self.assertRaises(ValueError):
            sc.normalize_language_code("auto", allow_auto=False)
        with self.assertRaises(ValueError):
            sc.normalize_language_code("zh-CN")

    def test_cache_and_usage_logger_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = sc.SarvamCache(tmp)
            logger = sc.UsageLogger(Path(tmp) / "usage.jsonl")

            key = sc.build_cache_key("tts", "bulbul:v4-flash", {"lang": "ta-IN"}, "hello")
            self.assertIsNone(cache.get_bytes("tts", key, "wav"))
            cache.put_bytes("tts", key, b"RIFFDATA", "wav")
            self.assertEqual(cache.get_bytes("tts", key, "wav"), b"RIFFDATA")

            jkey = sc.build_cache_key("translate", "mayura:v1", {"mode": "formal"}, "hi")
            cache.put_json("translate", jkey, {"translated_text": "வணக்கம்"})
            self.assertEqual(cache.get_json("translate", jkey)["translated_text"], "வணக்கம்")

            logger.record(kind="tts", model="bulbul:v4-flash", cache_key=key, estimated_cost_inr=0.25, cached=False)
            logger.record(kind="tts", model="bulbul:v4-flash", cache_key=key, estimated_cost_inr=0.25, cached=True)
            summary = logger.summarize()
            self.assertEqual(summary["calls"], 2)
            self.assertEqual(summary["cache_hits"], 1)
            self.assertAlmostEqual(summary["total_inr"], 0.25)

    def test_token_bucket_throttles_when_empty(self):
        now = [0.0]
        sleeps = []

        def fake_clock():
            return now[0]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        bucket = sc.TokenBucket(rate_per_minute=60, clock=fake_clock, sleeper=fake_sleep)
        self.assertEqual(bucket.acquire(), 0.0)
        waited = bucket.acquire()
        self.assertAlmostEqual(waited, 1.0, places=3)
        self.assertEqual(len(sleeps), 1)

    def test_retry_on_429_and_connection_error_with_backoff(self):
        sleeps = []
        session = _FakeSession([
            requests.ConnectionError("transient"),
            _FakeResponse(429, text="rate limited", headers={"Retry-After": "0.5"}),
            _FakeResponse(200, body={"ok": True}),
        ])
        limiter = sc.TokenBucket(rate_per_minute=6000, sleeper=lambda _: None)
        result = sc.sarvam_post_json(
            "/translate",
            {"input": "hi"},
            api_key="secret-key",
            rate_limiter=limiter,
            http_session=session,
            sleeper=sleeps.append,
        )
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(sleeps, [1.0, 0.5])

    def test_non_retryable_errors_fail_fast_and_redact_key(self):
        for status, snippet in ((401, "auth"), (402, "insufficient credits"), (400, "HTTP 400")):
            with self.subTest(status=status):
                session = _FakeSession([_FakeResponse(status, text="bad secret-key-xyz")])
                limiter = sc.TokenBucket(rate_per_minute=6000, sleeper=lambda _: None)
                with self.assertRaises(sc.SarvamAPIError) as ctx:
                    sc.sarvam_post_json(
                        "/translate",
                        {"input": "hi"},
                        api_key="secret-key-xyz",
                        rate_limiter=limiter,
                        http_session=session,
                        sleeper=lambda _: None,
                    )
                self.assertEqual(len(session.calls), 1)
                self.assertNotIn("secret-key-xyz", str(ctx.exception))
                self.assertIn("[REDACTED]", str(ctx.exception))
                self.assertIn(snippet.lower(), str(ctx.exception).lower())

    def test_cost_estimates(self):
        self.assertAlmostEqual(sc.estimate_cost_inr("stt", duration_seconds=60, diarized=True), 0.75)
        self.assertAlmostEqual(sc.estimate_cost_inr("stt", duration_seconds=60, diarized=False), 0.5)
        self.assertAlmostEqual(sc.estimate_cost_inr("translate", chars=1000), 2.0)
        self.assertAlmostEqual(sc.estimate_cost_inr("tts", model="bulbul:v4-flash", chars=1000), 2.0)
        self.assertAlmostEqual(sc.estimate_cost_inr("tts", model="bulbul:v3", chars=1000), 3.0)


if __name__ == "__main__":
    unittest.main()
