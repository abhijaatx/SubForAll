"""Sarvam AI translation backend (Mayura `mayura:v1` and Sarvam Translate `sarvam-translate:v1`).

Verified against Sarvam AI documentation (2026-12-25):
- Endpoint: POST https://api.sarvam.ai/translate
  Docs: https://docs.sarvam.ai/api-reference-docs/translate
- Auth header: `api-subscription-key` (read strictly from `SARVAM_API_KEY` env var)
- Models & limits:
  - `mayura:v1`: <=1000 chars/req, 11 langs (en/hi/bn/ta/te/mr/gu/kn/ml/pa/od `-IN`),
    supports `source_language_code="auto"`, modes:
    `formal`, `modern-colloquial`, `classic-colloquial`, `code-mixed`,
    optional `output_script` (`roman`, `fully-native`, `spoken-form-in-native`),
    optional `speaker_gender` (`Male`, `Female`), optional `numerals_format` (`international`, `native`).
  - `sarvam-translate:v1`: <=2000 chars/req, 22 scheduled Indic langs + English,
    requires explicit `source_language_code`, `mode` only supports `formal`.
- Response: `{"request_id": "...", "translated_text": "...", "source_language_code": "..."}`
"""

from __future__ import annotations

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

TRANSLATE_ENDPOINT = "/translate"
MODEL_MAYURA = "mayura:v1"
MODEL_SARVAM_TRANSLATE = "sarvam-translate:v1"
ALLOWED_MODELS = (MODEL_MAYURA, MODEL_SARVAM_TRANSLATE)
MAYURA_MODES = ("formal", "modern-colloquial", "classic-colloquial", "code-mixed")
MAYURA_OUTPUT_SCRIPTS = ("roman", "fully-native", "spoken-form-in-native")
NUMERALS_FORMATS = ("international", "native")
SPEAKER_GENDERS = ("Male", "Female")

MAX_CHARS = {
    MODEL_MAYURA: 1000,
    MODEL_SARVAM_TRANSLATE: 2000,
}
SAFE_BATCH_CHARS = {
    MODEL_MAYURA: 900,
    MODEL_SARVAM_TRANSLATE: 1800,
}


def _cfg(key: str, default: Any = None) -> Any:
    try:
        from core.utils.config_utils import load_key_or
        return load_key_or(key, default)
    except Exception:
        return default


def resolve_model_and_mode(
    target_language_code: str,
    *,
    requested_model: Optional[str] = None,
    requested_mode: Optional[str] = None,
) -> tuple[str, str]:
    """Select Mayura vs Sarvam Translate cleanly based on language support and register."""
    model = str(requested_model or MODEL_MAYURA).strip()
    mode = str(requested_mode or "modern-colloquial").strip()
    if model not in ALLOWED_MODELS:
        raise SarvamConfigError(f"Unsupported Sarvam translation model: {model!r}. Choose from {ALLOWED_MODELS}.")

    if target_language_code not in SARVAM_CORE_LANGUAGES:
        # Beyond Mayura's 11 languages, route to sarvam-translate:v1 (formal only).
        if requested_model == MODEL_MAYURA:
            raise SarvamConfigError(
                f"Target language {target_language_code!r} is outside Mayura's 11 languages. "
                f"Use {MODEL_SARVAM_TRANSLATE!r} (formal mode)."
            )
        model = MODEL_SARVAM_TRANSLATE
        mode = "formal"

    if model == MODEL_SARVAM_TRANSLATE:
        if mode != "formal":
            mode = "formal"
    elif mode not in MAYURA_MODES:
        raise SarvamConfigError(f"Unsupported Mayura mode: {mode!r}. Choose from {MAYURA_MODES}.")

    return model, mode


def build_translate_payload(
    text: str,
    *,
    source_language: Optional[str] = "auto",
    target_language: str,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    speaker_gender: Optional[str] = None,
    output_script: Optional[str] = None,
    numerals_format: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate and construct a verified POST /translate payload."""
    cleaned = str(text or "").strip()
    if not cleaned:
        raise ValueError("Translation input text must be non-empty.")

    target_code = normalize_language_code(target_language, allow_auto=False)
    resolved_model, resolved_mode = resolve_model_and_mode(
        target_code,
        requested_model=model,
        requested_mode=mode,
    )

    if resolved_model == MODEL_SARVAM_TRANSLATE:
        source_code = normalize_language_code(source_language, allow_auto=False)
    else:
        source_code = normalize_language_code(source_language, allow_auto=True, auto_value="auto")

    limit = MAX_CHARS[resolved_model]
    if len(cleaned) > limit:
        raise ValueError(f"Input text exceeds {resolved_model} limit of {limit} chars ({len(cleaned)} chars).")

    payload: Dict[str, Any] = {
        "input": cleaned,
        "source_language_code": source_code,
        "target_language_code": target_code,
        "model": resolved_model,
        "mode": resolved_mode,
    }
    if speaker_gender:
        gender = str(speaker_gender).strip().capitalize()
        if gender not in SPEAKER_GENDERS:
            raise SarvamConfigError(f"speaker_gender must be 'Male' or 'Female', got {speaker_gender!r}.")
        payload["speaker_gender"] = gender
    if numerals_format:
        nf = str(numerals_format).strip().lower()
        if nf not in NUMERALS_FORMATS:
            raise SarvamConfigError(f"numerals_format must be one of {NUMERALS_FORMATS}, got {numerals_format!r}.")
        payload["numerals_format"] = nf
    if output_script and resolved_model == MODEL_MAYURA:
        script = str(output_script).strip().lower()
        if script not in MAYURA_OUTPUT_SCRIPTS:
            raise SarvamConfigError(
                f"output_script must be one of {MAYURA_OUTPUT_SCRIPTS}, got {output_script!r}."
            )
        payload["output_script"] = script
    return payload


def translate_text(
    text: str,
    *,
    source_language: Optional[str] = None,
    target_language: Optional[str] = None,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    speaker_gender: Optional[str] = None,
    output_script: Optional[str] = None,
    numerals_format: Optional[str] = None,
    cache: Optional[SarvamCache] = None,
    rate_limiter: Optional[TokenBucket] = None,
    usage_logger: Optional[UsageLogger] = None,
    http_session: Any = None,
    sleeper: Optional[Callable[[float], None]] = None,
    base_url: str = SARVAM_BASE_URL,
) -> Dict[str, Any]:
    """Translate a single string (<= model char limit) via Sarvam with cache + cost logging."""
    default_cache, default_limiter, default_usage = get_default_client_state()
    cache = cache if cache is not None else default_cache
    rate_limiter = rate_limiter if rate_limiter is not None else default_limiter
    usage_logger = usage_logger if usage_logger is not None else default_usage

    src = source_language if source_language is not None else _cfg("whisper.detected_language", "auto")
    tgt = target_language if target_language is not None else _cfg("target_language")
    mdl = model if model is not None else _cfg("sarvam.translate.model", MODEL_MAYURA)
    mde = mode if mode is not None else _cfg("sarvam.translate.mode", "modern-colloquial")
    gender = speaker_gender if speaker_gender is not None else _cfg("sarvam.translate.speaker_gender", None)
    script = output_script if output_script is not None else _cfg("sarvam.translate.output_script", None)
    numerals = numerals_format if numerals_format is not None else _cfg("sarvam.translate.numerals_format", "international")

    payload = build_translate_payload(
        text,
        source_language=src,
        target_language=tgt,
        model=mdl,
        mode=mde,
        speaker_gender=gender,
        output_script=script,
        numerals_format=numerals,
    )
    cache_params = {k: v for k, v in payload.items() if k != "input"}
    key = build_cache_key("translate", payload["model"], cache_params, payload["input"])

    cached = cache.get_json("translate", key)
    if cached is not None and "translated_text" in cached:
        usage_logger.record(
            kind="translate",
            model=payload["model"],
            cache_key=key,
            estimated_cost_inr=0.0,
            cached=True,
            units=len(payload["input"]),
            unit_name="chars",
            language=payload["target_language_code"],
        )
        return cached

    api_key = get_api_key()
    kwargs: Dict[str, Any] = {
        "api_key": api_key,
        "base_url": base_url,
        "rate_limiter": rate_limiter,
        "http_session": http_session,
    }
    if sleeper is not None:
        kwargs["sleeper"] = sleeper

    response_json = sarvam_post_json(TRANSLATE_ENDPOINT, payload, **kwargs)
    if not isinstance(response_json, dict) or "translated_text" not in response_json:
        raise SarvamAPIError("Sarvam /translate response missing 'translated_text'.")

    cache.put_json("translate", key, response_json)
    cost = estimate_cost_inr("translate", model=payload["model"], chars=len(payload["input"]))
    usage_logger.record(
        kind="translate",
        model=payload["model"],
        cache_key=key,
        estimated_cost_inr=cost,
        cached=False,
        units=len(payload["input"]),
        unit_name="chars",
        language=payload["target_language_code"],
        request_id=response_json.get("request_id"),
    )
    return response_json


def _batch_lines(lines: List[str], max_chars: int) -> List[List[str]]:
    batches: List[List[str]] = []
    cur: List[str] = []
    cur_len = 0
    for line in lines:
        add = len(line) + (1 if cur else 0)
        if cur and cur_len + add > max_chars:
            batches.append(cur)
            cur = [line]
            cur_len = len(line)
        else:
            cur.append(line)
            cur_len += add
    if cur:
        batches.append(cur)
    return batches


def translate_lines_sarvam(
    lines: List[str],
    *,
    source_language: Optional[str] = None,
    target_language: Optional[str] = None,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    speaker_gender: Optional[str] = None,
    output_script: Optional[str] = None,
    numerals_format: Optional[str] = None,
    **kwargs: Any,
) -> List[str]:
    """Translate a list of subtitle lines while strictly preserving 1-to-1 line boundaries.

    Batches lines under the model character limit. If a batched response alters the line
    count, retries each line in that batch individually (each cached by content hash).
    """
    if not lines:
        return []
    tgt = target_language if target_language is not None else _cfg("target_language")
    target_code = normalize_language_code(tgt, allow_auto=False)
    resolved_model, _ = resolve_model_and_mode(
        target_code,
        requested_model=model or _cfg("sarvam.translate.model", MODEL_MAYURA),
        requested_mode=mode or _cfg("sarvam.translate.mode", "modern-colloquial"),
    )
    safe_limit = SAFE_BATCH_CHARS[resolved_model]

    results: List[str] = []
    for batch in _batch_lines([str(line) for line in lines], safe_limit):
        # Preserve blank entries cleanly without sending empty payloads.
        if all(not item.strip() for item in batch):
            results.extend([""] * len(batch))
            continue

        joined = "\n".join(batch)
        if len(batch) == 1 or (all(item.strip() for item in batch) and len(joined) <= safe_limit):
            resp = translate_text(
                joined,
                source_language=source_language,
                target_language=tgt,
                model=model,
                mode=mode,
                speaker_gender=speaker_gender,
                output_script=output_script,
                numerals_format=numerals_format,
                **kwargs,
            )
            translated_lines = str(resp["translated_text"]).split("\n")
            if len(translated_lines) == len(batch):
                results.extend([item.strip() for item in translated_lines])
                continue

        # Boundary fallback: translate each line individually.
        for item in batch:
            if not item.strip():
                results.append("")
                continue
            resp = translate_text(
                item,
                source_language=source_language,
                target_language=tgt,
                model=model,
                mode=mode,
                speaker_gender=speaker_gender,
                output_script=output_script,
                numerals_format=numerals_format,
                **kwargs,
            )
            results.append(str(resp["translated_text"]).replace("\n", " ").strip())

    return results


def should_use_sarvam_translation(target_language: Optional[str], provider: Optional[str] = None) -> bool:
    """Decide whether _4_2_translate should use Sarvam (never breaks legacy LLM path)."""
    selected = str(provider if provider is not None else _cfg("translate_provider", "llm") or "llm").strip().lower()
    if selected == "llm":
        return False
    if selected == "sarvam":
        return True
    if selected == "auto":
        if not _cfg("sarvam.translate.enabled", True):
            return False
        try:
            normalize_language_code(target_language, allow_auto=False)
            return True
        except ValueError:
            return False
    raise SarvamConfigError(f"translate_provider must be 'llm', 'sarvam', or 'auto', got {selected!r}.")
