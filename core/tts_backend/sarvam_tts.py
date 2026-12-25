"""Sarvam AI Bulbul Text-to-Speech backend for VideoLingo / DubKaro.

Verified against Sarvam AI documentation (2026-12-25):
- Endpoint: POST https://api.sarvam.ai/text-to-speech
  Docs: https://docs.sarvam.ai/api-reference-docs/text-to-speech/convert
- Auth header: `api-subscription-key` (read strictly from `SARVAM_API_KEY` env var)
- Models:
  - `bulbul:v4-flash` (default; 200+ persona IDs of form `<name>_<lang>_<style>`, e.g.
    `shubh_enhi_ads`, `simran_en_customer`, `kavya_hi_conversational`, `ishita_hi_devotional`)
  - `bulbul:v3` (classic flat speaker list: `shubh`, `priya`, `rahul`, `simran`, ...)
  Note: classic v3 single-name IDs are NOT valid on `bulbul:v4-flash` and return HTTP 400.
- Limits & params:
  - `text`: 1..2500 chars per request
  - `language_code`: BCP-47 (11 languages: hi/en/bn/gu/kn/ml/mr/od/pa/ta/te `-IN`)
  - `pace`: 0.5..2.0 (default 1.0)
  - `temperature`: 0.01..1.0 (optional)
  - `speech_sample_rate`: 8000, 16000, 22050, 24000 (default), 32000, 44100, 48000
  - `output_audio_codec`: wav (default), mp3, aac, flac, linear16, mulaw, alaw, opus
  - `enable_preprocessing`: bool (normalizes numbers/dates/currencies/mixed scripts)
- Response: `{"request_id": "...", "audios": ["<base64>", ...]}`
"""

from __future__ import annotations

import base64
import io
import re
import wave
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from core.utils.sarvam_client import (
    SARVAM_BASE_URL,
    SARVAM_CORE_LANGUAGES,
    SarvamAPIError,
    SarvamCache,
    SarvamConfigError,
    TokenBucket,
    UsageLogger,
    build_cache_key,
    estimate_cost_inr,
    get_api_key,
    get_default_client_state,
    normalize_language_code,
    sarvam_post_json,
)

TTS_ENDPOINT = "/text-to-speech"
DEFAULT_MODEL = "bulbul:v4-flash"
ALLOWED_MODELS = ("bulbul:v4-flash", "bulbul:v3")
MAX_CHARS_PER_REQUEST = 2500
SAFE_CHUNK_CHARS = 2400
ALLOWED_SAMPLE_RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000)
ALLOWED_CODECS = ("wav", "mp3", "aac", "flac", "linear16", "mulaw", "alaw", "opus")

# Verified default speaker mappings from docs.sarvam.ai.
# Kept consistent across all target languages so speaker identity carries through dubs.
DEFAULT_SPEAKER_VOICES_V4: Dict[str, str] = {
    "0": "shubh_enhi_ads",           # Speaker 0 (default male/host)
    "1": "simran_en_customer",       # Speaker 1 (distinct female)
    "2": "kavya_hi_conversational",  # Speaker 2 (distinct conversational female)
    "3": "ishita_hi_devotional",     # Speaker 3
    "default": "shubh_enhi_ads",
}

DEFAULT_SPEAKER_VOICES_V3: Dict[str, str] = {
    "0": "shubh",
    "1": "priya",
    "2": "rahul",
    "3": "simran",
    "default": "shubh",
}

# Verified classic v3 names (used to catch incompatible v3 names passed to v4-flash).
KNOWN_V3_SPEAKERS = frozenset({
    "shubh", "aditya", "rahul", "rohan", "amit", "dev", "ratan", "varun",
    "manan", "sumit", "kabir", "aayan", "ashutosh", "advait", "anand", "tarun",
    "sunny", "mani", "gokul", "vijay", "mohit", "rehan", "soham",
    "ritu", "priya", "neha", "pooja", "simran", "kavya", "ishita", "shreya",
    "roopa", "tanya", "shruti", "suhani", "kavitha", "rupali",
})


def _cfg(key: str, default: Any = None) -> Any:
    try:
        from core.utils.config_utils import load_key_or
        return load_key_or(key, default)
    except Exception:
        return default


def resolve_speaker_from_task(number: Any, task_df: Any) -> Optional[str]:
    """Look up `speaker_id` for row `number` in VideoLingo's `task_df`, if present."""
    if task_df is None or number is None:
        return None
    columns = getattr(task_df, "columns", ())
    if "speaker_id" not in columns or "number" not in columns:
        return None
    try:
        matches = task_df.loc[task_df["number"] == number, "speaker_id"]
        if len(matches) == 0:
            return None
        value = matches.iloc[0]
    except Exception:
        return None
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in ("nan", "none"):
        return None
    return text


def normalize_speaker_key(speaker_id: Optional[str]) -> str:
    """Normalize diarization IDs like 'SPEAKER_00', 'speaker_1', 0, '0' -> '0', '1', ..."""
    if speaker_id is None:
        return "default"
    raw = str(speaker_id).strip()
    if not raw or raw.lower() in ("nan", "none"):
        return "default"
    m = re.match(r"^(?:speaker[_\s-]*)?(\d+)$", raw, flags=re.IGNORECASE)
    if m:
        return str(int(m.group(1)))
    return raw


def select_voice(
    speaker_id: Optional[str],
    *,
    model: str = DEFAULT_MODEL,
    speaker_voices: Optional[Dict[str, str]] = None,
    default_voice: Optional[str] = None,
) -> str:
    """Choose a consistent Bulbul voice ID for a diarized speaker."""
    defaults = DEFAULT_SPEAKER_VOICES_V3 if model == "bulbul:v3" else DEFAULT_SPEAKER_VOICES_V4
    mapping: Dict[str, str] = {**defaults}
    if speaker_voices:
        for k, v in speaker_voices.items():
            if v:
                mapping[normalize_speaker_key(str(k)) if str(k) != "default" else "default"] = str(v).strip()

    key = normalize_speaker_key(speaker_id)
    voice = mapping.get(key) or mapping.get(str(speaker_id or "").strip())
    if not voice and key.isdigit():
        # Deterministic round-robin across configured non-default voices for extra speakers.
        pool = [v for k, v in sorted(mapping.items()) if k != "default"]
        if pool:
            voice = pool[int(key) % len(pool)]
    if not voice:
        voice = (default_voice or "").strip() or mapping.get("default") or defaults["default"]

    if model == "bulbul:v4-flash" and voice.lower() in KNOWN_V3_SPEAKERS:
        raise SarvamConfigError(
            f"Voice {voice!r} is a bulbul:v3 speaker name and is not valid for bulbul:v4-flash. "
            "Use a v4-flash persona ID like 'shubh_enhi_ads' or 'simran_en_customer', "
            "or set sarvam.tts.model to 'bulbul:v3'."
        )
    return voice


def split_text_for_tts(text: str, max_chars: int = SAFE_CHUNK_CHARS) -> List[str]:
    """Split text exceeding Bulbul's 2500-char limit along sentence or word boundaries."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    parts = [p.strip() for p in re.split(r"(?<=[।.!?;\n])\s+", cleaned) if p.strip()]
    chunks: List[str] = []
    current = ""
    for part in parts:
        while len(part) > max_chars:
            cut = part.rfind(" ", 0, max_chars)
            if cut <= 0:
                cut = max_chars
            if current:
                chunks.append(current)
                current = ""
            chunks.append(part[:cut].strip())
            part = part[cut:].strip()
        if not part:
            continue
        candidate = f"{current} {part}".strip() if current else part
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = part
    if current:
        chunks.append(current)
    return chunks


def _concat_wav_bytes(wav_chunks: List[bytes]) -> bytes:
    """Concatenate compatible PCM WAV byte payloads without requiring pydub."""
    if len(wav_chunks) == 1:
        return wav_chunks[0]
    out = io.BytesIO()
    params = None
    with wave.open(out, "wb") as writer:
        for raw in wav_chunks:
            with wave.open(io.BytesIO(raw), "rb") as reader:
                cur_params = (reader.getnchannels(), reader.getsampwidth(), reader.getframerate())
                if params is None:
                    params = cur_params
                    writer.setnchannels(params[0])
                    writer.setsampwidth(params[1])
                    writer.setframerate(params[2])
                elif cur_params != params:
                    raise SarvamAPIError(
                        f"Incompatible WAV parameters across Sarvam TTS chunks: {params} vs {cur_params}"
                    )
                writer.writeframes(reader.readframes(reader.getnframes()))
    return out.getvalue()


def build_tts_payload(
    text: str,
    *,
    language_code: str,
    model: str = DEFAULT_MODEL,
    speaker: str = "shubh_enhi_ads",
    pace: float = 1.0,
    speech_sample_rate: int = 24000,
    output_audio_codec: str = "wav",
    enable_preprocessing: bool = True,
    temperature: Optional[float] = None,
) -> Dict[str, Any]:
    """Validate and construct a verified POST /text-to-speech payload."""
    if model not in ALLOWED_MODELS:
        raise SarvamConfigError(f"Unsupported Bulbul model: {model!r}. Choose from {ALLOWED_MODELS}.")
    if language_code not in SARVAM_CORE_LANGUAGES:
        raise SarvamConfigError(
            f"Unsupported Bulbul language_code: {language_code!r}. "
            f"Supported: {sorted(SARVAM_CORE_LANGUAGES)}"
        )
    if not text or not text.strip():
        raise ValueError("TTS text must be non-empty.")
    if len(text) > MAX_CHARS_PER_REQUEST:
        raise ValueError(f"TTS text exceeds {MAX_CHARS_PER_REQUEST} character limit ({len(text)} chars).")
    if not (0.5 <= float(pace) <= 2.0):
        raise ValueError(f"Bulbul pace must be between 0.5 and 2.0, got {pace!r}.")
    if int(speech_sample_rate) not in ALLOWED_SAMPLE_RATES:
        raise ValueError(f"Unsupported speech_sample_rate: {speech_sample_rate!r}. Allowed: {ALLOWED_SAMPLE_RATES}")
    codec = str(output_audio_codec or "wav").lower()
    if codec not in ALLOWED_CODECS:
        raise ValueError(f"Unsupported output_audio_codec: {codec!r}. Allowed: {ALLOWED_CODECS}")

    payload: Dict[str, Any] = {
        "text": text,
        "language_code": language_code,
        "model": model,
        "speaker": speaker,
        "pace": round(float(pace), 3),
        "speech_sample_rate": int(speech_sample_rate),
        "output_audio_codec": codec,
        "enable_preprocessing": bool(enable_preprocessing),
    }
    if temperature is not None:
        if not (0.01 <= float(temperature) <= 1.0):
            raise ValueError(f"Bulbul temperature must be between 0.01 and 1.0, got {temperature!r}.")
        payload["temperature"] = float(temperature)
    return payload


def synthesize_bytes(
    text: str,
    *,
    language: Optional[str] = None,
    speaker_id: Optional[str] = None,
    voice: Optional[str] = None,
    model: Optional[str] = None,
    pace: Optional[float] = None,
    speech_sample_rate: Optional[int] = None,
    output_audio_codec: Optional[str] = None,
    enable_preprocessing: Optional[bool] = None,
    temperature: Optional[float] = None,
    speaker_voices: Optional[Dict[str, str]] = None,
    cache: Optional[SarvamCache] = None,
    rate_limiter: Optional[TokenBucket] = None,
    usage_logger: Optional[UsageLogger] = None,
    http_session: Any = None,
    sleeper: Optional[Callable[[float], None]] = None,
    base_url: str = SARVAM_BASE_URL,
) -> bytes:
    """Synthesize speech via Sarvam Bulbul with hash cache, throttling, and cost logging."""
    default_cache, default_limiter, default_usage = get_default_client_state()
    cache = cache if cache is not None else default_cache
    rate_limiter = rate_limiter if rate_limiter is not None else default_limiter
    usage_logger = usage_logger if usage_logger is not None else default_usage

    resolved_model = str(model or _cfg("sarvam.tts.model", DEFAULT_MODEL) or DEFAULT_MODEL)
    raw_lang = language or _cfg("sarvam.tts.language_code") or _cfg("target_language", "hi-IN")
    language_code = normalize_language_code(raw_lang)
    configured_voices = speaker_voices if speaker_voices is not None else _cfg("sarvam.tts.speaker_voices", None)
    default_voice = _cfg("sarvam.tts.default_voice", None)
    resolved_voice = (
        voice.strip()
        if voice and voice.strip()
        else select_voice(
            speaker_id,
            model=resolved_model,
            speaker_voices=configured_voices,
            default_voice=default_voice,
        )
    )
    resolved_pace = float(pace if pace is not None else _cfg("sarvam.tts.pace", 1.0))
    resolved_sr = int(speech_sample_rate if speech_sample_rate is not None else _cfg("sarvam.tts.sample_rate", 24000))
    resolved_codec = str(output_audio_codec or _cfg("sarvam.tts.output_audio_codec", "wav") or "wav").lower()
    resolved_preproc = bool(
        enable_preprocessing if enable_preprocessing is not None else _cfg("sarvam.tts.enable_preprocessing", True)
    )
    resolved_temp = temperature if temperature is not None else _cfg("sarvam.tts.temperature", None)

    if resolved_model == "bulbul:v4-flash" and resolved_voice.lower() in KNOWN_V3_SPEAKERS:
        raise SarvamConfigError(
            f"Voice {resolved_voice!r} is a bulbul:v3 speaker name and is not valid for bulbul:v4-flash."
        )

    chunks = split_text_for_tts(text, max_chars=SAFE_CHUNK_CHARS)
    if not chunks:
        raise ValueError("TTS text must be non-empty.")

    audio_parts: List[bytes] = []
    for chunk in chunks:
        params = {
            "language_code": language_code,
            "speaker": resolved_voice,
            "pace": round(resolved_pace, 3),
            "speech_sample_rate": resolved_sr,
            "output_audio_codec": resolved_codec,
            "enable_preprocessing": resolved_preproc,
            "temperature": resolved_temp,
        }
        key = build_cache_key("tts", resolved_model, params, chunk)
        cached = cache.get_bytes("tts", key, ext=resolved_codec)
        if cached is not None:
            usage_logger.record(
                kind="tts",
                model=resolved_model,
                cache_key=key,
                estimated_cost_inr=0.0,
                cached=True,
                units=len(chunk),
                unit_name="chars",
                language=language_code,
            )
            audio_parts.append(cached)
            continue

        # Validate env key before making any request.
        api_key = get_api_key()
        payload = build_tts_payload(
            chunk,
            language_code=language_code,
            model=resolved_model,
            speaker=resolved_voice,
            pace=resolved_pace,
            speech_sample_rate=resolved_sr,
            output_audio_codec=resolved_codec,
            enable_preprocessing=resolved_preproc,
            temperature=resolved_temp,
        )
        kwargs: Dict[str, Any] = {
            "api_key": api_key,
            "base_url": base_url,
            "rate_limiter": rate_limiter,
            "http_session": http_session,
        }
        if sleeper is not None:
            kwargs["sleeper"] = sleeper

        response_json = sarvam_post_json(TTS_ENDPOINT, payload, **kwargs)
        audios = response_json.get("audios") if isinstance(response_json, dict) else None
        if not audios or not isinstance(audios, list):
            raise SarvamAPIError("Sarvam Bulbul TTS response missing 'audios' array.")

        decoded_segments = [base64.b64decode(item) for item in audios if item]
        if not decoded_segments:
            raise SarvamAPIError("Sarvam Bulbul TTS returned empty audio payload.")

        audio_bytes = (
            _concat_wav_bytes(decoded_segments)
            if resolved_codec == "wav" and len(decoded_segments) > 1
            else b"".join(decoded_segments)
        )
        if not audio_bytes:
            raise SarvamAPIError("Sarvam Bulbul TTS decoded zero audio bytes.")

        cache.put_bytes("tts", key, audio_bytes, ext=resolved_codec)
        cost = estimate_cost_inr("tts", model=resolved_model, chars=len(chunk))
        usage_logger.record(
            kind="tts",
            model=resolved_model,
            cache_key=key,
            estimated_cost_inr=cost,
            cached=False,
            units=len(chunk),
            unit_name="chars",
            language=language_code,
            request_id=response_json.get("request_id"),
        )
        audio_parts.append(audio_bytes)

    if len(audio_parts) == 1:
        return audio_parts[0]
    if resolved_codec == "wav":
        return _concat_wav_bytes(audio_parts)
    return b"".join(audio_parts)


def sarvam_tts(
    text: str,
    save_as: str,
    number: Any = None,
    task_df: Any = None,
    *,
    speaker_id: Optional[str] = None,
    language: Optional[str] = None,
    **kwargs: Any,
) -> Path:
    """VideoLingo TTS backend entrypoint: synthesize text to `save_as` using Sarvam Bulbul."""
    resolved_speaker = speaker_id if speaker_id is not None else resolve_speaker_from_task(number, task_df)
    audio_bytes = synthesize_bytes(text, speaker_id=resolved_speaker, language=language, **kwargs)
    out_path = Path(save_as)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(audio_bytes)
    print(f"Sarvam Bulbul audio saved to {out_path} (speaker={resolved_speaker or 'default'})")
    return out_path
