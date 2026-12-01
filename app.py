import os
import re
import shutil
import tempfile
import zipfile
import subprocess

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

FFMPEG = None

def get_ffmpeg():
    global FFMPEG
    if FFMPEG is None:
        import imageio_ffmpeg
        FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
    return FFMPEG

@app.get("/")
def home():
    return {"status": "online", "message": "AI Shorts Backend Running"}

@app.post("/create-shorts")
async def create_shorts(
    video: UploadFile = File(...),
    clip_seconds: int = Form(30)
):
    if clip_seconds < 5 or clip_seconds > 180:
        raise HTTPException(status_code=400, detail="Clip duration must be 5 to 180 seconds")

    workdir = tempfile.mkdtemp(prefix="shorts_")

    try:
        input_path = os.path.join(workdir, "input_video")
        output_zip = os.path.join(workdir, "shorts.zip")

        with open(input_path, "wb") as f:
            while True:
                chunk = await video.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)

        if os.path.getsize(input_path) == 0:
            raise Exception("Uploaded video is empty")

        ffmpeg = get_ffmpeg()

        probe = subprocess.run(
            [ffmpeg, "-i", input_path],
            capture_output=True,
            text=True,
            timeout=60
        )

        info = probe.stderr
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", info)

        if not match:
            raise Exception("Video duration could not be read. Please upload an MP4 video.")

        hours, minutes, seconds = match.groups()
        duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)

        if duration <= 0:
            raise Exception("Invalid video duration")

        clip_count = 0

        with zipfile.ZipFile(output_zip, "w", zipfile.ZIP_DEFLATED) as archive:
            start = 0

            while start < duration:
                length = min(clip_seconds, duration - start)
                clip_count += 1

                output_path = os.path.join(
                    workdir, f"short_{clip_count:02d}.mp4"
                )

                result = subprocess.run(
                    [
                        ffmpeg, "-y",
                        "-ss", str(start),
                        "-i", input_path,
                        "-t", str(length),
                        "-map", "0:v:0",
                        "-map", "0:a?",
                        "-c", "copy",
                        "-avoid_negative_ts", "make_zero",
                        "-movflags", "+faststart",
                        output_path
                    ],
                    capture_output=True,
                    text=True,
                    timeout=180
                )

                if result.returncode != 0 or not os.path.exists(output_path):
                    raise Exception("Clip creation failed: " + result.stderr[-1200:])

                if os.path.getsize(output_path) == 0:
                    raise Exception("Created clip is empty")

                archive.write(output_path, arcname=f"short_{clip_count:02d}.mp4")
                start += length

        return FileResponse(
            output_zip,
            media_type="application/zip",
            filename="shorts.zip",
            background=BackgroundTask(
                shutil.rmtree, workdir, ignore_errors=True
            )
        )

    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))
        
