"""Working end-to-end jobs for DubKaro Studio.

URL job: yt-dlp downloads the video + captions, cues are translated
(Sarvam Mayura when SARVAM_API_KEY is set, otherwise a free fallback),
voiced per cue, mixed and muxed into a dubbed MP4. Upload job: same
from an uploaded video + its .srt, or a video with embedded subtitles.
Outputs: dubbed.mp4, captions.srt, captions.vtt, source.srt.
"""
import json, os, re, subprocess, threading, time, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
JOBS = ROOT / "jobs"
_state = {}

def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=1200, **kw)

def _ts(s):
    s = s.strip().replace(",", ".")
    h, m, rest = s.split(":"); return int(h)*3600 + int(m)*60 + float(rest)

def _fmt(t, vtt=False):
    h, rem = divmod(t, 3600); m, s = divmod(rem, 60)
    sep = "." if vtt else ","
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".replace(".", sep)

def parse_srt(text):
    cues = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        for i, l in enumerate(lines):
            if "-->" in l:
                a, b = l.split("-->")
                body = " ".join(lines[i+1:]).strip()
                body = re.sub(r"<[^>]+>", "", body)
                if body: cues.append((_ts(a), _ts(b), body))
                break
    return cues

def write_subs(cues, srt_path, vtt_path):
    srt, vtt = [], ["WEBVTT\n"]
    for i, (a, b, t) in enumerate(cues, 1):
        srt.append(f"{i}\n{_fmt(a)} --> {_fmt(b)}\n{t}\n")
        vtt.append(f"{_fmt(a,True)} --> {_fmt(b,True)}\n{t}\n")
    srt_path.write_text("\n".join(srt), encoding="utf-8")
    vtt_path.write_text("\n".join(vtt), encoding="utf-8")

def translate(texts, src, tgt):
    if src.split("-")[0] == tgt.split("-")[0]:
        return list(texts)
    if os.environ.get("SARVAM_API_KEY"):
        from core.translate_sarvam import translate_lines_sarvam
        return translate_lines_sarvam(texts, source_language=src, target_language=tgt)
    import requests
    out = []
    for t in texts:
        r = requests.get("https://translate.googleapis.com/translate_a/single",
                         params={"client": "gtx", "sl": src.split("-")[0],
                                 "tl": tgt.split("-")[0], "dt": "t", "q": t}, timeout=30)
        r.raise_for_status()
        out.append("".join(seg[0] for seg in r.json()[0] if seg and seg[0]))
    return out

def voice_cues(cues, tgt, work):
    from gtts import gTTS
    lang = tgt.split("-")[0]
    parts = []
    for i, (a, b, t) in enumerate(cues):
        mp3 = work / f"cue{i}.mp3"
        gTTS(t, lang=lang).save(str(mp3))
        dur = float(_run(["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(mp3)]).stdout or 1)
        window = max(b - a, 0.5)
        tempo = min(max(dur / window, 0.7), 2.0)
        wav = work / f"cue{i}.wav"
        _run(["ffmpeg", "-y", "-v", "quiet", "-i", str(mp3),
              "-filter:a", f"atempo={tempo:.3f}", "-ar", "44100", str(wav)])
        parts.append((a, wav))
    return parts

def mix_and_mux(video, parts, out_mp4, work):
    inputs, filters = [], []
    for i, (a, wav) in enumerate(parts):
        inputs += ["-i", str(wav)]
        filters.append(f"[{i+1}:a]adelay={int(a*1000)}|{int(a*1000)}[a{i}]")
    labels = "".join(f"[a{i}]" for i in range(len(parts)))
    filters.append(f"{labels}amix=inputs={len(parts)}:normalize=0[aout]")
    cmd = ["ffmpeg", "-y", "-v", "quiet", "-i", str(video), *inputs,
           "-filter_complex", ";".join(filters), "-map", "0:v", "-map", "[aout]",
           "-c:v", "copy", "-c:a", "aac", "-shortest", str(out_mp4)]
    r = _run(cmd)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg mux failed: " + r.stderr[-400:])

def _job(job_id, fn):
    st = _state[job_id]
    try:
        fn(st)
        st.update(state="done", progress=1.0, step="Done")
    except Exception as e:
        st.update(state="error", error=str(e)[:500])

def start_url_job(url, src, tgt):
    job_id = uuid.uuid4().hex[:12]
    work = JOBS / job_id; work.mkdir(parents=True, exist_ok=True)
    _state[job_id] = {"state": "running", "progress": 0.05, "step": "Downloading video + captions", "files": []}
    def fn(st):
        import sys
        ytdlp = [sys.executable, "-m", "yt_dlp", "--no-check-certificates"]
        r = _run(ytdlp + ["-f", "mp4[height<=720]/best[height<=720]/best",
                          "--write-subs", "--write-auto-subs",
                          "--sub-langs", f"{src.split('-')[0]}.*,en.*",
                          "--convert-subs", "srt", "--no-playlist",
                          "-o", str(work / "video.%(ext)s"), url])
        videos = [p for p in work.glob("video.*") if p.suffix != ".srt"]
        srts = sorted(work.glob("video*.srt"))
        if not videos:
            raise RuntimeError("Could not download that video. " + r.stderr[-300:])
        if not srts:
            raise RuntimeError("That video has no captions to dub from. Try one with subtitles, or upload a video + .srt.")
        video = videos[0]
        cues = parse_srt(srts[0].read_text(encoding="utf-8", errors="ignore"))[:120]
        st.update(progress=0.35, step=f"Translating {len(cues)} cues")
        translated = translate([c[2] for c in cues], src, tgt)
        tcues = [(a, b, t) for (a, b, _), t in zip(cues, translated)]
        write_subs(cues, work / "source.srt", work / "source.vtt")
        write_subs(tcues, work / "captions.srt", work / "captions.vtt")
        st.update(progress=0.55, step="Voicing cues")
        parts = voice_cues(tcues, tgt, work)
        st.update(progress=0.85, step="Muxing dubbed video")
        mix_and_mux(video, parts, work / "dubbed.mp4", work)
        st["files"] = ["dubbed.mp4", "captions.srt", "captions.vtt", "source.srt"]
    threading.Thread(target=_job, args=(job_id, fn), daemon=True).start()
    return job_id

def status(job_id):
    return _state.get(job_id, {"state": "unknown"})

def job_file(job_id, name):
    p = (JOBS / job_id / name).resolve()
    return p if p.parent == (JOBS / job_id).resolve() and p.is_file() else None

def start_upload_job(video_path, srt_path, src, tgt):
    job_id = uuid.uuid4().hex[:12]
    work = JOBS / job_id; work.mkdir(parents=True, exist_ok=True)
    _state[job_id] = {"state": "running", "progress": 0.1, "step": "Reading captions", "files": []}
    def fn(st):
        video = Path(video_path)
        if srt_path:
            cues = parse_srt(Path(srt_path).read_text(encoding="utf-8", errors="ignore"))
        else:
            out = work / "embedded.srt"
            _run(["ffmpeg", "-y", "-v", "quiet", "-i", str(video), "-map", "0:s:0", str(out)])
            cues = parse_srt(out.read_text(encoding="utf-8", errors="ignore")) if out.exists() else []
        if not cues:
            raise RuntimeError("No captions found. Upload the video together with its .srt file, or use a video with embedded subtitles.")
        cues = cues[:120]
        st.update(progress=0.35, step=f"Translating {len(cues)} cues")
        translated = translate([c[2] for c in cues], src, tgt)
        tcues = [(a, b, t) for (a, b, _), t in zip(cues, translated)]
        write_subs(cues, work / "source.srt", work / "source.vtt")
        write_subs(tcues, work / "captions.srt", work / "captions.vtt")
        st.update(progress=0.55, step="Voicing cues")
        parts = voice_cues(tcues, tgt, work)
        st.update(progress=0.85, step="Muxing dubbed video")
        mix_and_mux(video, parts, work / "dubbed.mp4", work)
        st["files"] = ["dubbed.mp4", "captions.srt", "captions.vtt", "source.srt"]
    threading.Thread(target=_job, args=(job_id, fn), daemon=True).start()
    return job_id
