
import os
import json
import tempfile
import subprocess
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
import imageio_ffmpeg

app = FastAPI(title="Shorts Maker API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()


@app.get("/")
def home():
    return {
        "status": "online",
        "message": "Shorts Maker Backend is running"
    }


@app.post("/create-shorts")
async def create_shorts(
    video: UploadFile = File(...),
    clip_seconds: int = Form(30),
):
    if clip_seconds < 10 or clip_seconds > 180:
        raise HTTPException(
            status_code=400,
            detail="Clip length must be between 10 and 180 seconds"
        )

    if not video.filename:
        raise HTTPException(status_code=400, detail="Video filename missing")

    workdir = tempfile.mkdtemp()
    input_path = os.path.join(workdir, "input_video")
    output_dir = os.path.join(workdir, "shorts")
    os.makedirs(output_dir)

    try:
        with open(input_path, "wb") as f:
            while True:
                chunk = await video.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)

        probe = subprocess.run(
            [
                FFMPEG, "-i", input_path,
                "-f", "null", "-"
            ],
            capture_output=True,
            text=True
        )

        import re
        match = re.search(
            r"Duration: (\d+):(\d+):(\d+)\.(\d+)",
            probe.stderr
        )

        if not match:
            raise HTTPException(
                status_code=400,
                detail="Video could not be read"
            )

        h, m, s, cs = map(int, match.groups())
        duration = h * 3600 + m * 60 + s + cs / 100

        if duration <= 0:
            raise HTTPException(status_code=400, detail="Invalid video")

        clips = []
        start = 0
        index = 1

        while start < duration:
            length = min(clip_seconds, duration - start)
            output_path = os.path.join(
                output_dir, f"short_{index}.mp4"
            )

            result = subprocess.run(
                [
                    FFMPEG, "-y",
                    "-ss", str(start),
                    "-i", input_path,
                    "-t", str(length),
                    "-map", "0:v:0",
                    "-map", "0:a?",
                    "-c", "copy",
                    "-avoid_negative_ts", "make_zero",
                    output_path
                ],
                capture_output=True,
                text=True
            )

            if result.returncode != 0 or not os.path.exists(output_path):
                raise HTTPException(
                    status_code=500,
                    detail="Video clip could not be created"
                )

            clips.append(output_path)
            start += clip_seconds
            index += 1

        archive = os.path.join(workdir, "shorts.zip")

        import zipfile
        with zipfile.ZipFile(
            archive, "w", zipfile.ZIP_DEFLATED
        ) as zipf:
            for clip in clips:
                zipf.write(clip, arcname=os.path.basename(clip))

        return FileResponse(
            archive,
            media_type="application/zip",
            filename="shorts.zip",
            background=None
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


