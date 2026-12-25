"""End-to-end offline tests for scripts/run_dubkaro_seeded.py."""

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from scripts import run_dubkaro_seeded as pipe

REPO_ROOT = Path(__file__).resolve().parent.parent
STAGE_DIR = REPO_ROOT / "dubkaro_stage"


def _ffprobe_duration(path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(proc.stdout.strip())


def _parse_srt_blocks(srt_text: str) -> list[dict]:
    blocks = []
    time_re = re.compile(r"^\d{2}:\d{2}:\d{2},\d{3} --> \d{2}:\d{2}:\d{2},\d{3}$")
    for raw in srt_text.strip().split("\n\n"):
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(lines) >= 3 and lines[0].isdigit() and time_re.match(lines[1]):
            blocks.append({"index": int(lines[0]), "timing": lines[1], "text": " ".join(lines[2:])})
    return blocks


class DubKaroSeededPipelineTests(unittest.TestCase):
    def test_end_to_end_pipeline_outputs_durations_and_cache_reuse(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            out_dir = tmp_root / "out"
            stage_dir = tmp_root / "stage"
            cache_dir = tmp_root / "cache"

            # Run 1: cold cache
            report1 = pipe.run_pipeline(
                output_dir=out_dir,
                stage_dir=stage_dir,
                cache_dir=cache_dir,
                fresh_cache=True,
                mux_videos=True,
            )
            self.assertEqual(report1["mode"], "seeded-mock")
            self.assertEqual(report1["languages"], ["hi", "ta", "te", "bn", "mr", "en"])
            self.assertGreater(report1["mockHttpCalls"], 0)
            self.assertEqual(report1["usageSummary"]["cacheHits"], 0)

            # Verify ASR outputs & speaker diarization
            asr_data = json.loads((out_dir / "asr_whisper.json").read_text(encoding="utf-8"))
            self.assertEqual(asr_data["language"], "hi")
            self.assertEqual(len(asr_data["segments"]), 4)
            self.assertEqual([s["speaker_id"] for s in asr_data["segments"]], ["0", "1", "0", "1"])
            chunks_df = pd.read_excel(out_dir / "cleaned_chunks.xlsx")
            self.assertIn("speaker_id", chunks_df.columns)
            self.assertGreater(len(chunks_df), 40)

            # Verify stage manifest & exact durations
            manifest = json.loads((stage_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["placeholder"])
            src_dur = manifest["duration"]
            self.assertAlmostEqual(src_dur, 24.0, delta=0.1)

            expected_voices = None
            for lang in manifest["languages"]:
                lid = lang["id"]
                mp3 = stage_dir / lang["audioSrc"]
                cap = stage_dir / lang["captionsSrc"]
                srt = out_dir / "subtitles" / f"{lid}.srt"
                vtt = out_dir / "subtitles" / f"{lid}.vtt"
                mux = out_dir / "video" / f"{lid}_dub.mp4"

                for path in (mp3, cap, srt, vtt, mux):
                    self.assertTrue(path.is_file(), f"Missing output: {path}")

                # Audio & muxed video match source duration within MP3/AAC frame rounding
                self.assertAlmostEqual(_ffprobe_duration(mp3), src_dur, delta=0.12)
                self.assertAlmostEqual(_ffprobe_duration(mux), src_dur, delta=0.15)

                # SRT & VTT parse cleanly with 4 cues
                srt_blocks = _parse_srt_blocks(srt.read_text(encoding="utf-8"))
                self.assertEqual(len(srt_blocks), 4)
                vtt_text = vtt.read_text(encoding="utf-8")
                self.assertTrue(vtt_text.startswith("WEBVTT"))

                # Captions carry speaker labels + proportional/Saaras word timings
                cap_json = json.loads(cap.read_text(encoding="utf-8"))
                self.assertEqual(len(cap_json["cues"]), 4)
                for cue in cap_json["cues"]:
                    self.assertIn("speaker", cue)
                    self.assertIn("speakerId", cue)
                    self.assertGreater(len(cue["words"]), 0)

                # Speaker -> Bulbul voice mapping stays consistent across all 6 languages
                if expected_voices is None:
                    expected_voices = cap_json["voices"]
                    self.assertEqual(expected_voices["S1"], "shubh_enhi_ads")
                    self.assertEqual(expected_voices["S2"], "simran_en_customer")
                else:
                    self.assertEqual(cap_json["voices"], expected_voices)

            # Verify usage.jsonl summary matches manifest totals
            usage_lines = (out_dir / "usage.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(usage_lines), report1["usageSummary"]["calls"])
            # 1 STT + 5 translate batches + 24 TTS cues (6 langs * 4 cues) = 30 calls
            self.assertEqual(len(usage_lines), 30)
            self.assertAlmostEqual(
                manifest["usageSummary"]["totalInr"],
                report1["usageSummary"]["totalInr"],
                places=6,
            )

            # Run 2: warm cache -> zero HTTP calls
            report2 = pipe.run_pipeline(
                output_dir=out_dir,
                stage_dir=stage_dir,
                cache_dir=cache_dir,
                fresh_cache=False,
                mux_videos=False,
            )
            self.assertEqual(report2["mockHttpCalls"], 0)
            # 30 new cache-hit entries logged on top of 30 original entries
            self.assertEqual(report2["usageSummary"]["cacheHits"], 30)
            self.assertAlmostEqual(
                report2["usageSummary"]["totalInr"],
                report1["usageSummary"]["totalInr"],
                places=6,
            )

    def test_committed_stage_manifest_matches_media(self):
        manifest_path = STAGE_DIR / "manifest.json"
        if not manifest_path.is_file():
            self.skipTest("Stage manifest not generated yet")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["languages"]), 6)
        self.assertTrue((STAGE_DIR / manifest["videoSrc"]).is_file())
        self.assertTrue((STAGE_DIR / manifest["posterSrc"]).is_file())
        self.assertTrue((STAGE_DIR / manifest["usageSummarySrc"]).is_file())
        src_dur = _ffprobe_duration(STAGE_DIR / manifest["videoSrc"])
        for lang in manifest["languages"]:
            mp3_dur = _ffprobe_duration(STAGE_DIR / lang["audioSrc"])
            self.assertAlmostEqual(mp3_dur, src_dur, delta=0.12)
            self.assertTrue((STAGE_DIR / lang["captionsSrc"]).is_file())


if __name__ == "__main__":
    unittest.main()
