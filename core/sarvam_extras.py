"""Additional Sarvam products used by DubKaro.

- Transliteration: Roman-script captions (Hinglish/Tanglish).
- Language identification: detect an uploaded clip's source language.
- Sarvam-105B chat: per-language titles/descriptions for publishing.

Endpoints per docs.sarvam.ai; unit-tested with mocked HTTP, no live calls
without SARVAM_API_KEY in the environment.
"""
from core.utils.sarvam_client import sarvam_post_json


def transliterate(text, source_language_code, target_language_code, **kw):
    return sarvam_post_json("/transliterate", {
        "input": text,
        "source_language_code": source_language_code,
        "target_language_code": target_language_code,
    }, **kw)


def identify_language(text, **kw):
    return sarvam_post_json("/text-lid", {"input": text}, **kw)


def generate_title(transcript, language_name, **kw):
    return sarvam_post_json("/v1/chat/completions", {
        "model": "sarvam-105b",
        "messages": [
            {"role": "system", "content": "Write short, catchy video titles."},
            {"role": "user", "content":
             f"One {language_name} title (max 8 words) for this video:\n{transcript}"},
        ],
    }, **kw)
