# DubKaro — Sarvam API Spike Notes (2026-12-25)

All contract details below were verified against `docs.sarvam.ai` on 2026-12-25 and implemented with **mocked HTTP unit tests** (no live Sarvam API calls were made in this session because `SARVAM_API_KEY` and a hero clip are not yet provided).

---

## 1. Authentication, Rate Limits & Billing

- **Base URL:** `https://api.sarvam.ai`
- **Auth header:** `api-subscription-key: <SARVAM_API_KEY>`
- **Key storage:** read strictly from environment variable `SARVAM_API_KEY` (server-side only; never stored in `config.yaml` or committed).
- **Rate limits:** token-bucket account-wide limits (shared across keys), HTTP `429` on exhaustion. Client throttles conservatively to **50 req/min** in `core/utils/sarvam_client.py` and retries `408`/`429`/`5xx` with exponential backoff (respecting `Retry-After`).
- **Billing:** INR (excl. GST); ₹100 free signup credits. Exhausted credits return HTTP `402` (`insufficient_quota_error`), which fails fast without retry.
- **Estimated pricing used in `core/utils/sarvam_client.py` (verify in Indus dashboard):**
  - Saaras v4 Batch STT: ₹30/hr (standard), ₹45/hr (diarized)
  - Translation (`mayura:v1` / `sarvam-translate:v1`): ₹20 / 10k chars
  - Bulbul v4 Flash (`bulbul:v4-flash`): ₹20 / 10k chars (Bulbul v3: ₹30 / 10k chars)
- **Sources:**
  - https://docs.sarvam.ai/api-reference-docs/getting-started
  - https://docs.sarvam.ai/api-reference-docs/rate-limits
  - https://docs.sarvam.ai/api-reference-docs/pricing

---

## 2. Saaras v4 Batch ASR (`core/asr_backend/sarvam_asr.py`)

- **Model:** `saaras:v4`
- **Modes:** `transcribe`, `translate`, `verbatim`, `translit`, `codemix`
- **Why Batch:** speaker diarization (`with_diarization: true`) is Batch-only (not available on synchronous REST); supports up to **2 hours/file** and **20 files/job**.
- **Word timestamps:** `timestamp_granularity: "word"` (replaces legacy `with_timestamps`).
- **Keyterms:** up to 50 terms, max 64 chars each (code truncates/deduplicates automatically).
- **Verified REST lifecycle:**
  1. `POST /speech-to-text/job/v1` with `{"job_parameters": {model, mode, language_code, with_diarization, timestamp_granularity, num_speakers?, keyterms?}}` → `202` `{job_id, storage_container_type}` (`language_code: "unknown"` enables auto-detect)
  2. `POST /speech-to-text/job/v1/upload-files` with `{"job_id", "files": [filename]}` → `upload_urls[filename].file_url`
  3. `PUT <presigned file_url>` with raw audio bytes (**do not** send `api-subscription-key`; sends `x-ms-blob-type: BlockBlob` for Azure containers)
  4. `POST /speech-to-text/job/v1/{job_id}/start`
  5. Poll `GET /speech-to-text/job/v1/{job_id}/status` until `job_state` is `Completed`, `PartiallyCompleted`, or `Failed`
  6. Extract filenames from `job_details[].outputs[].file_name`, then `POST /speech-to-text/job/v1/download-files` with `{"job_id", "files": [...]}`
  7. `GET <presigned file_url>` → JSON transcript
- **Expected output fields:**
  - `language_code` (BCP-47, e.g. `hi-IN` → normalized to `hi`)
  - `diarized_transcript.entries[]`: `{transcript, start_time_seconds, end_time_seconds, speaker_id}`
  - `words[]`: `{text, start, end}` (code also handles legacy `timestamps: {words, start_time_seconds, end_time_seconds}` and plain `transcript` fallbacks)
- **Speaker threading:** `process_transcription()` in `core/asr_backend/audio_preprocess.py` already stores `speaker_id` in `output/log/cleaned_chunks.xlsx`. `attach_speaker_ids()` in `core/_8_1_audio_task.py` assigns each dubbing task row the dominant overlapping `speaker_id`, which `sarvam_tts` reads per row.
- **Source:** https://docs.sarvam.ai/api-reference-docs/speech-to-text/batch

---

## 3. Translation: Mayura & Sarvam Translate (`core/translate_sarvam.py`)

- **Endpoint:** `POST https://api.sarvam.ai/translate`
- **Models & limits:**
  - `mayura:v1` (default): ≤1,000 chars/req, 11 languages (`en-IN`, `hi-IN`, `bn-IN`, `ta-IN`, `te-IN`, `mr-IN`, `gu-IN`, `kn-IN`, `ml-IN`, `pa-IN`, `od-IN`), accepts `source_language_code: "auto"`.
    - `mode`: `formal` | `modern-colloquial` (DubKaro default) | `classic-colloquial` | `code-mixed`
    - `output_script` (Mayura only): `roman` | `fully-native` | `spoken-form-in-native`
    - `speaker_gender`: `Male` | `Female`
    - `numerals_format`: `international` | `native`
  - `sarvam-translate:v1`: ≤2,000 chars/req, 22 scheduled Indic languages + English, requires **explicit** `source_language_code`, `formal` mode only.
- **Response:** `{"request_id": "...", "translated_text": "...", "source_language_code": "..."}`
- **Integration (`core/_4_2_translate.py`):** controlled by `translate_provider`:
  - `'llm'` (fallback default when key is absent): unchanged upstream VideoLingo LLM path.
  - `'auto'` (set in DubKaro `config.yaml`): uses Sarvam for supported Indic languages when `sarvam.translate.enabled: true`, otherwise falls through to LLM.
  - `'sarvam'`: always uses Sarvam.
  - LLM-based `check_len_then_trim` is skipped during Sarvam-only runs unless `sarvam.translate.llm_trim: true`.
- **Source:** https://docs.sarvam.ai/api-reference-docs/translate

---

## 4. Bulbul TTS (`core/tts_backend/sarvam_tts.py`)

- **Endpoint:** `POST https://api.sarvam.ai/text-to-speech`
- **Models:**
  - `bulbul:v4-flash` (default; 200+ persona voices formatted `<name>_<language>_<style>`, e.g. `shubh_enhi_ads`, `simran_en_customer`, `kavya_hi_conversational`, `ishita_hi_devotional`).
  - `bulbul:v3` (classic flat speaker list: `shubh`, `priya`, `rahul`, `simran`, etc.).
  - **Important:** classic bare v3 speaker names are **rejected** by `bulbul:v4-flash` with HTTP `400`. `select_voice()` catches this locally before making a network call.
- **Limits & params:** `text` 1–2,500 chars (code splits longer strings at ≤2,400 chars and concatenates WAV frames), 11 BCP-47 languages (`od-IN` for Odia; `or`/`or-IN` aliased), `pace` 0.5–2.0, `temperature` 0.01–1.0, `speech_sample_rate` in `{8000, 16000, 22050, 24000, 32000, 44100, 48000}`, `output_audio_codec` (`wav` default), `enable_preprocessing` (`true` default).
- **Response:** `{"request_id": "...", "audios": ["<base64>", ...]}`
- **Default voice mapping (configured in `config.yaml` under `sarvam.tts.speaker_voices`):**
  - Speaker `'0'` (male/host): `shubh_enhi_ads`
  - Speaker `'1'` (female): `simran_en_customer`
  - Speaker `'2'` (conversational female): `kavya_hi_conversational`
  - Speaker `'3'`: `ishita_hi_devotional`
  - Kept consistent across all target languages (`ta-IN`, `te-IN`, `bn-IN`, `mr-IN`, `kn-IN`, `en-IN`). **Pick final voices by ear once live key is available.**
- **Source:** https://docs.sarvam.ai/api-reference-docs/text-to-speech/convert

---

## 5. Heavy Dependency / Lazy Import Findings

Checked imports across `core/`:
- `torch`, `demucs`: top-level only in `core/asr_backend/demucs_vl.py` (imported lazily in `core/_2_asr.py:33` and `core/_9_refer_audio.py:28` only when `demucs: true`).
- `torch`, `whisperx`: top-level in `core/asr_backend/whisperX_local.py` (never imported when `whisper.runtime: 'sarvam'`).
- `qwen_asr`, `torch`: lazy inside functions in `core/asr_backend/qwen_asr_local.py` and `core/asr_backend/speech_edges.py`.
- `spacy`: top-level in `core/spacy_utils/load_nlp_model.py` (needed only for `_3_1_split_nlp.py` if running full upstream pipeline).
- New Sarvam modules (`sarvam_client.py`, `sarvam_tts.py`, `sarvam_asr.py`, `translate_sarvam.py`) require **only stdlib + `requests`**, so they import and pass unit tests without `torch`, `transformers`, `qwen-asr`, `spacy`, or `librosa`.

---

## 6. How to Run End-to-End (once `SARVAM_API_KEY` & hero clip are ready)

1. Export the key server-side (never commit):
   ```bash
   export SARVAM_API_KEY="<your-key>"
   ```
2. Install non-local-ASR runtime deps needed for VideoLingo's pipeline (`pydub`, `ruamel.yaml`, `rich`, `pandas`, `openpyxl`, `requests`, `autocorrect-py`, `fastapi`, `uvicorn`, `streamlit`; skip `torch`/`transformers`/`qwen-asr`/`whisperx` when using `whisper.runtime: 'sarvam'` and `demucs: false`).
3. Put the hero clip (e.g. 45s two-speaker Hindi MP4) in `output/` and confirm `config.yaml` has:
   - `whisper.runtime: 'sarvam'`
   - `whisper.language: 'hi'`
   - `target_language: 'ta-IN'` (repeat for `te-IN`, `bn-IN`, `mr-IN`, `kn-IN`, `en-IN`)
   - `translate_provider: 'auto'`
   - `tts_method: 'sarvam'`
4. Smoke-test each backend directly and verify `.cache/sarvam/usage.jsonl` records actual INR estimates and repeat runs hit cache (`"cached": true`, `estimated_cost_inr: 0.0`):
   ```bash
   python3 -c "from core.translate_sarvam import translate_text; print(translate_text('नमस्ते भाई, आज का शो कैसा लगा?', source_language='hi', target_language='ta', mode='modern-colloquial'))"
   python3 -c "from core.tts_backend.sarvam_tts import sarvam_tts; sarvam_tts('வணக்கம் நண்பா!', 'output/smoke_ta.wav', speaker_id='0', language='ta-IN')"
   ```
5. Verify against live responses:
   - Confirm exact Batch JSON schema for `words[]` alongside `diarized_transcript.entries[]` on a real `saaras:v4` job (note: docs show both; `saaras2whisper()` handles both + legacy `timestamps`).
   - Confirm `shubh_enhi_ads` and `simran_en_customer` sound distinct and natural in `ta-IN`, `te-IN`, `bn-IN`, `mr-IN`, `kn-IN`.
   - Confirm Indus dashboard credit usage matches `UsageLogger.summarize()` estimates.

## 7. Verified vs Untested (Honest Status)

- **Verified (automated offline):**
  - Request/response schemas checked against `docs.sarvam.ai` on 2026-12-25.
  - All 25 mocked unit tests in `tests/test_sarvam_*.py` pass (`python3 -m unittest discover -s tests -p "test_sarvam*.py" -v`).
  - `py_compile` passes on all new and modified Python files; `config.yaml` parses cleanly.
- **Untested without live key / hero clip:**
  - Live HTTP calls to `api.sarvam.ai` (auth, real Batch job latency, Azure presigned PUT upload, real `saaras:v4` diarization JSON output with `words[]`, voice quality/accent in `bulbul:v4-flash`, actual Indus billing vs estimate).
  - Full VideoLingo pipeline run (`_2_asr` → `_4_2_translate` → `_8_1_audio_task` → `_10_gen_audio` → `_12_dub_to_vid`) — also requires installing lightweight pipeline deps (`ruamel.yaml`, `pydub`, `rich`, `autocorrect-py`, `spacy` or bypassing `_3_1_split_nlp`).
