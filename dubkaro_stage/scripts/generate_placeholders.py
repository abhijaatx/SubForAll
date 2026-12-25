#!/usr/bin/env python3
"""Generate clearly-marked offline placeholder media for DubKaro demo stage.

Produces:
  - assets/placeholder_hero.mp4   (16:9, 1280x720, 24s, muted H.264 + faststart)
  - assets/placeholder_poster.jpg (opening paused frame)
  - assets/audio/<lang>.mp3       (distinct pleasant two-voice tone per language)
  - assets/captions/<lang>.json   (speaker-aware sample cues in native scripts)

Swapping in the real hero clip + Sarvam outputs is a manifest.json-only edit.
"""

from __future__ import annotations

import json
import math
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
AUDIO_DIR = ASSETS / "audio"
CAPTIONS_DIR = ASSETS / "captions"

DURATION = 24.0
FPS = 24
SAMPLE_RATE = 44100

FONT_REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_MONO = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"

# Four two-speaker turns (24s total) mimicking a light street-tea banter clip.
TURNS = [
    (0.4, 5.6, "S1", "Aarav"),
    (6.0, 11.4, "S2", "Meera"),
    (11.8, 17.6, "S1", "Aarav"),
    (18.0, 23.4, "S2", "Meera"),
]

# Pleasant, clearly distinct pitch pairs (Speaker 1, Speaker 2) in Hz per track.
LANGUAGES = [
    {
        "id": "hi",
        "code": "hi-IN",
        "label": "हिन्दी",
        "englishName": "Hindi",
        "role": "original",
        "original": True,
        "estimatedCostInr": 0.00,
        "costNote": "Original audio",
        "freqs": (261.63, 329.63),  # C4 / E4
        "cues": [
            "अरे मीरा, यहाँ की चाय के बिना तो सुबह शुरू ही नहीं होती!",
            "बिलकुल सही, पर आज भैया ने अदरक कम डाला या मेरा ध्यान कहीं और है?",
            "ध्यान तुम्हारा फोन पर था — असली काम तो मैंने पूरा कर दिया!",
            "अच्छा जी? फिर आज की चाय मेरी तरफ़ से पक्की!",
        ],
    },
    {
        "id": "ta",
        "code": "ta-IN",
        "label": "தமிழ்",
        "englishName": "Tamil",
        "role": "dubbed",
        "original": False,
        "estimatedCostInr": 0.42,
        "costNote": "Est. ₹0.42",
        "freqs": (293.66, 369.99),  # D4 / F#4
        "cues": [
            "அரே மீரா, இந்த டீ இல்லாம காலை நேரமே தொடங்காது!",
            "சரிதான், ஆனா இன்னைக்கு இஞ்சி கம்மியா இல்ல என் கவனம் வேற எங்கேயோ இருக்கா?",
            "உன் கவனம் போன்ல இருந்தது — முக்கிய வேலையை நான் முடிச்சுட்டேன்!",
            "அப்படியா? அப்போ இன்னைக்கு டீ என் செலவுல!",
        ],
    },
    {
        "id": "te",
        "code": "te-IN",
        "label": "తెలుగు",
        "englishName": "Telugu",
        "role": "dubbed",
        "original": False,
        "estimatedCostInr": 0.42,
        "costNote": "Est. ₹0.42",
        "freqs": (329.63, 415.30),  # E4 / G#4
        "cues": [
            "అరే మీరా, ఈ ఛాయ్ లేకుండా ఉదయం మొదలవ్వదే!",
            "నిజమే, కానీ ఈరోజు అల్లం తక్కువైందా లేక నా ధ్యాస వేరే చోట ఉందా?",
            "నీ ధ్యాస ఫోన్‌లో ఉంది — అసలు పని నేనే పూర్తి చేశాను!",
            "అలాగా? అయితే ఈరోజు ఛాయ్ నా తరఫున ఫిక్స్!",
        ],
    },
    {
        "id": "bn",
        "code": "bn-IN",
        "label": "বাংলা",
        "englishName": "Bengali",
        "role": "dubbed",
        "original": False,
        "estimatedCostInr": 0.42,
        "costNote": "Est. ₹0.42",
        "freqs": (349.23, 440.00),  # F4 / A4
        "cues": [
            "আরে মীরা, এখানকার চা ছাড়া তো সকালটাই শুরু হয় না!",
            "একদম ঠিক, কিন্তু আজ আদা কম পড়েছে নাকি আমার মন অন্য কোথাও?",
            "তোমার মন ছিল ফোনে — আসল কাজটা তো আমিই সেরে ফেললাম!",
            "তাই নাকি? তাহলে আজকের চা আমার তরফ থেকে পাকা!",
        ],
    },
    {
        "id": "mr",
        "code": "mr-IN",
        "label": "मराठी",
        "englishName": "Marathi",
        "role": "dubbed",
        "original": False,
        "estimatedCostInr": 0.42,
        "costNote": "Est. ₹0.42",
        "freqs": (392.00, 493.88),  # G4 / B4
        "cues": [
            "अरे मीरा, इथल्या चहाशिवाय तर सकाळ सुरूच होत नाही!",
            "अगदी खरं, पण आज आलं कमी पडलंय की माझं लक्ष कुठेतरी दुसरंच आहे?",
            "तुझं लक्ष फोनवर होतं — खरं काम तर मीच पूर्ण केलं!",
            "खरंच? मग आजचा चहा माझ्याकडून नक्की!",
        ],
    },
    {
        "id": "en",
        "code": "en-IN",
        "label": "English",
        "englishName": "English",
        "role": "dubbed",
        "original": False,
        "estimatedCostInr": 0.38,
        "costNote": "Est. ₹0.38",
        "freqs": (440.00, 554.37),  # A4 / C#5
        "cues": [
            "Honestly Meera, the morning doesn’t even start without this chai!",
            "True — though did he skip the ginger today, or am I just distracted?",
            "You were staring at your phone — I already finished the real work!",
            "Oh really? Then today’s chai is officially on me!",
        ],
    },
]


def run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True)


def generate_video() -> None:
    out_video = ASSETS / "placeholder_hero.mp4"
    out_poster = ASSETS / "placeholder_poster.jpg"

    # Tasteful dark cinema slate with live timecode, sweeping motion bar, and speaker indicators.
    base_vf = ",".join([
        # Outer frame and subtle crosshairs
        "drawbox=x=64:y=56:w=1152:h=608:color=0x1C2029@0.95:t=2",
        "drawbox=x=0:y=359:w=iw:h=2:color=0xFFFFFF@0.04:t=fill",
        "drawbox=x=639:y=0:w=2:h=ih:color=0xFFFFFF@0.04:t=fill",
        # Static rails for top sweep and center motion rail
        "drawbox=x=64:y=56:w=1152:h=4:color=0xFFFFFF@0.10:t=fill",
        "drawbox=x=240:y=424:w=800:h=2:color=0xFFFFFF@0.14:t=fill",
        # Two subtle speaker indicator cards flipping with turn timings
        "drawbox=x=420:y=248:w=192:h=96:color=0x1A2230@0.96:t=fill",
        "drawbox=x=668:y=248:w=192:h=96:color=0x1E1D17@0.96:t=fill",
        "drawbox=x=420:y=248:w=192:h=96:color=0x5CB8FF@0.95:t=3:enable='between(t,0.4,5.6)+between(t,11.8,17.6)'",
        "drawbox=x=668:y=248:w=192:h=96:color=0xFFD60A@0.95:t=3:enable='between(t,6.0,11.4)+between(t,18.0,23.4)'",
        # Subtle placeholder header watermark
        f"drawtext=fontfile={FONT_REGULAR}:text='PLACEHOLDER CLIP  ·  16\\:9 DEMO STAGE':fontsize=18:fontcolor=0xEBEBF5@0.54:x=(w-text_w)/2:y=96",
        # Speaker labels inside boxes
        f"drawtext=fontfile={FONT_REGULAR}:text='Speaker 1':fontsize=16:fontcolor=0x5CB8FF@0.94:x=420+(192-text_w)/2:y=276",
        f"drawtext=fontfile={FONT_REGULAR}:text='Aarav':fontsize=24:fontcolor=0xFFFFFF@0.95:x=420+(192-text_w)/2:y=302",
        f"drawtext=fontfile={FONT_REGULAR}:text='Speaker 2':fontsize=16:fontcolor=0xFFD60A@0.94:x=668+(192-text_w)/2:y=276",
        f"drawtext=fontfile={FONT_REGULAR}:text='Meera':fontsize=24:fontcolor=0xFFFFFF@0.95:x=668+(192-text_w)/2:y=302",
        # Large tabular timecode proving video clock continuity across switches
        f"drawtext=fontfile={FONT_MONO}:text='%{{pts\\:hms}}':fontsize=46:fontcolor=0xFFFFFF@0.94:x=(w-text_w)/2:y=158",
        # Subtle manifest swap note kept high so captions below never collide
        f"drawtext=fontfile={FONT_REGULAR}:text='Swap real hero video & Sarvam tracks via manifest.json':fontsize=15:fontcolor=0xEBEBF5@0.42:x=(w-text_w)/2:y=462",
    ])

    filter_complex = (
        f"[0:v]{base_vf}[bg];"
        f"[bg][1:v]overlay=x='240+(784*(t/{DURATION}))':y=417:shortest=1[v1];"
        f"[v1][2:v]overlay=x='64+min(1088,1088*(t/{DURATION}))':y=55:shortest=1[outv]"
    )

    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=0x0E1015:s=1280x720:r={FPS}:d={DURATION}",
        "-f", "lavfi", "-i", f"color=c=0x5CB8FF:s=16x16:r={FPS}:d={DURATION}",
        "-f", "lavfi", "-i", f"color=c=0x0A84FF:s=64x6:r={FPS}:d={DURATION}",
        "-filter_complex", filter_complex,
        "-map", "[outv]",
        "-c:v", "libx264",
        "-preset", "medium",
        "-crf", "24",
        "-pix_fmt", "yuv420p",
        "-g", "24",
        "-keyint_min", "24",
        "-movflags", "+faststart",
        "-an",
        str(out_video),
    ])

    # Extract clean opening poster frame at 1.2s (Speaker 1 active).
    run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-ss", "1.2",
        "-i", str(out_video),
        "-frames:v", "1",
        "-q:v", "3",
        str(out_poster),
    ])


def write_tone_wav(wav_path: Path, freq_s1: float, freq_s2: float) -> None:
    """Synthesize a soft, unmistakable two-voice rhythmic tone bed for testing sync."""
    total_samples = int(DURATION * SAMPLE_RATE)
    frames = bytearray()
    two_pi = 2.0 * math.pi

    for i in range(total_samples):
        t = i / SAMPLE_RATE
        sample = 0.0
        for idx, (start, end, spk, _name) in enumerate(TURNS):
            if start <= t <= end:
                local_t = t - start
                turn_len = end - start
                # Smooth fade in/out for each turn
                fade = min(1.0, local_t / 0.14, (turn_len - local_t) / 0.18)
                base_freq = freq_s1 if spk == "S1" else freq_s2
                # Gentle melodic syllable cadence so switching mid-turn is clearly audible
                cadence = 0.55 + 0.45 * (0.5 + 0.5 * math.sin(two_pi * (2.2 + idx * 0.2) * local_t))
                fifth = base_freq * 1.498
                wave_val = (
                    0.68 * math.sin(two_pi * base_freq * t)
                    + 0.20 * math.sin(two_pi * (base_freq * 2.0) * t)
                    + 0.12 * math.sin(two_pi * fifth * t)
                )
                sample = 0.20 * fade * cadence * wave_val
                break
        pcm = max(-32767, min(32767, int(sample * 32767)))
        frames.extend(struct.pack("<h", pcm))

    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(frames)


def generate_audio_and_captions() -> list[dict]:
    tracks_manifest = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for lang in LANGUAGES:
            wav_path = tmp_dir / f"{lang['id']}.wav"
            mp3_path = AUDIO_DIR / f"{lang['id']}.mp3"
            write_tone_wav(wav_path, lang["freqs"][0], lang["freqs"][1])
            run([
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-i", str(wav_path),
                "-c:a", "libmp3lame",
                "-b:a", "64k",
                "-ar", "44100",
                "-ac", "1",
                str(mp3_path),
            ])

            cues = []
            for (start, end, spk_id, spk_name), text in zip(TURNS, lang["cues"]):
                cues.append({
                    "start": start,
                    "end": end,
                    "speakerId": spk_id,
                    "speaker": spk_name,
                    "text": text,
                })

            cap_path = CAPTIONS_DIR / f"{lang['id']}.json"
            cap_payload = {
                "language": lang["id"],
                "languageCode": lang["code"],
                "placeholder": True,
                "cues": cues,
            }
            cap_path.write_text(
                json.dumps(cap_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            tracks_manifest.append({
                "id": lang["id"],
                "code": lang["code"],
                "label": lang["label"],
                "englishName": lang["englishName"],
                "role": lang["role"],
                "original": lang["original"],
                "audioSrc": f"assets/audio/{lang['id']}.mp3",
                "captionsSrc": f"assets/captions/{lang['id']}.json",
                "estimatedCostInr": lang["estimatedCostInr"],
                "costNote": lang["costNote"],
                "placeholder": True,
                "placeholderToneHz": list(lang["freqs"]),
            })

    return tracks_manifest


def write_manifest(tracks_manifest: list[dict]) -> None:
    manifest = {
        "schemaVersion": 1,
        "title": "DubKaro Demo Stage",
        "placeholder": True,
        "placeholderNotice": "Placeholder media generated locally with ffmpeg. Swap videoSrc, posterSrc, audioSrc, and captionsSrc to use the real hero clip and Sarvam outputs.",
        "duration": DURATION,
        "aspectRatio": "16/9",
        "defaultLanguage": "hi",
        "videoSrc": "assets/placeholder_hero.mp4",
        "posterSrc": "assets/placeholder_poster.jpg",
        "currency": "INR",
        "speakers": {
            "S1": {"label": "Aarav", "accent": "speaker-1"},
            "S2": {"label": "Meera", "accent": "speaker-2"},
        },
        "languages": tracks_manifest,
    }
    (ROOT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    CAPTIONS_DIR.mkdir(parents=True, exist_ok=True)
    generate_video()
    tracks_manifest = generate_audio_and_captions()
    write_manifest(tracks_manifest)
    print(f"Generated placeholder assets in {ASSETS}")


if __name__ == "__main__":
    main()
