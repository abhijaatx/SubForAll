"""Shared Sarvam AI HTTP helper: env auth, disk hash cache, rate limiter, retry, and cost log.

Verified against Sarvam AI documentation (2026-12-25):
- Auth header `api-subscription-key`: https://docs.sarvam.ai/api-reference-docs/getting-started
- Rate limits (token bucket, account-wide, HTTP 429) & billing (INR, 402 insufficient quota):
  https://docs.sarvam.ai/api-reference-docs/rate-limits
  https://docs.sarvam.ai/api-reference-docs/pricing

Security invariant:
- API key is read strictly from the `SARVAM_API_KEY` environment variable (server-side only).
- Never persist, log, or include the API key in exceptions or cache keys.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple, Union

import requests

SARVAM_BASE_URL = "https://api.sarvam.ai"
API_KEY_ENV = "SARVAM_API_KEY"
DEFAULT_CACHE_DIR = Path(".cache/sarvam")
DEFAULT_USAGE_LOG = DEFAULT_CACHE_DIR / "usage.jsonl"
DEFAULT_RATE_LIMIT_PER_MIN = 50  # stay safely under ~60 req/min Starter limit
RETRYABLE_STATUS_CODES = {408, 429, 500, 502, 503, 504}
MAX_RETRIES = 3

# Verified 11 languages supported by Mayura (`mayura:v1`) and Bulbul (`bulbul:v4-flash`, `bulbul:v3`).
# Odia uses `od-IN` in Sarvam APIs (`or`/`or-IN` accepted as aliases).
SARVAM_CORE_LANGUAGES = frozenset({
    "en-IN", "hi-IN", "bn-IN", "ta-IN", "te-IN",
    "mr-IN", "gu-IN", "kn-IN", "ml-IN", "pa-IN", "od-IN",
})

# ISO 639-1 / natural names / native names -> Sarvam BCP-47 code.
_LANGUAGE_ALIASES: Dict[str, str] = {
    "en": "en-IN", "en-in": "en-IN", "english": "en-IN", "indian english": "en-IN",
    "hi": "hi-IN", "hi-in": "hi-IN", "hindi": "hi-IN", "हिन्दी": "hi-IN", "हिंदी": "hi-IN",
    "bn": "bn-IN", "bn-in": "bn-IN", "bengali": "bn-IN", "bangla": "bn-IN", "বাংলা": "bn-IN",
    "ta": "ta-IN", "ta-in": "ta-IN", "tamil": "ta-IN", "தமிழ்": "ta-IN",
    "te": "te-IN", "te-in": "te-IN", "telugu": "te-IN", "తెలుగు": "te-IN",
    "mr": "mr-IN", "mr-in": "mr-IN", "marathi": "mr-IN", "मराठी": "mr-IN",
    "gu": "gu-IN", "gu-in": "gu-IN", "gujarati": "gu-IN", "ગુજરાતી": "gu-IN",
    "kn": "kn-IN", "kn-in": "kn-IN", "kannada": "kn-IN", "ಕನ್ನಡ": "kn-IN",
    "ml": "ml-IN", "ml-in": "ml-IN", "malayalam": "ml-IN", "മലയാളം": "ml-IN",
    "pa": "pa-IN", "pa-in": "pa-IN", "punjabi": "pa-IN", "ਪੰਜਾਬੀ": "pa-IN",
    "od": "od-IN", "od-in": "od-IN", "or": "od-IN", "or-in": "od-IN", "odia": "od-IN", "oriya": "od-IN", "ଓଡ଼ିଆ": "od-IN",
    # Additional scheduled Indic languages supported by Saaras v4 / Sarvam Translate (`sarvam-translate:v1`)
    "as": "as-IN", "as-in": "as-IN", "assamese": "as-IN",
    "brx": "brx-IN", "brx-in": "brx-IN", "bodo": "brx-IN",
    "doi": "doi-IN", "doi-in": "doi-IN", "dogri": "doi-IN",
    "kok": "kok-IN", "kok-in": "kok-IN", "konkani": "kok-IN",
    "ks": "ks-IN", "ks-in": "ks-IN", "kashmiri": "ks-IN",
    "mai": "mai-IN", "mai-in": "mai-IN", "maithili": "mai-IN",
    "mni": "mni-IN", "mni-in": "mni-IN", "manipuri": "mni-IN",
    "ne": "ne-IN", "ne-in": "ne-IN", "nepali": "ne-IN",
    "sa": "sa-IN", "sa-in": "sa-IN", "sanskrit": "sa-IN",
    "sat": "sat-IN", "sat-in": "sat-IN", "santali": "sat-IN",
    "sd": "sd-IN", "sd-in": "sd-IN", "sindhi": "sd-IN",
    "ur": "ur-IN", "ur-in": "ur-IN", "urdu": "ur-IN",
}

# Estimated pricing in INR (verify current rates in Sarvam Indus dashboard before production).
PRICING_INR = {
    "stt_saaras_per_hour": 30.0,
    "stt_saaras_diarized_per_hour": 45.0,
    "translate_per_10k_chars": 20.0,
    "tts_bulbul_v4_flash_per_10k_chars": 20.0,
    "tts_bulbul_v3_per_10k_chars": 30.0,
}


class SarvamConfigError(ValueError):
    """Raised when Sarvam configuration or SARVAM_API_KEY is missing or invalid."""


class SarvamAPIError(RuntimeError):
    """Raised when a Sarvam API HTTP call fails."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def get_api_key(env_var: str = API_KEY_ENV) -> str:
    """Read SARVAM_API_KEY from environment; fail clearly if missing or placeholder."""
    key = (os.environ.get(env_var) or "").strip()
    if not key or key.upper().startswith("YOUR_"):
        raise SarvamConfigError(
            f"Missing {env_var} environment variable. Set it server-side "
            f"(e.g. `export {env_var}=...`) before calling Sarvam APIs. "
            "Never commit the API key to config.yaml or git."
        )
    return key


def auth_headers(api_key: Optional[str] = None, content_type: Optional[str] = "application/json") -> Dict[str, str]:
    """Return Sarvam request headers using `api-subscription-key`."""
    key = api_key if api_key is not None else get_api_key()
    headers = {"api-subscription-key": key}
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def redact_secret(text: str, secret: str) -> str:
    if not text:
        return ""
    return text.replace(secret, "[REDACTED]") if secret else text


def normalize_language_code(
    language: Optional[str],
    *,
    allow_auto: bool = False,
    auto_value: str = "auto",
) -> str:
    """Map ISO 639-1, BCP-47, English name, or native name to Sarvam BCP-47 code."""
    raw = str(language or "").strip()
    lower = raw.lower()
    if not raw or lower in ("auto", "unknown"):
        if allow_auto:
            return auto_value
        raise ValueError(f"Explicit language code required, got {language!r}")
    if lower in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[lower]
    # Handle regional codes like `hi_IN` or `ta-in`
    normalized = raw.replace("_", "-")
    if normalized.lower() in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[normalized.lower()]
    if "-" in normalized:
        prefix = normalized.split("-", 1)[0].lower()
        if prefix in _LANGUAGE_ALIASES:
            return _LANGUAGE_ALIASES[prefix]
    raise ValueError(f"Unsupported Sarvam language identifier: {language!r}")


def bcp47_to_iso639_1(language_code: Optional[str]) -> Optional[str]:
    """Convert Sarvam BCP-47 code (e.g. `hi-IN`, `od-IN`) to short ISO code (`hi`, `od`)."""
    if not language_code:
        return None
    code = str(language_code).strip().replace("_", "-")
    if code.lower() in ("auto", "unknown"):
        return None
    return code.split("-", 1)[0].lower()


def is_core_language(language: Optional[str]) -> bool:
    """Return True if language is among the 11 Mayura/Bulbul languages."""
    try:
        return normalize_language_code(language) in SARVAM_CORE_LANGUAGES
    except ValueError:
        return False


def estimate_cost_inr(
    kind: str,
    *,
    model: str = "",
    chars: int = 0,
    duration_seconds: float = 0.0,
    diarized: bool = False,
) -> float:
    """Estimate Sarvam API cost in INR from verified plan rates (rounded to 6 decimals)."""
    if kind == "stt":
        rate = PRICING_INR["stt_saaras_diarized_per_hour"] if diarized else PRICING_INR["stt_saaras_per_hour"]
        return round((max(0.0, duration_seconds) / 3600.0) * rate, 6)
    if kind == "translate":
        return round((max(0, chars) / 10000.0) * PRICING_INR["translate_per_10k_chars"], 6)
    if kind == "tts":
        rate = (
            PRICING_INR["tts_bulbul_v3_per_10k_chars"]
            if "v3" in (model or "").lower()
            else PRICING_INR["tts_bulbul_v4_flash_per_10k_chars"]
        )
        return round((max(0, chars) / 10000.0) * rate, 6)
    return 0.0


def build_cache_key(
    kind: str,
    model: str,
    params: Dict[str, Any],
    input_data: Union[str, bytes],
) -> str:
    """Deterministic SHA-256 cache key over kind, model, canonical params, and input."""
    raw_input = input_data.encode("utf-8") if isinstance(input_data, str) else input_data
    input_hash = hashlib.sha256(raw_input).hexdigest()
    material = json.dumps(
        {"kind": kind, "model": model, "params": params, "input_hash": input_hash},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


class TokenBucket:
    """Thread-safe client-side rate limiter (default 50 req/min)."""

    def __init__(
        self,
        rate_per_minute: float = DEFAULT_RATE_LIMIT_PER_MIN,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ):
        if rate_per_minute <= 0:
            raise ValueError("rate_per_minute must be positive")
        self.capacity = float(rate_per_minute)
        self.refill_per_sec = float(rate_per_minute) / 60.0
        self._tokens = min(1.0, self.capacity)
        self._clock = clock
        self._sleeper = sleeper
        self._last = self._clock()
        self._lock = threading.Lock()

    def acquire(self) -> float:
        """Consume 1 token, sleeping if needed. Returns total wait time in seconds."""
        waited = 0.0
        while True:
            with self._lock:
                now = self._clock()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)
                if self._tokens >= 1.0:
                    self._tokens -= 1.0
                    return waited
                wait_for = (1.0 - self._tokens) / self.refill_per_sec
            self._sleeper(wait_for)
            waited += wait_for


class SarvamCache:
    """Simple disk hash cache for JSON (STT/translate) and binary (TTS) artifacts."""

    def __init__(self, root: Union[str, Path] = DEFAULT_CACHE_DIR):
        self.root = Path(root)

    def _path(self, kind: str, key: str, ext: str) -> Path:
        return self.root / kind / f"{key}.{ext}"

    def get_json(self, kind: str, key: str) -> Optional[Dict[str, Any]]:
        path = self._path(kind, key, "json")
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def put_json(self, kind: str, key: str, value: Dict[str, Any]) -> Path:
        path = self._path(kind, key, "json")
        self._atomic_write(path, json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8"))
        return path

    def get_bytes(self, kind: str, key: str, ext: str = "wav") -> Optional[bytes]:
        path = self._path(kind, key, ext.lstrip("."))
        if not path.is_file():
            return None
        try:
            data = path.read_bytes()
            return data if data else None
        except OSError:
            return None

    def put_bytes(self, kind: str, key: str, data: bytes, ext: str = "wav") -> Path:
        path = self._path(kind, key, ext.lstrip("."))
        self._atomic_write(path, data)
        return path

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(data)
            os.replace(tmp_path, path)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass


class UsageLogger:
    """Append-only JSONL logger for Sarvam API calls and estimated INR cost."""

    def __init__(self, log_path: Union[str, Path] = DEFAULT_USAGE_LOG):
        self.log_path = Path(log_path)
        self._lock = threading.Lock()

    def record(
        self,
        *,
        kind: str,
        model: str,
        cache_key: str,
        estimated_cost_inr: float,
        cached: bool = False,
        units: float = 0.0,
        unit_name: str = "chars",
        language: Optional[str] = None,
        status_code: Optional[int] = None,
        request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "kind": kind,
            "model": model,
            "cache_key": cache_key[:16],
            "cached": bool(cached),
            "units": round(float(units), 3),
            "unit_name": unit_name,
            "estimated_cost_inr": 0.0 if cached else round(float(estimated_cost_inr), 6),
        }
        if language:
            entry["language"] = language
        if status_code is not None:
            entry["status_code"] = status_code
        if request_id:
            entry["request_id"] = request_id
        with self._lock:
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(self.log_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            except OSError:
                # Logging failures must not discard a completed API call.
                pass
        return entry

    def summarize(self) -> Dict[str, Any]:
        totals: Dict[str, float] = {}
        calls = 0
        cache_hits = 0
        if not self.log_path.is_file():
            return {"calls": 0, "cache_hits": 0, "by_kind_inr": {}, "total_inr": 0.0}
        with open(self.log_path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                calls += 1
                if item.get("cached"):
                    cache_hits += 1
                kind = str(item.get("kind", "other"))
                totals[kind] = round(totals.get(kind, 0.0) + float(item.get("estimated_cost_inr", 0.0)), 6)
        return {
            "calls": calls,
            "cache_hits": cache_hits,
            "by_kind_inr": totals,
            "total_inr": round(sum(totals.values()), 6),
        }


# Process-wide default instances reused by TTS, ASR, and Translate backends.
_DEFAULT_LIMITER = TokenBucket(DEFAULT_RATE_LIMIT_PER_MIN)
_DEFAULT_CACHE = SarvamCache(DEFAULT_CACHE_DIR)
_DEFAULT_USAGE = UsageLogger(DEFAULT_USAGE_LOG)


def get_default_client_state() -> Tuple[SarvamCache, TokenBucket, UsageLogger]:
    return _DEFAULT_CACHE, _DEFAULT_LIMITER, _DEFAULT_USAGE


def request_with_retry(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    data: Any = None,
    timeout: float = 60.0,
    rate_limiter: Optional[TokenBucket] = None,
    max_retries: int = MAX_RETRIES,
    base_backoff: float = 1.0,
    api_key_for_redaction: str = "",
    http_session: Any = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> requests.Response:
    """Send an HTTP request with client-side throttling and bounded retry on 429/5xx."""
    limiter = rate_limiter if rate_limiter is not None else _DEFAULT_LIMITER
    requester = http_session if http_session is not None else requests

    last_error: Optional[Exception] = None
    for attempt in range(max_retries + 1):
        limiter.acquire()
        try:
            response = requester.request(
                method,
                url,
                headers=headers,
                json=json_body,
                data=data,
                timeout=timeout,
            )
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_error = exc
            if attempt >= max_retries:
                raise SarvamAPIError(f"Sarvam request failed after {max_retries + 1} attempts: {exc}") from exc
            sleeper(base_backoff * (2 ** attempt))
            continue

        if response.status_code < 400:
            return response

        if response.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
            retry_after = None
            raw_ra = getattr(response, "headers", {}).get("Retry-After") if getattr(response, "headers", None) else None
            if raw_ra:
                try:
                    retry_after = max(0.0, float(raw_ra))
                except ValueError:
                    retry_after = None
            delay = retry_after if retry_after is not None else base_backoff * (2 ** attempt)
            sleeper(delay)
            continue

        detail = redact_secret(str(getattr(response, "text", "") or "")[:400], api_key_for_redaction)
        if response.status_code == 402:
            raise SarvamAPIError(
                f"Sarvam insufficient credits (HTTP 402). Check Indus billing dashboard. Detail: {detail}",
                status_code=402,
            )
        if response.status_code in (401, 403):
            raise SarvamAPIError(
                f"Sarvam authentication failed (HTTP {response.status_code}). Check {API_KEY_ENV}. Detail: {detail}",
                status_code=response.status_code,
            )
        raise SarvamAPIError(
            f"Sarvam HTTP {response.status_code}: {detail}",
            status_code=response.status_code,
        )

    raise SarvamAPIError(f"Sarvam request failed: {last_error}")


def sarvam_post_json(
    endpoint: str,
    payload: Dict[str, Any],
    *,
    api_key: Optional[str] = None,
    base_url: str = SARVAM_BASE_URL,
    timeout: float = 60.0,
    rate_limiter: Optional[TokenBucket] = None,
    max_retries: int = MAX_RETRIES,
    base_backoff: float = 1.0,
    http_session: Any = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Authenticated JSON POST to a Sarvam endpoint, returning parsed JSON dict."""
    key = api_key if api_key is not None else get_api_key()
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    response = request_with_retry(
        "POST",
        url,
        headers=auth_headers(key, content_type="application/json"),
        json_body=payload,
        timeout=timeout,
        rate_limiter=rate_limiter,
        max_retries=max_retries,
        base_backoff=base_backoff,
        api_key_for_redaction=key,
        http_session=http_session,
        sleeper=sleeper,
    )
    return response.json()


def sarvam_get_json(
    endpoint: str,
    *,
    api_key: Optional[str] = None,
    base_url: str = SARVAM_BASE_URL,
    timeout: float = 60.0,
    rate_limiter: Optional[TokenBucket] = None,
    max_retries: int = MAX_RETRIES,
    base_backoff: float = 1.0,
    http_session: Any = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Authenticated JSON GET to a Sarvam endpoint, returning parsed JSON dict."""
    key = api_key if api_key is not None else get_api_key()
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    response = request_with_retry(
        "GET",
        url,
        headers=auth_headers(key, content_type=None),
        timeout=timeout,
        rate_limiter=rate_limiter,
        max_retries=max_retries,
        base_backoff=base_backoff,
        api_key_for_redaction=key,
        http_session=http_session,
        sleeper=sleeper,
    )
    return response.json()
