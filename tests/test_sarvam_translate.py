"""Unit tests for core.translate_sarvam (offline, mocked HTTP)."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core import translate_sarvam as ts
from core.utils import sarvam_client as sc


class _FakeResponse:
    def __init__(self, status_code=200, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text
        self.headers = {}

    def json(self):
        return self._body


class _FakeTranslateSession:
    def __init__(self, mapper):
        self.mapper = mapper
        self.calls = []

    def request(self, method, url, headers=None, json=None, data=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        translated = self.mapper(json["input"])
        return _FakeResponse(200, {
            "request_id": "req-tr-1",
            "translated_text": translated,
            "source_language_code": json["source_language_code"],
        })


class SarvamTranslateTests(unittest.TestCase):
    def test_build_payload_mayura_and_sarvam_translate_rules(self):
        p = ts.build_translate_payload(
            "नमस्ते दोस्त",
            source_language="auto",
            target_language="ta",
            mode="modern-colloquial",
            speaker_gender="male",
            output_script="spoken-form-in-native",
            numerals_format="international",
        )
        self.assertEqual(p["model"], "mayura:v1")
        self.assertEqual(p["source_language_code"], "auto")
        self.assertEqual(p["target_language_code"], "ta-IN")
        self.assertEqual(p["mode"], "modern-colloquial")
        self.assertEqual(p["speaker_gender"], "Male")
        self.assertEqual(p["output_script"], "spoken-form-in-native")

        # Non-Mayura language auto-routes to sarvam-translate:v1 (formal only, explicit source required).
        p2 = ts.build_translate_payload(
            "Hello",
            source_language="en",
            target_language="as-IN",
            mode="modern-colloquial",
        )
        self.assertEqual(p2["model"], "sarvam-translate:v1")
        self.assertEqual(p2["mode"], "formal")

        with self.assertRaises(ValueError):
            ts.build_translate_payload("Hello", source_language="auto", target_language="as-IN")

        with self.assertRaisesRegex(sc.SarvamConfigError, "outside Mayura"):
            ts.build_translate_payload("Hello", source_language="en", target_language="as-IN", model="mayura:v1")

    def test_provider_selection_preserves_llm_default(self):
        self.assertFalse(ts.should_use_sarvam_translation("ta-IN", provider="llm"))
        self.assertTrue(ts.should_use_sarvam_translation("ta-IN", provider="sarvam"))
        self.assertTrue(ts.should_use_sarvam_translation("te-IN", provider="auto"))
        self.assertFalse(ts.should_use_sarvam_translation("zh-CN", provider="auto"))

    def test_translate_lines_preserves_boundaries_and_caches(self):
        session = _FakeTranslateSession(lambda s: "\n".join(f"TA:{line}" for line in s.split("\n")))
        lines = ["नमस्ते", "कैसे हो?"]

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SARVAM_API_KEY": "sk-tr"}, clear=True):
            cache = sc.SarvamCache(tmp)
            limiter = sc.TokenBucket(6000, sleeper=lambda _: None)
            logger = sc.UsageLogger(Path(tmp) / "usage.jsonl")

            out1 = ts.translate_lines_sarvam(
                lines,
                source_language="hi",
                target_language="ta",
                mode="modern-colloquial",
                cache=cache,
                rate_limiter=limiter,
                usage_logger=logger,
                http_session=session,
            )
            out2 = ts.translate_lines_sarvam(
                lines,
                source_language="hi",
                target_language="ta",
                mode="modern-colloquial",
                cache=cache,
                rate_limiter=limiter,
                usage_logger=logger,
                http_session=session,
            )
            self.assertEqual(out1, ["TA:नमस्ते", "TA:कैसे हो?"])
            self.assertEqual(out2, out1)
            self.assertEqual(len(session.calls), 1)
            self.assertEqual(session.calls[0]["url"], "https://api.sarvam.ai/translate")
            self.assertEqual(session.calls[0]["headers"]["api-subscription-key"], "sk-tr")
            self.assertEqual(logger.summarize()["cache_hits"], 1)

    def test_line_count_mismatch_falls_back_to_per_line_calls(self):
        # Simulate API collapsing a multi-line batch into a single line.
        session = _FakeTranslateSession(lambda s: s.replace("\n", " ") if "\n" in s else f"MR:{s}")
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"SARVAM_API_KEY": "sk-tr"}, clear=True):
            out = ts.translate_lines_sarvam(
                ["line one", "line two"],
                source_language="en",
                target_language="mr",
                mode="formal",
                cache=sc.SarvamCache(tmp),
                rate_limiter=sc.TokenBucket(6000, sleeper=lambda _: None),
                usage_logger=sc.UsageLogger(Path(tmp) / "usage.jsonl"),
                http_session=session,
            )
        self.assertEqual(out, ["MR:line one", "MR:line two"])
        self.assertEqual(len(session.calls), 3)  # 1 collapsed batch + 2 per-line fallbacks

    def test_missing_api_key_fails_clearly(self):
        session = _FakeTranslateSession(lambda s: s)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(sc.SarvamConfigError, "SARVAM_API_KEY"):
                ts.translate_text(
                    "hello",
                    source_language="en",
                    target_language="bn",
                    cache=sc.SarvamCache(tmp),
                    rate_limiter=sc.TokenBucket(6000, sleeper=lambda _: None),
                    usage_logger=sc.UsageLogger(Path(tmp) / "usage.jsonl"),
                    http_session=session,
                )
        self.assertEqual(session.calls, [])


if __name__ == "__main__":
    unittest.main()
