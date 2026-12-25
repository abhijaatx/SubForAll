# DubKaro

**Upload once. Speak Bharat.**

DubKaro turns one video into many Indian-language versions — translated
captions and multi-speaker dubbing — powered by [Sarvam AI](https://www.sarvam.ai).
Built for the Sarvam Year-End Hackathon, 25–30 December 2026.

The demo is the product: one stage, one video, and language pills that switch
the dubbed audio and captions **mid-playback** — no restart, no spinner.
हिन्दी · தமிழ் · తెలుగు · বাংলা · मराठी · ಕನ್ನಡ · മലയാളം · ગુજરાતી · ਪੰਜਾਬੀ · اردو · English — 10 Indian languages plus English.

## What it does

- **Diarized transcription** — Saaras v4 Batch speech-to-text with speaker
  labels and word timestamps, so each speaker keeps their own voice.
- **Indic translation** — Mayura (formal / modern-colloquial / classic-colloquial
  / code-mixed) with Sarvam Translate for languages beyond Mayura's set.
- **Per-speaker dubbing** — Bulbul voices mapped per diarized speaker and kept
  consistent across every target language.
- **Demo stage** — a single-screen, offline-first player designed to Apple
  Human Interface Guidelines: clarity, deference to content, 44pt targets,
  AA contrast, keyboard control, reduced-motion support. Seeded assets are
  pre-rendered and cached, so the demo runs in airplane mode.
- **Cost guard** — every Sarvam call is hash-cached, client-side throttled,
  and logged with an estimated INR cost, protecting free credits.

## Run the demo

```bash
python3 dubkaro_stage/serve.py --port 8080
# open http://localhost:8080
```

Press play, then tap a language pill mid-sentence. The video never restarts;
the voice and captions change under it.

## DubKaro Studio — the full app

The website's **Studio** page is the complete application, not just a demo:
upload a video/audio/SRT or paste a URL, choose source and target languages,
run transcribe / subtitles / dubbing / everything, watch live progress,
resume checkpoints, stop, archive, and download every output.

```bash
export SARVAM_API_KEY=...   # server-side only
uvicorn webapp.server:app --host 0.0.0.0 --port 8000
# website: http://localhost:8000   studio: http://localhost:8000/studio
```

GitHub Pages serves the static website + studio UI in demo mode; processing
your own videos needs this backend running (locally or any host) with the
Sarvam key in its environment. The studio page can point at a backend URL.

## Run the pipeline (seeded, offline)

```bash
python3 scripts/run_dubkaro_seeded.py
```

This drives the real Sarvam backend modules end to end against a mocked
Sarvam fixture — diarized ASR → translation → per-speaker TTS → subtitles
(SRT/VTT) → dubbed MP4s → regenerated stage assets and manifest — with zero
live API calls. It is how the seeded demo assets are produced and verified.

## Run it live with Sarvam

```bash
export SARVAM_API_KEY=...   # server-side only, never commit this
python3 scripts/run_dubkaro_seeded.py --live
```

The key is read strictly from the environment and sent as the
`api-subscription-key` header. Swap the seeded clip for a real hero clip in
`dubkaro_stage/manifest.json`; everything else stays the same.

## Tests

```bash
python3 -m unittest tests.test_sarvam_client tests.test_sarvam_tts \
  tests.test_sarvam_asr tests.test_sarvam_translate tests.test_dubkaro_pipeline
```

27 tests covering the Sarvam client (cache, throttle, cost log), Bulbul TTS,
Saaras Batch ASR, Mayura translation, and the full seeded pipeline
(durations, subtitle formats, speaker→voice consistency, cache reuse).

## Layout

| Path | What |
| --- | --- |
| `dubkaro_stage/` | Demo stage UI (static HTML/CSS/JS, offline) |
| `core/asr_backend/sarvam_asr.py` | Saaras v4 Batch ASR with diarization |
| `core/translate_sarvam.py` | Mayura / Sarvam Translate |
| `core/tts_backend/sarvam_tts.py` | Bulbul per-speaker TTS |
| `core/utils/sarvam_client.py` | Shared client: auth, cache, throttle, cost log |
| `scripts/run_dubkaro_seeded.py` | End-to-end seeded pipeline runner |
| `fixtures/` | Mocked Sarvam responses for offline runs |
| `SPIKE_NOTES.md` | Verified Sarvam API contracts and live-run steps |

## Sarvam products used

Seven Sarvam products: Saaras v4 (diarized STT) · Mayura (translation) ·
Sarvam Translate (beyond Mayura's set) · Bulbul (per-speaker TTS) ·
Transliteration (Roman-script captions) · Language Identification
(source-language detection) · Sarvam-105B (per-language titles).

## Status

Seeded demo is complete and verified offline. Live Sarvam calls await an API
key and a publishable hero clip; placeholder media is clearly marked in the
stage manifest until then.

## Credits

DubKaro is built on [VideoLingo](https://github.com/Huanshere/VideoLingo)
by Huanshere, used under the Apache License 2.0 (see `LICENSE`). The Sarvam
backends, seeded pipeline, and demo stage are DubKaro's additions.
Stage design follows Apple's Human Interface Guidelines, via the open-source
HIG agent skills by justinwetch, axiaoge2, CarlosZiegler, and
NutshellEngineering.
