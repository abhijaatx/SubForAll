#!/usr/bin/env python3
"""End-to-end DubKaro seeded pipeline runner (offline mock mode by default).

Drives the real VideoLingo + Sarvam backend modules in sequence:
  1. Probe source video (ffprobe) and prepare 16kHz mono WAV input
  2. ASR: `core.asr_backend.sarvam_asr.run_batch_transcription` (Saaras v4 Batch)
     -> diarized segments + word timestamps -> `asr_whisper.json` + `cleaned_chunks.xlsx`
  3. Translate: `core.translate_sarvam.translate_lines_sarvam` (Mayura `mayura:v1`)
     -> 1-to-1 line boundary preservation for target languages
  4. Subtitles: write SRT + WebVTT + speaker-aware stage caption JSON per language
  5. TTS: `core.tts_backend.sarvam_tts.sarvam_tts` (Bulbul `bulbul:v4-flash`)
     -> distinct consistent speaker voices per diarized speaker ID
  6. Merge & Mux (ffmpeg): place cue WAVs onto exact source video timeline (zero overlap),
     encode MP3 tracks for `dubkaro_stage/assets/audio/`, and mux dubbed MP4 previews
     under `output/dubkaro_seeded/video/`
  7. Cost log & Manifest: write `UsageLogger` JSONL (`output/dubkaro_seeded/usage.jsonl`),
     regenerate `dubkaro_stage/manifest.json` + `dubkaro_stage/assets/usage_summary.json`

Usage:
    # Seeded offline run (no SARVAM_API_KEY, no network calls):
    python3 scripts/run_dubkaro_seeded.py

    # Live run once SARVAM_API_KEY and real hero clip exist (config/env only):
    export SARVAM_API_KEY=...
    python3 scripts/run_dubkaro_seeded.py --live --video path/to/hero.mp4 --langs hi,ta,te,bn,mr,en
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pandas as pd
import yaml

from core.asr_backend import sarvam_asr as sasr
from core import translate_sarvam as tsar
from core.tts_backend import sarvam_tts as stts
from core.utils import sarvam_client as sc

DEFAULT_FIXTURE = REPO_ROOT / "fixtures" / "seeded_sarvam_fixture.json"
DEFAULT_CONFIG = REPO_ROOT / "config.yaml"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "output" / "dubkaro_seeded"
DEFAULT_STAGE_DIR = REPO_ROOT / "dubkaro_stage"
DEFAULT_CACHE_DIR = DEFAULT_OUTPUT_DIR / "cache"

TTS_SAMPLE_RATE = 24000
STAGE_AUDIO_SAMPLE_RATE = 44100


def _run(cmd: List[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, capture_output=True, text=True)


def probe_media(path: Path) -> Dict[str, Any]:
    """Return duration, width, height, fps, and has_audio from ffprobe."""
    proc = _run([
        "ffprobe", "-v", "error",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(path),
    ])
    info = json.loads(proc.stdout)
    streams = info.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float((info.get("format") or {}).get("duration") or 0.0)
    width = int(v_stream.get("width", 0)) if v_stream else 0
    height = int(v_stream.get("height", 0)) if v_stream else 0
    return {
        "duration": round(duration, 3),
        "width": width,
        "height": height,
        "has_video": v_stream is not None,
        "has_audio": a_stream is not None,
    }


def _synthesize_tone_wav_bytes(
    duration_sec: float,
    freq_hz: float,
    *,
    sample_rate: int = TTS_SAMPLE_RATE,
    harmonic_scale: float = 1.0,
) -> bytes:
    """Create a soft, unmistakable mono PCM WAV tone representing one speaker cue."""
    total_samples = max(1, int(round(duration_sec * sample_rate)))
    two_pi = 2.0 * math.pi
    frames = bytearray()
    for i in range(total_samples):
        t = i / sample_rate
        fade = min(1.0, t / 0.12, (duration_sec - t) / 0.16)
        cadence = 0.56 + 0.44 * (0.5 + 0.5 * math.sin(two_pi * 2.4 * t))
        val = (
            0.66 * math.sin(two_pi * freq_hz * t)
            + 0.22 * math.sin(two_pi * (freq_hz * 2.0 * harmonic_scale) * t)
            + 0.12 * math.sin(two_pi * (freq_hz * 1.498) * t)
        )
        pcm = max(-32767, min(32767, int(0.22 * fade * cadence * val * 32767)))
        frames.extend(struct.pack("<h", pcm))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(frames)
    return buf.getvalue()


def _make_silence_wav_bytes(duration_sec: float, sample_rate: int = 16000) -> bytes:
    n = max(1, int(round(duration_sec * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n)
    return buf.getvalue()


def _wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate()
        return wf.getnframes() / float(rate) if rate > 0 else 0.0


def extract_or_prepare_asr_wav(video_path: Path, out_wav: Path, duration_sec: float, has_audio: bool) -> Path:
    """Extract 16kHz mono WAV via ffmpeg if video has audio; else create seeded silent input WAV."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    if has_audio:
        _run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(video_path),
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
            str(out_wav),
        ])
    else:
        out_wav.write_bytes(_make_silence_wav_bytes(duration_sec, sample_rate=16000))
    return out_wav


class _MockHTTPResponse:
    def __init__(self, status_code: int = 200, body: Any = None, text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text
        self.headers: Dict[str, str] = {}

    def json(self) -> Any:
        return self._body


class SeededSarvamSession:
    """In-process mock HTTP session serving fixture responses for Saaras, Mayura, and Bulbul.

    Never performs any network I/O. Records every request so tests can assert
    zero extra calls on cache hits and exact voice/language parameters.
    """

    def __init__(self, fixture: Dict[str, Any], speaker_voices_v4: Dict[str, str]):
        self.fixture = fixture
        self.speaker_voices_v4 = speaker_voices_v4
        self.calls: List[Dict[str, Any]] = []
        self._status_polls = 0

        # Build lookup maps from fixture
        self.lang_by_code: Dict[str, Dict[str, Any]] = {
            item["code"]: item for item in fixture["languages"]
        }
        source_code = fixture["sourceLanguage"]
        source_lines = self.lang_by_code[source_code]["translations"]
        self.source_line_to_idx: Dict[str, int] = {
            line.strip(): idx for idx, line in enumerate(source_lines)
        }
        self.cue_durations: List[float] = [
            round(float(e["end_time_seconds"]) - float(e["start_time_seconds"]), 3)
            for e in fixture["saarasBatchResponse"]["diarized_transcript"]["entries"]
        ]
        # Reverse lookup: (lang_code, cue_text) -> (cue_idx, speaker_key)
        self.cue_text_lookup: Dict[Tuple[str, str], int] = {}
        for item in fixture["languages"]:
            for idx, txt in enumerate(item["translations"]):
                self.cue_text_lookup[(item["code"], txt.strip())] = idx
        self.voice_to_speaker_idx: Dict[str, int] = {
            speaker_voices_v4.get("0", "shubh_enhi_ads"): 0,
            speaker_voices_v4.get("1", "simran_en_customer"): 1,
        }

    def request(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        json: Optional[Dict[str, Any]] = None,
        data: Any = None,
        timeout: Optional[float] = None,
    ) -> _MockHTTPResponse:
        self.calls.append({"method": method, "url": url, "json": json})

        # 1. Saaras v4 Batch STT lifecycle
        if method == "POST" and url.endswith("/speech-to-text/job/v1"):
            return _MockHTTPResponse(202, {
                "job_id": "mock-saaras-job-001",
                "job_state": "Accepted",
                "storage_container_type": "Azure_V1",
            })
        if method == "POST" and url.endswith("/upload-files"):
            fname = (json or {})["files"][0]
            return _MockHTTPResponse(200, {
                "upload_urls": {
                    fname: {"file_url": f"https://mock.local/upload/{fname}"}
                }
            })
        if method == "PUT" and url.startswith("https://mock.local/upload/"):
            return _MockHTTPResponse(201, text="")
        if method == "POST" and url.endswith("/mock-saaras-job-001/start"):
            return _MockHTTPResponse(200, {"job_state": "Pending"})
        if method == "GET" and url.endswith("/mock-saaras-job-001/status"):
            self._status_polls += 1
            if self._status_polls == 1:
                return _MockHTTPResponse(200, {"job_id": "mock-saaras-job-001", "job_state": "Running"})
            return _MockHTTPResponse(200, {
                "job_id": "mock-saaras-job-001",
                "job_state": "Completed",
                "job_details": [{"outputs": [{"file_name": "saaras_out_0.json"}]}],
            })
        if method == "POST" and url.endswith("/download-files"):
            return _MockHTTPResponse(200, {
                "download_urls": {
                    "saaras_out_0.json": {"file_url": "https://mock.local/download/saaras_out_0.json"}
                }
            })
        if method == "GET" and url.endswith("/download/saaras_out_0.json"):
            return _MockHTTPResponse(200, self.fixture["saarasBatchResponse"])

        # 2. Mayura / Sarvam Translate
        if method == "POST" and url.endswith("/translate"):
            body = json or {}
            tgt = body["target_language_code"]
            raw_lines = str(body["input"]).split("\n")
            target_entry = self.lang_by_code.get(tgt)
            if not target_entry:
                return _MockHTTPResponse(400, text=f"No fixture translations for {tgt}")
            translated = []
            for line in raw_lines:
                idx = self.source_line_to_idx.get(line.strip())
                if idx is None:
                    translated.append(f"[{tgt}] {line}")
                else:
                    translated.append(target_entry["translations"][idx])
            return _MockHTTPResponse(200, {
                "request_id": f"mock-tr-{tgt}",
                "source_language_code": body.get("source_language_code", "hi-IN"),
                "translated_text": "\n".join(translated),
            })

        # 3. Bulbul TTS
        if method == "POST" and url.endswith("/text-to-speech"):
            body = json or {}
            lang_code = body["language_code"]
            speaker_voice = body["speaker"]
            text = str(body["text"]).strip()
            lang_entry = self.lang_by_code.get(lang_code)
            if not lang_entry:
                return _MockHTTPResponse(400, text=f"No fixture TTS tones for {lang_code}")
            cue_idx = self.cue_text_lookup.get((lang_code, text), 0)
            dur = self.cue_durations[cue_idx] if cue_idx < len(self.cue_durations) else 3.0
            spk_idx = self.voice_to_speaker_idx.get(speaker_voice, cue_idx % 2)
            freqs = lang_entry["placeholderToneHz"]
            freq_hz = float(freqs[spk_idx % len(freqs)])
            harmonic_scale = 1.0 if spk_idx == 0 else 1.025
            wav_bytes = _synthesize_tone_wav_bytes(
                dur,
                freq_hz,
                sample_rate=int(body.get("speech_sample_rate", TTS_SAMPLE_RATE)),
                harmonic_scale=harmonic_scale,
            )
            return _MockHTTPResponse(200, {
                "request_id": f"mock-tts-{lang_code}-{cue_idx}",
                "audios": [base64.b64encode(wav_bytes).decode("ascii")],
            })

        raise AssertionError(f"Unexpected mock Sarvam call: {method} {url}")


def _fmt_srt_time(seconds: float) -> str:
    ms = int(round(max(0.0, seconds) * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _fmt_vtt_time(seconds: float) -> str:
    return _fmt_srt_time(seconds).replace(",", ".")


def write_srt_and_vtt(cues: List[Dict[str, Any]], srt_path: Path, vtt_path: Path) -> None:
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    vtt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_blocks = []
    vtt_blocks = ["WEBVTT", ""]
    for idx, cue in enumerate(cues, start=1):
        srt_blocks.append(
            f"{idx}\n{_fmt_srt_time(cue['start'])} --> {_fmt_srt_time(cue['end'])}\n{cue['text']}"
        )
        vtt_blocks.append(
            f"{idx}\n{_fmt_vtt_time(cue['start'])} --> {_fmt_vtt_time(cue['end'])}\n<v {cue['speaker']}>{cue['text']}"
        )
        vtt_blocks.append("")
    srt_path.write_text("\n\n".join(srt_blocks) + "\n", encoding="utf-8")
    vtt_path.write_text("\n".join(vtt_blocks).rstrip() + "\n", encoding="utf-8")


def write_cleaned_chunks_xlsx(whisper_result: Dict[str, Any], out_xlsx: Path) -> None:
    """Write VideoLingo-compatible cleaned_chunks.xlsx carrying diarized speaker_id."""
    rows = []
    for seg in whisper_result.get("segments") or []:
        spk = seg.get("speaker_id")
        words = seg.get("words") or []
        if words:
            for w in words:
                rows.append({
                    "text": w["word"],
                    "start": float(w["start"]),
                    "end": float(w["end"]),
                    "speaker_id": spk,
                })
        else:
            rows.append({
                "text": seg["text"],
                "start": float(seg["start"]),
                "end": float(seg["end"]),
                "speaker_id": spk,
            })
    out_xlsx.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_excel(out_xlsx, index=False)


def merge_cue_wavs_to_timeline(
    cue_items: List[Tuple[float, float, Path]],
    total_duration: float,
    out_wav: Path,
    sample_rate: int = TTS_SAMPLE_RATE,
) -> Dict[str, Any]:
    """Place per-cue mono PCM WAVs onto a single exact-duration timeline (zero overlap)."""
    total_samples = int(round(total_duration * sample_rate))
    timeline = [0] * total_samples
    cue_reports = []

    for start_s, end_s, wav_path in cue_items:
        target_dur = max(0.0, end_s - start_s)
        actual_dur = _wav_duration(wav_path)
        speed_factor = 1.0
        fitted_path = wav_path

        # If a real TTS cue ever exceeds its slot, apply gentle ffmpeg atempo fit check.
        if target_dur > 0 and actual_dur > target_dur + 0.05:
            ratio = min(1.4, actual_dur / target_dur)
            speed_factor = round(ratio, 3)
            tmp_fit = wav_path.with_suffix(".fit.wav")
            _run([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(wav_path),
                "-filter:a", f"atempo={ratio:.4f}",
                "-ar", str(sample_rate), "-ac", "1", "-c:a", "pcm_s16le",
                str(tmp_fit),
            ])
            fitted_path = tmp_fit

        with wave.open(str(fitted_path), "rb") as wf:
            if wf.getnchannels() != 1 or wf.getsampwidth() != 2 or wf.getframerate() != sample_rate:
                raise ValueError(f"Expected mono 16-bit {sample_rate}Hz WAV for {fitted_path}")
            raw = wf.readframes(wf.getnframes())

        sample_count = len(raw) // 2
        samples = struct.unpack(f"<{sample_count}h", raw)
        start_idx = max(0, int(round(start_s * sample_rate)))
        max_len = min(sample_count, max(0, total_samples - start_idx))
        for i in range(max_len):
            mixed = timeline[start_idx + i] + samples[i]
            timeline[start_idx + i] = max(-32767, min(32767, mixed))

        cue_reports.append({
            "start": round(start_s, 3),
            "end": round(end_s, 3),
            "slot_duration_s": round(target_dur, 3),
            "tts_duration_s": round(actual_dur, 3),
            "speed_factor": speed_factor,
        })

    out_wav.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack(f"<{total_samples}h", *timeline))

    return {"duration_s": round(total_duration, 3), "cues": cue_reports}


def encode_mp3(in_wav: Path, out_mp3: Path, bitrate: str = "64k", sample_rate: int = STAGE_AUDIO_SAMPLE_RATE) -> None:
    out_mp3.parent.mkdir(parents=True, exist_ok=True)
    _run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(in_wav),
        "-c:a", "libmp3lame",
        "-b:a", bitrate,
        "-ar", str(sample_rate),
        "-ac", "1",
        str(out_mp3),
    ])


def mux_dubbed_mp4(video_path: Path, dub_wav: Path, out_mp4: Path) -> None:
    """Mux muted hero video + dubbed audio track (VideoLingo _12_dub_to_vid equivalent)."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    _run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(video_path),
        "-i", str(dub_wav),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "copy",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        "-shortest",
        str(out_mp4),
    ])


def summarize_usage_by_language(usage_log_path: Path, source_code: str, target_codes: List[str]) -> Dict[str, Any]:
    """Read real UsageLogger JSONL and compute per-language + total estimated INR costs."""
    entries: List[Dict[str, Any]] = []
    if usage_log_path.is_file():
        for line in usage_log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                entries.append(json.loads(line))

    by_kind: Dict[str, float] = {}
    by_lang: Dict[str, float] = {}
    stt_total = 0.0
    calls = 0
    cache_hits = 0

    for item in entries:
        calls += 1
        if item.get("cached"):
            cache_hits += 1
        cost = float(item.get("estimated_cost_inr", 0.0))
        kind = str(item.get("kind", "other"))
        lang = str(item.get("language") or "")
        by_kind[kind] = round(by_kind.get(kind, 0.0) + cost, 6)
        if kind == "stt":
            stt_total = round(stt_total + cost, 6)
        elif lang:
            by_lang[lang] = round(by_lang.get(lang, 0.0) + cost, 6)

    dub_langs = [c for c in target_codes if c != source_code]
    shared_stt_per_dub = (stt_total / len(dub_langs)) if dub_langs else 0.0
    allocated_by_lang: Dict[str, float] = {}
    for code in target_codes:
        if code == source_code:
            allocated_by_lang[code] = 0.0
        else:
            allocated_by_lang[code] = round(by_lang.get(code, 0.0) + shared_stt_per_dub, 4)

    total_inr = round(sum(by_kind.values()), 6)
    return {
        "schemaVersion": 1,
        "sourceLog": str(usage_log_path.name),
        "currency": "INR",
        "calls": calls,
        "cacheHits": cache_hits,
        "byKindInr": by_kind,
        "sharedSttInr": stt_total,
        "sharedSttPerDubInr": round(shared_stt_per_dub, 6),
        "directByLangInr": by_lang,
        "allocatedByLangInr": allocated_by_lang,
        "totalInr": total_inr,
    }


def _proportional_words(text: str, start: float, end: float) -> List[Dict[str, Any]]:
    """Distribute translated caption words proportionally across a cue span (ready for karaoke)."""
    tokens = [tok for tok in text.split() if tok]
    if not tokens:
        return []
    weights = [max(1, len(tok)) for tok in tokens]
    total_w = float(sum(weights))
    span = max(0.05, end - start)
    cursor = start
    out = []
    for idx, (tok, w) in enumerate(zip(tokens, weights)):
        dur = span * (w / total_w)
        w_end = end if idx == len(tokens) - 1 else round(cursor + dur, 3)
        out.append({"word": tok, "start": round(cursor, 3), "end": max(round(cursor, 3), w_end)})
        cursor = w_end
    return out


def run_pipeline(
    *,
    live: bool = False,
    video_path: Optional[Path] = None,
    fixture_path: Path = DEFAULT_FIXTURE,
    config_path: Path = DEFAULT_CONFIG,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    stage_dir: Path = DEFAULT_STAGE_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    langs: Optional[List[str]] = None,
    fresh_cache: bool = True,
    mux_videos: bool = True,
    http_session: Any = None,
) -> Dict[str, Any]:
    """Run the DubKaro end-to-end pipeline and regenerate stage assets + manifest.json."""
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    sarvam_cfg = cfg.get("sarvam") or {}
    tts_cfg = sarvam_cfg.get("tts") or {}
    speaker_voices_v4 = {str(k): str(v) for k, v in (tts_cfg.get("speaker_voices") or {}).items()}
    translate_cfg = sarvam_cfg.get("translate") or {}
    asr_cfg = sarvam_cfg.get("asr") or {}

    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    is_placeholder = not live

    resolved_video = video_path or (REPO_ROOT / fixture["sourceVideo"])
    if not resolved_video.is_file():
        raise FileNotFoundError(f"Source video not found: {resolved_video}")

    if fresh_cache and cache_dir.exists() and not live:
        shutil.rmtree(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    usage_log = output_dir / "usage.jsonl"
    if fresh_cache and usage_log.exists() and not live:
        usage_log.unlink()

    cache = sc.SarvamCache(cache_dir)
    limiter = sc.TokenBucket(6000 if not live else sc.DEFAULT_RATE_LIMIT_PER_MIN, sleeper=lambda _: None if not live else None)
    if live:
        limiter = sc.TokenBucket(sc.DEFAULT_RATE_LIMIT_PER_MIN)
    usage_logger = sc.UsageLogger(usage_log)

    if live:
        sc.get_api_key()  # Fail clearly before doing work if SARVAM_API_KEY is missing.
        session = http_session
        env_patch: Any = patch.dict(os.environ, {}, clear=False)
    else:
        session = http_session if http_session is not None else SeededSarvamSession(fixture, speaker_voices_v4)
        # Mock-only dummy key scoped tightly inside this offline function; never persisted or logged.
        env_patch = patch.dict(os.environ, {"SARVAM_API_KEY": "mock-offline-seeded-key"}, clear=False)

    # 1. Probe source video & extract/prepare 16kHz mono WAV
    video_info = probe_media(resolved_video)
    duration = float(video_info["duration"])
    asr_wav = extract_or_prepare_asr_wav(
        resolved_video,
        output_dir / "audio" / "source_16k.wav",
        duration,
        video_info["has_audio"],
    )
    audio_bytes = asr_wav.read_bytes()

    # Select languages (defaults to fixture languages in order)
    fixture_langs = fixture["languages"]
    if langs:
        wanted = {sc.normalize_language_code(l) for l in langs}
        selected_langs = [l for l in fixture_langs if l["code"] in wanted]
    else:
        selected_langs = list(fixture_langs)

    source_lang_code = str(fixture["sourceLanguage"])
    source_iso = sc.bcp47_to_iso639_1(source_lang_code) or "hi"
    speakers_meta = fixture["speakers"]

    subtitles_dir = output_dir / "subtitles"
    dubs_dir = output_dir / "dubs"
    video_out_dir = output_dir / "video"
    stage_audio_dir = stage_dir / "assets" / "audio"
    stage_captions_dir = stage_dir / "assets" / "captions"
    stage_audio_dir.mkdir(parents=True, exist_ok=True)
    stage_captions_dir.mkdir(parents=True, exist_ok=True)

    merge_reports: Dict[str, Any] = {}
    lang_manifest_entries: List[Dict[str, Any]] = []

    with env_patch:
        # 2. ASR via Saaras v4 Batch backend
        whisper_result = sasr.run_batch_transcription(
            audio_bytes,
            filename=asr_wav.name,
            content_type="audio/wav",
            duration_seconds=duration,
            model=asr_cfg.get("model", sasr.DEFAULT_MODEL),
            mode=asr_cfg.get("mode", sasr.DEFAULT_MODE),
            language=source_iso,
            with_diarization=bool(asr_cfg.get("with_diarization", True)),
            num_speakers=asr_cfg.get("num_speakers") or 2,
            timestamp_granularity=asr_cfg.get("timestamp_granularity", "word"),
            keyterms=asr_cfg.get("keyterms") or None,
            poll_interval_seconds=0.05 if not live else 2.0,
            cache=cache,
            rate_limiter=limiter,
            usage_logger=usage_logger,
            http_session=session,
            sleeper=(lambda _: None) if not live else __import__("time").sleep,
        )

        # Save VideoLingo-compatible ASR outputs
        asr_json_path = output_dir / "asr_whisper.json"
        asr_json_path.write_text(
            json.dumps(whisper_result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        cleaned_chunks_path = output_dir / "cleaned_chunks.xlsx"
        write_cleaned_chunks_xlsx(whisper_result, cleaned_chunks_path)

        segments = whisper_result["segments"]
        source_texts = [seg["text"] for seg in segments]

        # Build speaker dataframe matching VideoLingo's _8_1_audio_task.py schema
        task_df = pd.DataFrame([
            {"number": idx + 1, "speaker_id": seg.get("speaker_id") or "0"}
            for idx, seg in enumerate(segments)
        ])

        # 3–6. Per-language translate -> subtitles -> Bulbul TTS -> timeline merge -> MP3 & MP4
        for lang in selected_langs:
            lang_id = lang["id"]
            lang_code = lang["code"]
            is_original = bool(lang.get("original", lang_code == source_lang_code))

            if is_original:
                lines = list(source_texts)
            else:
                lines = tsar.translate_lines_sarvam(
                    source_texts,
                    source_language=source_lang_code,
                    target_language=lang_code,
                    model=translate_cfg.get("model", tsar.MODEL_MAYURA),
                    mode=translate_cfg.get("mode", "modern-colloquial"),
                    numerals_format=translate_cfg.get("numerals_format", "international"),
                    cache=cache,
                    rate_limiter=limiter,
                    usage_logger=usage_logger,
                    http_session=session,
                    sleeper=(lambda _: None) if not live else None,
                )
            if len(lines) != len(segments):
                raise RuntimeError(f"Line count mismatch for {lang_code}: got {len(lines)}, expected {len(segments)}")

            # Build stage cues + SRT/VTT
            cues: List[Dict[str, Any]] = []
            cue_wav_items: List[Tuple[float, float, Path]] = []
            cue_voices_used: Dict[str, str] = {}

            for idx, (seg, text) in enumerate(zip(segments, lines), start=1):
                raw_spk = str(seg.get("speaker_id") if seg.get("speaker_id") is not None else "0")
                spk_meta = speakers_meta.get(raw_spk) or {"id": f"S{int(raw_spk) + 1}" if raw_spk.isdigit() else raw_spk, "label": f"Speaker {raw_spk}", "accent": "speaker-1"}
                words = seg.get("words") if is_original and seg.get("words") else _proportional_words(text, seg["start"], seg["end"])
                cues.append({
                    "start": round(float(seg["start"]), 3),
                    "end": round(float(seg["end"]), 3),
                    "speakerId": spk_meta["id"],
                    "speaker": spk_meta["label"],
                    "speakerKey": raw_spk,
                    "text": text,
                    "words": words,
                })

                # Synthesize per-cue WAV using real `sarvam_tts` entrypoint
                cue_wav = dubs_dir / "cues" / lang_id / f"{idx:02d}_spk{raw_spk}.wav"
                resolved_voice = stts.select_voice(
                    raw_spk,
                    model=tts_cfg.get("model", stts.DEFAULT_MODEL),
                    speaker_voices=speaker_voices_v4,
                    default_voice=tts_cfg.get("default_voice"),
                )
                cue_voices_used[spk_meta["id"]] = resolved_voice
                stts.sarvam_tts(
                    text,
                    str(cue_wav),
                    number=idx,
                    task_df=task_df,
                    language=lang_code,
                    model=tts_cfg.get("model", stts.DEFAULT_MODEL),
                    pace=float(tts_cfg.get("pace", 1.0)),
                    speech_sample_rate=TTS_SAMPLE_RATE,
                    output_audio_codec="wav",
                    enable_preprocessing=bool(tts_cfg.get("enable_preprocessing", True)),
                    speaker_voices=speaker_voices_v4,
                    cache=cache,
                    rate_limiter=limiter,
                    usage_logger=usage_logger,
                    http_session=session,
                    sleeper=(lambda _: None) if not live else None,
                )
                cue_wav_items.append((float(seg["start"]), float(seg["end"]), cue_wav))

            # Write VideoLingo-compatible SRT + WebVTT
            srt_path = subtitles_dir / f"{lang_id}.srt"
            vtt_path = subtitles_dir / f"{lang_id}.vtt"
            write_srt_and_vtt(cues, srt_path, vtt_path)

            # Write stage caption JSON directly from pipeline outputs
            cap_payload = {
                "language": lang_id,
                "languageCode": lang_code,
                "placeholder": is_placeholder,
                "generatedBy": "scripts/run_dubkaro_seeded.py",
                "voices": cue_voices_used,
                "cues": cues,
            }
            (stage_captions_dir / f"{lang_id}.json").write_text(
                json.dumps(cap_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            # Merge cues onto exact source video timeline
            merged_wav = dubs_dir / f"{lang_id}.wav"
            merge_reports[lang_id] = merge_cue_wavs_to_timeline(
                cue_wav_items,
                duration,
                merged_wav,
                sample_rate=TTS_SAMPLE_RATE,
            )

            # Encode stage MP3 track
            stage_mp3 = stage_audio_dir / f"{lang_id}.mp3"
            encode_mp3(merged_wav, stage_mp3, bitrate="64k", sample_rate=STAGE_AUDIO_SAMPLE_RATE)

            # Mux preview MP4 (VideoLingo _12_dub_to_vid equivalent)
            if mux_videos:
                mux_dubbed_mp4(resolved_video, merged_wav, video_out_dir / f"{lang_id}_dub.mp4")

            lang_manifest_entries.append({
                "id": lang_id,
                "code": lang_code,
                "label": lang["label"],
                "englishName": lang["englishName"],
                "role": lang["role"],
                "original": is_original,
                "audioSrc": f"assets/audio/{lang_id}.mp3",
                "captionsSrc": f"assets/captions/{lang_id}.json",
                "srtPath": f"../output/dubkaro_seeded/subtitles/{lang_id}.srt",
                "vttPath": f"../output/dubkaro_seeded/subtitles/{lang_id}.vtt",
                "voices": cue_voices_used,
                "placeholder": is_placeholder,
                "placeholderToneHz": lang.get("placeholderToneHz"),
            })

    # 7. Compute honest cost summary from actual UsageLogger JSONL
    target_codes = [l["code"] for l in selected_langs]
    usage_summary = summarize_usage_by_language(usage_log, source_lang_code, target_codes)
    usage_summary["placeholder"] = is_placeholder
    usage_summary["models"] = {
        "asr": asr_cfg.get("model", sasr.DEFAULT_MODEL),
        "translate": translate_cfg.get("model", tsar.MODEL_MAYURA),
        "tts": tts_cfg.get("model", stts.DEFAULT_MODEL),
    }

    for entry in lang_manifest_entries:
        cost = float(usage_summary["allocatedByLangInr"].get(entry["code"], 0.0))
        entry["estimatedCostInr"] = round(cost, 4)
        entry["costNote"] = "Original audio" if entry["original"] else f"Est. ₹{cost:.2f}"

    stage_usage_path = stage_dir / "assets" / "usage_summary.json"
    stage_usage_path.write_text(
        json.dumps(usage_summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    manifest_speakers = {
        meta["id"]: {"label": meta["label"], "accent": meta["accent"]}
        for meta in speakers_meta.values()
    }
    rel_video = os.path.relpath(resolved_video, stage_dir).replace(os.sep, "/")
    poster_path = REPO_ROOT / fixture["sourcePoster"]
    rel_poster = os.path.relpath(poster_path, stage_dir).replace(os.sep, "/") if poster_path.is_file() else ""

    manifest = {
        "schemaVersion": 2,
        "title": "DubKaro Demo Stage",
        "placeholder": is_placeholder,
        "placeholderNotice": (
            "Seeded offline run using mocked Sarvam AI responses (Saaras v4, Mayura, Bulbul) "
            "and ffmpeg placeholder media. Swap in SARVAM_API_KEY + real hero clip for live outputs."
            if is_placeholder
            else "Live Sarvam AI pipeline outputs."
        ),
        "pipeline": {
            "runner": "scripts/run_dubkaro_seeded.py",
            "mode": "live" if live else "seeded-mock",
            "sourceDurationSeconds": duration,
            "models": usage_summary["models"],
            "speakerVoices": speaker_voices_v4,
            "cacheCalls": usage_summary["calls"],
            "cacheHits": usage_summary["cacheHits"],
        },
        "duration": duration,
        "aspectRatio": "16/9",
        "defaultLanguage": source_iso,
        "videoSrc": rel_video,
        "posterSrc": rel_poster,
        "usageSummarySrc": "assets/usage_summary.json",
        "currency": "INR",
        "usageSummary": {
            "currency": "INR",
            "totalInr": usage_summary["totalInr"],
            "sharedSttInr": usage_summary["sharedSttInr"],
            "byKindInr": usage_summary["byKindInr"],
            "calls": usage_summary["calls"],
            "cacheHits": usage_summary["cacheHits"],
        },
        "speakers": manifest_speakers,
        "languages": lang_manifest_entries,
    }

    manifest_path = stage_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    report = {
        "mode": "live" if live else "seeded-mock",
        "sourceVideo": str(resolved_video),
        "videoInfo": video_info,
        "languages": [l["id"] for l in selected_langs],
        "mergeReports": merge_reports,
        "usageSummary": usage_summary,
        "mockHttpCalls": len(session.calls) if hasattr(session, "calls") else None,
        "outputs": {
            "asrJson": str(asr_json_path),
            "cleanedChunksXlsx": str(cleaned_chunks_path),
            "usageLog": str(usage_log),
            "manifest": str(manifest_path),
            "stageUsageSummary": str(stage_usage_path),
        },
    }
    (output_dir / "pipeline_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Run DubKaro seeded end-to-end pipeline.")
    parser.add_argument("--live", action="store_true", help="Call live Sarvam APIs using SARVAM_API_KEY env var.")
    parser.add_argument("--video", type=Path, default=None, help="Override source hero video path.")
    parser.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE, help="Path to seeded Sarvam fixture JSON.")
    parser.add_argument("--langs", type=str, default=None, help="Comma-separated language codes (default: all 6).")
    parser.add_argument("--keep-cache", action="store_true", help="Reuse existing seeded cache instead of clearing first.")
    parser.add_argument("--no-mux", action="store_true", help="Skip muxing dubbed preview MP4s.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--stage-dir", type=Path, default=DEFAULT_STAGE_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    args = parser.parse_args()

    lang_list = [x.strip() for x in args.langs.split(",") if x.strip()] if args.langs else None
    report = run_pipeline(
        live=args.live,
        video_path=args.video,
        fixture_path=args.fixture,
        langs=lang_list,
        fresh_cache=not args.keep_cache,
        mux_videos=not args.no_mux,
        output_dir=args.output_dir,
        stage_dir=args.stage_dir,
        cache_dir=args.cache_dir,
    )
    summary = report["usageSummary"]
    print(f"\nDubKaro pipeline complete ({report['mode']})")
    print(f"  Source: {report['sourceVideo']} ({report['videoInfo']['duration']:.3f}s)")
    print(f"  Languages: {', '.join(report['languages'])}")
    print(f"  API calls logged: {summary['calls']} (cache hits: {summary['cacheHits']})")
    print(f"  Estimated total cost: ₹{summary['totalInr']:.4f} (by kind: {summary['byKindInr']})")
    print(f"  Manifest: {report['outputs']['manifest']}")
    print(f"  Usage log: {report['outputs']['usageLog']}")


if __name__ == "__main__":
    main()
