
import os
import re
import shutil
import tempfile
import subprocess
import zipfile
import logging
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
import imageio_ffmpeg

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("shorts-maker")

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
    workdir = tempfile.mkdtemp(prefix="shorts_")

    try:
        if clip_seconds < 10 or clip_seconds > 180:
            raise HTTPException(
                status_code=400,
                detail="Clip length must be between 10 and 180 seconds"
            )

        if not video.filename:
            raise HTTPException(
                status_code=400,
                detail="Video filename missing"
            )

        suffix = Path(video.filename).suffix or ".mp4"
        input_path = os.path.join(workdir, "input" + suffix)
        output_dir = os.path.join(workdir, "shorts")
        os.makedirs(output_dir)

        logger.info("Video upload started: %s", video.filename)

        with open(input_path, "wb") as f:
            while True:
                chunk = await video.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)

        if os.path.getsize(input_path) == 0:
            raise HTTPException(
                status_code=400,
                detail="Uploaded video is empty"
            )

        logger.info("Checking video duration")

        probe = subprocess.run(
            [FFMPEG, "-hide_banner", "-i", input_path],
            capture_output=True,
            text=True,
            timeout=60
        )

        output = (probe.stderr or "") + (probe.stdout or "")

        match = re.search(
            r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
            output
        )

        if not match:
            raise HTTPException(
                status_code=400,
                detail="Video format could not be read. Please try an MP4 video."
            )

        hours, minutes, seconds = match.groups()
        duration = (
            int(hours) * 3600
            + int(minutes) * 60
            + float(seconds)
        )

        if duration <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid video duration"
            )

        logger.info("Video duration: %.2f seconds", duration)

        clips = []
        start = 0
        index = 1

        while start < duration:
            length = min(clip_seconds, duration - start)

            output_path = os.path.join(
                output_dir,
                f"short_{index}.mp4"
            )

            logger.info("Creating clip %s", index)

            result = subprocess.run(
                [
                    FFMPEG,
                    "-hide_banner",
                    "-loglevel", "error",
                    "-y",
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

            if (
                result.returncode != 0
                or not os.path.exists(output_path)
                or os.path.getsize(output_path) == 0
            ):
                logger.error("FFmpeg error: %s", result.stderr[-2000:])
                raise HTTPException(
                    status_code=500,
                    detail="Video clip could not be created. Try a smaller MP4 video."
                )

            clips.append(output_path)
            start += clip_seconds
            index += 1

        archive = os.path.join(workdir, "shorts.zip")

        with zipfile.ZipFile(
            archive,
            "w",
            zipfile.ZIP_STORED
        ) as zipf:
            for clip in clips:
                zipf.write(
                    clip,
                    arcname=os.path.basename(clip)
                )

        logger.info("ZIP created successfully")

        return FileResponse(
            archive,
            media_type="application/zip",
            filename="shorts.zip",
            background=BackgroundTask(
                shutil.rmtree,
                workdir,
                ignore_errors=True
            )
        )

    except HTTPException:
        shutil.rmtree(workdir, ignore_errors=True)
        raise

    except subprocess.TimeoutExpired:
        logger.exception("FFmpeg timed out")
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(
            status_code=408,
            detail="Video processing took too long. Try a shorter video."
        )

    except Exception:
        logger.exception("Video processing failed")
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(
            status_code=500,
            detail="Server processing error. Please try another video."
        )

    finally:
        await video.close()
            
