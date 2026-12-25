# DubKaro Demo Stage

A self-contained, offline-first, single-screen demo stage for switching dubbed audio and speaker-aware captions mid-playback without restarting the video, without spinners, and without layout shift.

Built with plain HTML, CSS, and JavaScript — no build step, no external CDNs, no API keys, and zero live Sarvam API calls.

## Run locally

Recommended (adds HTTP `206 Partial Content` byte-range support for smooth `<video>` scrubbing):

```bash
python3 dubkaro_stage/serve.py --port 8080
```

Then open `http://127.0.0.1:8080/`.

Standard library fallback (works cleanly with the Web Audio preloaded switcher too):

```bash
cd dubkaro_stage && python3 -m http.server 8080
```

## Keyboard controls

- `Space`: Play / Pause (outside focused buttons)
- `ArrowLeft` / `ArrowRight`: Seek ±2 seconds (or cycle languages when focus is inside the language pill group)
- `Home` / `End`: Jump to first / last language when focus is inside the language pill group
- `1`–`6`: Switch directly to Hindi, Tamil, Telugu, Bengali, Marathi, or English
- `C`: Show / hide captions

## Placeholder assets & swapping in the real hero clip

All currently bundled media under `assets/` are **offline placeholders** generated locally with `ffmpeg`:

- `assets/placeholder_hero.mp4` — 24s, 1280×720, 24fps dark test slate with live timecode and speaker turn indicators (muted H.264, `faststart`).
- `assets/placeholder_poster.jpg` — opening paused frame extracted from the placeholder video.
- `assets/audio/{hi,ta,te,bn,mr,en}.mp3` — distinct two-voice rhythmic tone beds per language (`hi` C4/E4, `ta` D4/F#4, `te` E4/G#4, `bn` F4/A4, `mr` G4/B4, `en` A4/C#5) so switching mid-playback is unmistakably audible.
- `assets/captions/{hi,ta,te,bn,mr,en}.json` — speaker-aware sample cues in each native script.

To regenerate the placeholders:

```bash
python3 dubkaro_stage/scripts/generate_placeholders.py
```

### Swapping to real Sarvam outputs (manifest-only change)

Edit `manifest.json` without touching `index.html`, `styles.css`, or `app.js`:

1. Set `"placeholder": false`.
2. Update `"duration"`, `"videoSrc"`, and `"posterSrc"` to your real 16:9 hero clip (muted H.264 MP4 with `+faststart` recommended).
3. Update `"speakers"` with your diarized speaker IDs (e.g. `S1`, `S2`) and display labels.
4. For each entry in `"languages"`, point `"audioSrc"` to the dubbed track (MP3/WAV/M4A) and `"captionsSrc"` to its caption JSON:

```json
{
  "cues": [
    { "start": 0.4, "end": 5.6, "speakerId": "S1", "speaker": "Aarav", "text": "..." }
  ]
}
```

5. Update `"estimatedCostInr"` and `"costNote"` from your cached `.cache/sarvam/usage.jsonl` totals.

Setting `"placeholder": false` automatically removes `"Placeholder media"` from the quiet readout line.

## Credits

- **VideoLingo upstream:** [Huanshere/VideoLingo](https://github.com/Huanshere/VideoLingo) (Apache-2.0, preserved under `../LICENSE`).
- **Design guidance applied from Apple Human Interface Guidelines skills:**
  - `HIGAgentSkills` (justinwetch, MIT) — design principles, layout, typography, color, dark mode, materials, motion, accessibility, buttons, segmented controls, feedback, playing video/audio, focus & selection.
  - `Apple-Hig-Designer` (axiaoge2, MIT) — dark mode palette tokens, 8pt spacing grid, capsule/stage radii, 44px touch target tokens, easing curves, reduced-motion defaults.
  - `apple-hig-skills` (CarlosZiegler, MIT) — media playback state mapping and audio transition guidance.
  - `apple-design-skill` (NutshellEngineering, Apache-2.0) — preloading patterns (`loading.md`) and slider direction/feedback guidance (`sliders.md`).
