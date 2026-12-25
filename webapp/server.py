"""DubKaro web app: full website + studio UI over the pipeline API.

Run:  uvicorn webapp.server:app --host 0.0.0.0 --port 8000
Then open http://localhost:8000  (website) and /studio (full app).

The studio exposes everything the pipeline provides: upload a video/audio/SRT
or paste a URL, pick source/target languages, run transcribe / subtitles /
dubbing / all, watch live status, pause-resume checkpoints, stop, archive,
and download every output file. Sarvam calls need SARVAM_API_KEY in the
server environment; without it the seeded demo on the website still works.
"""
import os
import shutil
from pathlib import Path

from fastapi import File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import api as pipeline_api

ROOT = Path(__file__).resolve().parent.parent
app = pipeline_api.app
app.title = "DubKaro"
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

LANGUAGES = [
    ("hi-IN", "हिन्दी Hindi"), ("ta-IN", "தமிழ் Tamil"), ("te-IN", "తెలుగు Telugu"),
    ("bn-IN", "বাংলা Bengali"), ("mr-IN", "मराठी Marathi"), ("kn-IN", "ಕನ್ನಡ Kannada"),
    ("ml-IN", "മലയാളം Malayalam"), ("gu-IN", "ગુજરાતી Gujarati"),
    ("pa-IN", "ਪੰਜਾਬੀ Punjabi"), ("ur-IN", "اردو Urdu"), ("en-IN", "English"),
    ("od-IN", "ଓଡ଼ିଆ Odia"), ("as-IN", "অসমীয়া Assamese"),
]


@app.get("/api/health")
def health():
    return {"ok": True, "sarvam_key_configured": bool(os.environ.get("SARVAM_API_KEY"))}


@app.get("/api/languages")
def languages():
    return [{"code": c, "label": l} for c, l in LANGUAGES]


@app.post("/api/upload", status_code=202)
async def upload(file: UploadFile = File(...), existing: str = "replace"):
    uploads = ROOT / "uploads"
    uploads.mkdir(exist_ok=True)
    dest = uploads / Path(file.filename or "input.mp4").name
    with dest.open("wb") as fh:
        shutil.copyfileobj(file.file, fh)
    return pipeline_api.set_input(pipeline_api.InputRequest(source=str(dest), existing=existing))


@app.get("/studio")
def studio():
    return FileResponse(ROOT / "website" / "studio.html")


app.mount("/", StaticFiles(directory=ROOT / "website", html=True), name="website")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
