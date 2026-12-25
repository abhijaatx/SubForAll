"""Sarvam AI Saaras v4 Batch Speech-to-Text backend with diarization and word timestamps.

Verified against Sarvam AI documentation (2026-12-25):
- Batch STT API base: https://api.sarvam.ai/speech-to-text/job/v1
  Docs: https://docs.sarvam.ai/api-reference-docs/speech-to-text/batch
- Workflow (asynchronous, up to 2 hours/file, up to 20 files/job):
  1. POST /speech-to-text/job/v1            -> {"job_parameters": {...}} -> 202 {"job_id", "storage_container_type"}
  2. POST /speech-to-text/job/v1/upload-files -> {"job_id", "files": [...]} -> {"upload_urls": {name: {"file_url"}}}
  3. PUT  <presigned file_url>              -> raw audio bytes (no api-subscription-key header)
  4. POST /speech-to-text/job/v1/{job_id}/start
  5. GET  /speech-to-text/job/v1/{job_id}/status -> poll `job_state` until Completed / PartiallyCompleted / Failed
  6. POST /speech-to-text/job/v1/download-files -> {"job_id", "files": [...]} from `job_details[].outputs[].file_name`
  7. GET  <presigned file_url>              -> output JSON transcript
- Diarization (`with_diarization=True`) is Batch-only; returns `diarized_transcript.entries`:
  `[{"transcript": ..., "start_time_seconds": ..., "end_time_seconds": ..., "speaker_id": "0"}]`
- `timestamp_granularity="word"` (saaras:v4) returns `words`: `[{"text": ..., "start": ..., "end": ...}]`
- `keyterms`: up to 50 terms, max 64 chars each.
- Auth header: `api-subscription-key` (read strictly from `SARVAM_API_KEY` env var).
"""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

from core.utils.sarvam_client import (
    SARVAM_BASE_URL,
    SarvamAPIError,
    SarvamCache,
    SarvamConfigError,
    TokenBucket,
    UsageLogger,
    bcp47_to_iso639_1,
    build_cache_key,
    estimate_cost_inr,
    get_api_key,
    get_default_client_state,
    normalize_language_code,
    sarvam_get_json,
    sarvam_post_json,
)

BATCH_BASE_PATH = "/speech-to-text/job/v1"
DEFAULT_MODEL = "saaras:v4"
DEFAULT_MODE = "transcribe"
ALLOWED_MODES = ("transcribe", "translate", "verbatim", "translit", "codemix")
ALLOWED_GRANULARITIES = ("word", "segment")
MAX_KEYTERMS = 50
MAX_KEYTERM_LEN = 64
CACHE_IDENTITY = f"{DEFAULT_MODEL}:batch:diarized:word:v1"

TERMINAL_STATES = frozenset({"Completed", "PartiallyCompleted", "Failed"})


def _cfg(key: str, default: Any = None) -> Any:
    try:
        from core.utils.config_utils import load_key_or
        return load_key_or(key, default)
    except Exception:
        return default


def _check_cancel() -> None:
    try:
        from core.utils import check_cancel
        check_cancel()
    except Exception:
        pass


def configured_credentials() -> str:
    """Validate SARVAM_API_KEY env var before starting media preparation."""
    return get_api_key()


def normalize_keyterms(keyterms: Optional[List[str]]) -> Optional[List[str]]:
    """Validate and trim keyterms to Sarvam's documented limit (<=50 terms, <=64 chars each)."""
    if not keyterms:
        return None
    cleaned: List[str] = []
    seen = set()
    for item in keyterms:
        term = str(item or "").strip()
        if not term or term in seen:
            continue
        if len(term) > MAX_KEYTERM_LEN:
            term = term[:MAX_KEYTERM_LEN].strip()
        seen.add(term)
        cleaned.append(term)
        if len(cleaned) >= MAX_KEYTERMS:
            break
    return cleaned or None


def build_job_parameters(
    *,
    model: str = DEFAULT_MODEL,
    mode: str = DEFAULT_MODE,
    language: Optional[str] = "auto",
    with_diarization: bool = True,
    num_speakers: Optional[int] = None,
    timestamp_granularity: str = "word",
    keyterms: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build verified `job_parameters` payload for POST /speech-to-text/job/v1."""
    if mode not in ALLOWED_MODES:
        raise SarvamConfigError(f"Unsupported Saaras mode: {mode!r}. Choose from {ALLOWED_MODES}.")
    if timestamp_granularity not in ALLOWED_GRANULARITIES:
        raise SarvamConfigError(
            f"Unsupported timestamp_granularity: {timestamp_granularity!r}. Choose from {ALLOWED_GRANULARITIES}."
        )
    params: Dict[str, Any] = {
        "model": model,
        "mode": mode,
        "language_code": normalize_language_code(language, allow_auto=True, auto_value="unknown"),
        "with_diarization": bool(with_diarization),
        "timestamp_granularity": timestamp_granularity,
    }
    if num_speakers is not None:
        n = int(num_speakers)
        if not (1 <= n <= 20):
            raise SarvamConfigError(f"num_speakers must be between 1 and 20, got {num_speakers!r}.")
        params["num_speakers"] = n
    normalized_terms = normalize_keyterms(keyterms)
    if normalized_terms:
        params["keyterms"] = normalized_terms
    return params


def _extract_words(result: Dict[str, Any], offset: float = 0.0) -> List[Dict[str, Any]]:
    """Normalize Sarvam word timestamps from documented response shapes."""
    extracted: List[Dict[str, Any]] = []
    raw_words = result.get("words")
    if isinstance(raw_words, list):
        for item in raw_words:
            if not isinstance(item, dict):
                continue
            text = str(item.get("text") if "text" in item else item.get("word", "")).strip()
            if not text:
                continue
            start = item.get("start") if "start" in item else item.get("start_time_seconds")
            end = item.get("end") if "end" in item else item.get("end_time_seconds")
            if start is None or end is None:
                continue
            word_obj: Dict[str, Any] = {
                "word": text,
                "start": round(offset + float(start), 3),
                "end": round(offset + float(end), 3),
            }
            if item.get("speaker_id") is not None:
                word_obj["speaker_id"] = str(item["speaker_id"])
            extracted.append(word_obj)
        return extracted

    # Defensive fallback for legacy parallel-array `timestamps` shape.
    timestamps = result.get("timestamps")
    if isinstance(timestamps, dict):
        words = timestamps.get("words") or []
        starts = timestamps.get("start_time_seconds") or []
        ends = timestamps.get("end_time_seconds") or []
        for text, start, end in zip(words, starts, ends):
            cleaned = str(text or "").strip()
            if not cleaned:
                continue
            extracted.append({
                "word": cleaned,
                "start": round(offset + float(start), 3),
                "end": round(offset + float(end), 3),
            })
    return extracted


def _words_in_span(words: List[Dict[str, Any]], start: float, end: float) -> List[Dict[str, Any]]:
    """Assign word entries whose midpoint falls inside [start, end] (small epsilon for boundaries)."""
    eps = 0.05
    matched: List[Dict[str, Any]] = []
    for w in words:
        mid = (w["start"] + w["end"]) / 2.0
        if (start - eps) <= mid <= (end + eps):
            matched.append({"word": w["word"], "start": w["start"], "end": w["end"]})
    return matched


def saaras2whisper(result: Dict[str, Any], offset: float = 0.0) -> Dict[str, Any]:
    """Convert Saaras v4 Batch JSON output to VideoLingo's WhisperX-compatible segments dict."""
    if not isinstance(result, dict):
        raise SarvamAPIError("Saaras response must be a JSON object.")

    detected_lang = bcp47_to_iso639_1(result.get("language_code"))
    words = _extract_words(result, offset=offset)

    diarized = result.get("diarized_transcript")
    entries = diarized.get("entries") if isinstance(diarized, dict) else None
    segments: List[Dict[str, Any]] = []

    if isinstance(entries, list) and entries:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            text = str(entry.get("transcript") or entry.get("text") or "").strip()
            if not text:
                continue
            start_raw = entry.get("start_time_seconds") if "start_time_seconds" in entry else entry.get("start")
            end_raw = entry.get("end_time_seconds") if "end_time_seconds" in entry else entry.get("end")
            if start_raw is None or end_raw is None:
                continue
            start = round(offset + float(start_raw), 3)
            end = round(offset + float(end_raw), 3)
            speaker_raw = entry.get("speaker_id")
            speaker_id = str(speaker_raw) if speaker_raw is not None else None
            seg_words = _words_in_span(words, start, end) if words else []
            segment: Dict[str, Any] = {
                "text": text,
                "start": start,
                "end": max(start, end),
                "speaker_id": speaker_id,
                "words": seg_words,
            }
            segments.append(segment)
        return {"segments": segments, "language": detected_lang}

    # No diarized entries: fall back to segment-level list, word-grouped segment, or full transcript.
    raw_segments = result.get("segments")
    if isinstance(raw_segments, list) and raw_segments:
        for seg in raw_segments:
            if not isinstance(seg, dict):
                continue
            text = str(seg.get("text") or seg.get("transcript") or "").strip()
            if not text:
                continue
            start = round(offset + float(seg.get("start", 0.0)), 3)
            end = round(offset + float(seg.get("end", start)), 3)
            seg_words = _words_in_span(words, start, end) if words else []
            segments.append({
                "text": text,
                "start": start,
                "end": max(start, end),
                "speaker_id": str(seg["speaker_id"]) if seg.get("speaker_id") is not None else None,
                "words": seg_words,
            })
        return {"segments": segments, "language": detected_lang}

    transcript = str(result.get("transcript") or "").strip()
    if words:
        segments.append({
            "text": transcript or " ".join(w["word"] for w in words),
            "start": words[0]["start"],
            "end": words[-1]["end"],
            "speaker_id": words[0].get("speaker_id"),
            "words": [{"word": w["word"], "start": w["start"], "end": w["end"]} for w in words],
        })
    elif transcript:
        segments.append({
            "text": transcript,
            "start": round(offset, 3),
            "end": round(offset, 3),
            "speaker_id": None,
            "words": [],
        })

    return {"segments": segments, "language": detected_lang}


def _extract_output_filenames(status_response: Dict[str, Any]) -> List[str]:
    """Read output JSON filenames from `job_details[].outputs[].file_name`."""
    names: List[str] = []
    details = status_response.get("job_details") or []
    for item in details:
        if not isinstance(item, dict):
            continue
        for out in item.get("outputs") or []:
            if isinstance(out, dict) and out.get("file_name"):
                names.append(str(out["file_name"]))
    return names


def _upload_to_presigned_url(
    url: str,
    audio_bytes: bytes,
    *,
    content_type: str = "audio/wav",
    storage_container_type: str = "",
    http_session: Any = None,
    timeout: float = 300.0,
) -> None:
    """PUT audio bytes directly to Sarvam's pre-signed upload URL (never send API key)."""
    requester = http_session if http_session is not None else requests
    headers = {"Content-Type": content_type}
    host = (urlsplit(url).hostname or "").lower()
    if "azure" in (storage_container_type or "").lower() or host.endswith(".blob.core.windows.net"):
        headers["x-ms-blob-type"] = "BlockBlob"
    response = requester.request("PUT", url, headers=headers, data=audio_bytes, timeout=timeout)
    if response.status_code >= 400:
        raise SarvamAPIError(
            f"Sarvam Batch audio upload failed: HTTP {response.status_code}",
            status_code=response.status_code,
        )


def _download_json_from_presigned_url(
    url: str,
    *,
    http_session: Any = None,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    requester = http_session if http_session is not None else requests
    response = requester.request("GET", url, timeout=timeout)
    if response.status_code >= 400:
        raise SarvamAPIError(
            f"Sarvam Batch result download failed: HTTP {response.status_code}",
            status_code=response.status_code,
        )
    return response.json()


def _wav_duration_seconds(audio_bytes: bytes) -> float:
    """Best-effort duration reader for WAV bytes (for cost estimation)."""
    import io
    import wave

    try:
        with wave.open(io.BytesIO(audio_bytes), "rb") as reader:
            rate = reader.getframerate()
            if rate > 0:
                return reader.getnframes() / float(rate)
    except Exception:
        pass
    return 0.0


def run_batch_transcription(
    audio_bytes: bytes,
    *,
    filename: str = "audio.wav",
    content_type: str = "audio/wav",
    duration_seconds: Optional[float] = None,
    offset: float = 0.0,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    language: Optional[str] = None,
    with_diarization: Optional[bool] = None,
    num_speakers: Optional[int] = None,
    timestamp_granularity: Optional[str] = None,
    keyterms: Optional[List[str]] = None,
    poll_interval_seconds: float = 2.0,
    max_wait_seconds: float = 600.0,
    cache: Optional[SarvamCache] = None,
    rate_limiter: Optional[TokenBucket] = None,
    usage_logger: Optional[UsageLogger] = None,
    http_session: Any = None,
    sleeper: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    base_url: str = SARVAM_BASE_URL,
) -> Dict[str, Any]:
    """Run Sarvam Saaras v4 Batch ASR end-to-end with cache, throttling, and cost log."""
    if not audio_bytes:
        raise ValueError("Audio payload must be non-empty.")

    default_cache, default_limiter, default_usage = get_default_client_state()
    cache = cache if cache is not None else default_cache
    rate_limiter = rate_limiter if rate_limiter is not None else default_limiter
    usage_logger = usage_logger if usage_logger is not None else default_usage

    resolved_model = str(model or _cfg("sarvam.asr.model", DEFAULT_MODEL) or DEFAULT_MODEL)
    resolved_mode = str(mode or _cfg("sarvam.asr.mode", DEFAULT_MODE) or DEFAULT_MODE)
    resolved_lang = language if language is not None else _cfg("whisper.language", "auto")
    resolved_diarize = bool(
        with_diarization if with_diarization is not None else _cfg("sarvam.asr.with_diarization", True)
    )
    resolved_num_speakers = num_speakers if num_speakers is not None else _cfg("sarvam.asr.num_speakers", None)
    resolved_granularity = str(
        timestamp_granularity or _cfg("sarvam.asr.timestamp_granularity", "word") or "word"
    )
    resolved_keyterms = keyterms if keyterms is not None else _cfg("sarvam.asr.keyterms", None)

    job_parameters = build_job_parameters(
        model=resolved_model,
        mode=resolved_mode,
        language=resolved_lang,
        with_diarization=resolved_diarize,
        num_speakers=resolved_num_speakers,
        timestamp_granularity=resolved_granularity,
        keyterms=resolved_keyterms,
    )

    duration = float(duration_seconds) if duration_seconds is not None else _wav_duration_seconds(audio_bytes)
    cache_key = build_cache_key("stt", resolved_model, job_parameters, audio_bytes)
    cached = cache.get_json("stt", cache_key)
    if cached is not None:
        usage_logger.record(
            kind="stt",
            model=resolved_model,
            cache_key=cache_key,
            estimated_cost_inr=0.0,
            cached=True,
            units=duration,
            unit_name="seconds",
            language=job_parameters["language_code"],
        )
        return saaras2whisper(cached, offset=offset)

    api_key = configured_credentials()

    # 1. Initiate batch job
    init_resp = sarvam_post_json(
        BATCH_BASE_PATH,
        {"job_parameters": job_parameters},
        api_key=api_key,
        base_url=base_url,
        rate_limiter=rate_limiter,
        http_session=http_session,
        sleeper=sleeper,
    )
    job_id = init_resp.get("job_id")
    if not job_id:
        raise SarvamAPIError("Sarvam Batch initiate response missing 'job_id'.")
    storage_container_type = str(init_resp.get("storage_container_type") or "")

    # 2. Request pre-signed upload URL and upload audio file
    safe_name = os.path.basename(filename) or "audio.wav"
    upload_resp = sarvam_post_json(
        f"{BATCH_BASE_PATH}/upload-files",
        {"job_id": job_id, "files": [safe_name]},
        api_key=api_key,
        base_url=base_url,
        rate_limiter=rate_limiter,
        http_session=http_session,
        sleeper=sleeper,
    )
    upload_info = (upload_resp.get("upload_urls") or {}).get(safe_name)
    upload_url = upload_info.get("file_url") if isinstance(upload_info, dict) else None
    if not upload_url:
        raise SarvamAPIError(f"Sarvam Batch upload-files missing presigned URL for {safe_name!r}.")
    _upload_to_presigned_url(
        upload_url,
        audio_bytes,
        content_type=content_type,
        storage_container_type=storage_container_type,
        http_session=http_session,
    )

    # 3. Start job
    sarvam_post_json(
        f"{BATCH_BASE_PATH}/{job_id}/start",
        {},
        api_key=api_key,
        base_url=base_url,
        rate_limiter=rate_limiter,
        http_session=http_session,
        sleeper=sleeper,
    )

    # 4. Poll until terminal state
    deadline = clock() + max_wait_seconds
    status_resp: Dict[str, Any] = {}
    while True:
        _check_cancel()
        status_resp = sarvam_get_json(
            f"{BATCH_BASE_PATH}/{job_id}/status",
            api_key=api_key,
            base_url=base_url,
            rate_limiter=rate_limiter,
            http_session=http_session,
            sleeper=sleeper,
        )
        state = str(status_resp.get("job_state") or "")
        if state in TERMINAL_STATES:
            if state == "Failed":
                raise SarvamAPIError(f"Sarvam Batch job {job_id} failed: {status_resp.get('error_message', 'unknown error')}")
            break
        if clock() >= deadline:
            raise SarvamAPIError(f"Sarvam Batch job {job_id} timed out after {max_wait_seconds}s (last state={state!r}).")
        sleeper(max(0.05, float(poll_interval_seconds)))

    # 5. Request download URLs and fetch result JSON
    output_files = _extract_output_filenames(status_resp)
    if not output_files:
        raise SarvamAPIError(f"Sarvam Batch job {job_id} completed with no output files.")

    download_resp = sarvam_post_json(
        f"{BATCH_BASE_PATH}/download-files",
        {"job_id": job_id, "files": output_files},
        api_key=api_key,
        base_url=base_url,
        rate_limiter=rate_limiter,
        http_session=http_session,
        sleeper=sleeper,
    )
    first_file = output_files[0]
    download_info = (download_resp.get("download_urls") or {}).get(first_file)
    download_url = download_info.get("file_url") if isinstance(download_info, dict) else None
    if not download_url:
        raise SarvamAPIError(f"Sarvam Batch download-files missing URL for {first_file!r}.")

    result_json = _download_json_from_presigned_url(download_url, http_session=http_session)
    cache.put_json("stt", cache_key, result_json)
    cost = estimate_cost_inr(
        "stt",
        model=resolved_model,
        duration_seconds=duration,
        diarized=resolved_diarize,
    )
    usage_logger.record(
        kind="stt",
        model=resolved_model,
        cache_key=cache_key,
        estimated_cost_inr=cost,
        cached=False,
        units=duration,
        unit_name="seconds",
        language=result_json.get("language_code") or job_parameters["language_code"],
        request_id=job_id,
    )
    return saaras2whisper(result_json, offset=offset)


def transcribe_audio_sarvam(raw_audio_path: str, vocal_audio_path: str, start: Optional[float] = None, end: Optional[float] = None) -> Dict[str, Any]:
    """VideoLingo ASR backend entrypoint matching whisperX/elevenlabs/mai signature."""
    from core.asr_backend.audio_preprocess import audio_slice_wav

    configured_credentials()
    audio_bytes = audio_slice_wav(vocal_audio_path, start, end, sample_rate=16000)
    digest = hashlib.sha256(audio_bytes).hexdigest()[:10]
    duration = (end - (start or 0.0)) if end is not None else None
    result = run_batch_transcription(
        audio_bytes,
        filename=f"chunk_{digest}.wav",
        content_type="audio/wav",
        duration_seconds=duration,
        offset=float(start or 0.0),
    )
    if result.get("language"):
        try:
            from core.utils.config_utils import update_key
            update_key("whisper.detected_language", result["language"])
        except Exception:
            pass
    return result
