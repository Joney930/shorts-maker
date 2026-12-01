
import os
import re
import json
import time
import shutil
import tempfile
import zipfile
import subprocess

from google import genai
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

def get_ffmpeg():
    import shutil as sh
    return sh.which("ffmpeg") or __import__(
        "imageio_ffmpeg"
    ).get_ffmpeg_exe()


@app.get("/")
def home():
    return {"status": "online", "message": "AI Hook Shorts with Captions"}


def run_ffmpeg(args, timeout=300):
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout
    )
    if result.returncode != 0:
        raise Exception(result.stderr[-1500:])
    return result


def get_duration(ffmpeg, path):
    result = subprocess.run(
        [ffmpeg, "-i", path],
        capture_output=True, text=True, timeout=60
    )
    match = re.search(
        r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)",
        result.stderr
    )
    if not match:
        raise Exception("Video duration could not be read.")
    h, m, s = match.groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def generate_with_retry(client, uploaded, prompt):
    models = ["gemini-3.8-flash", "gemini-3.5-flash-lite"]
    last_error = None

    for model in models:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model, contents=[uploaded, prompt]
                )
                if not response.text:
                    raise Exception("AI returned an empty response.")
                return response
            except Exception as error:
                last_error = error
                message = str(error)
                retryable = any(x in message for x in [
                    "503", "429", "500", "502", "504",
                    "UNAVAILABLE", "RESOURCE_EXHAUSTED", "INTERNAL"
                ])
                if not retryable:
                    raise
                if attempt < 2:
                    time.sleep(5 * (2 ** attempt))

    raise Exception("AI models unavailable: " + str(last_error)[:700])


def analyze_video(video_path, duration, clip_seconds):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise Exception("GEMINI_API_KEY missing in Render.")

    client = genai.Client(api_key=api_key)
    uploaded = client.files.upload(file=video_path)

    try:
        for _ in range(120):
            uploaded = client.files.get(name=uploaded.name)
            state = uploaded.state.name
            if state == "ACTIVE":
                break
            if state == "FAILED":
                raise Exception("Google video processing failed.")
            time.sleep(5)
        else:
            raise Exception("Video processing timed out.")

        prompt = f"""
Analyze the complete video, including original audio,
dialogue, jokes, reactions and visual moments.

Find up to 10 best Shorts moments.
For each short return:
- hook_start_sec: start of a gripping 4-second hook
- main_start_sec: beginning of the full story/context
- main_end_sec: end of the interesting moment
- reason: short explanation
- score: 1 to 10

Play the 4-second hook first, then the main story.
Choose funny, surprising, emotional or informative moments.
Avoid boring sections and duplicate moments.
Do not split into equal intervals.
Main moment duration must be 8 to {clip_seconds} seconds.
All timestamps must be within {duration} seconds.

Return ONLY JSON:
{{
 "clips": [
  {{
   "hook_start_sec": 25.0,
   "main_start_sec": 18.0,
   "main_end_sec": 48.0,
   "reason": "Interesting moment",
   "score": 9
  }}
 ]
}}
"""
        response = generate_with_retry(client, uploaded, prompt)
        answer = re.sub(r"```(?:json)?", "", response.text or "")
        answer = answer.replace("```", "").strip()
        match = re.search(r"\{.*\}", answer, re.DOTALL)
        if not match:
            raise Exception("AI did not return valid JSON.")

        data = json.loads(match.group(0))
        valid = []

        for clip in data.get("clips", []):
            try:
                hook = float(clip["hook_start_sec"])
                start = float(clip["main_start_sec"])
                end = float(clip["main_end_sec"])
                if (
                    hook >= 0 and hook + 4 <= duration
                    and start >= 0 and end > start
                    and end <= duration
                    and 8 <= end - start <= clip_seconds
                    and abs(hook - start) > 0.5
                ):
                    valid.append(clip)
            except (KeyError, TypeError, ValueError):
                continue

        valid.sort(
            key=lambda x: float(x.get("score", 0)),
            reverse=True
        )
        if not valid:
            raise Exception("No suitable hook moments found.")
        return valid[:10]
    finally:
        try:
            client.files.delete(name=uploaded.name)
        except Exception:
            pass


def make_srt_time(seconds):
    ms = int(round(seconds * 1000))
    hours = ms // 3600000
    ms %= 3600000
    minutes = ms // 60000
    ms %= 60000
    secs = ms // 1000
    ms %= 1000
    return f"{hours:02}:{minutes:02}:{secs:02},{ms:03}"


def add_captions(ffmpeg, video_path, output_path, workdir):
    try:
        from faster_whisper import WhisperModel
    except Exception as e:
        raise Exception("Caption library could not load: " + str(e))

    model = WhisperModel(
        "small",
        device="cpu",
        compute_type="int8"
    )

    segments, info = model.transcribe(
        video_path,
        beam_size=5,
        vad_filter=True
    )

    srt_path = os.path.join(workdir, "captions.srt")
    count = 0

    with open(srt_path, "w", encoding="utf-8") as srt:
        for segment in segments:
            text = segment.text.strip()
            if not text:
                continue
            count += 1
            srt.write(
                f"{count}\n"
                f"{make_srt_time(segment.start)} --> "
                f"{make_srt_time(segment.end)}\n"
                f"{text}\n\n"
            )

    if count == 0:
        raise Exception("No speech was detected for captions.")

    escaped = (
        srt_path.replace("\\", "/")
        .replace(":", r"\:")
        .replace("'", r"\'")
    )

    subtitle_filter = (
        "subtitles='" + escaped +
        "':force_style='FontName=Noto Sans Devanagari,"
        "FontSize=20,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=1,"
        "Outline=2,Shadow=1,Alignment=2,MarginV=35'"
    )

    run_ffmpeg([
        ffmpeg, "-y",
        "-i", video_path,
        "-vf", subtitle_filter,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-crf", "20",
        "-c:a", "copy",
        "-movflags", "+faststart",
        output_path
    ], timeout=900)


@app.post("/create-shorts")
async def create_shorts(
    video: UploadFile = File(...),
    clip_seconds: int = Form(30),
    captions: bool = Form(False)
):
    if clip_seconds < 8 or clip_seconds > 180:
        raise HTTPException(
            status_code=400,
            detail="Duration must be 8 to 180 seconds."
        )

    workdir = tempfile.mkdtemp(prefix="shorts_")

    try:
        input_path = os.path.join(workdir, "input.mp4")
        output_zip = os.path.join(workdir, "shorts.zip")

        with open(input_path, "wb") as f:
            while True:
                chunk = await video.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)

        if os.path.getsize(input_path) == 0:
            raise Exception("Uploaded video is empty.")

        ffmpeg = get_ffmpeg()
        duration = get_duration(ffmpeg, input_path)
        clips = analyze_video(input_path, duration, clip_seconds)

        with zipfile.ZipFile(
            output_zip, "w", zipfile.ZIP_DEFLATED
        ) as archive:

            for index, clip in enumerate(clips, 1):
                hook_start = float(clip["hook_start_sec"])
                main_start = float(clip["main_start_sec"])
                main_end = float(clip["main_end_sec"])

                hook_file = os.path.join(
                    workdir, f"hook_{index}.mp4"
                )
                main_file = os.path.join(
                    workdir, f"main_{index}.mp4"
                )
                list_file = os.path.join(
                    workdir, f"list_{index}.txt"
                )
                joined_file = os.path.join(
                    workdir, f"joined_{index}.mp4"
                )
                final_file = os.path.join(
                    workdir, f"short_{index:02d}.mp4"
                )

                for start, length, output in [
                    (hook_start, 4, hook_file),
                    (main_start, main_end - main_start, main_file)
                ]:
                    run_ffmpeg([
                        ffmpeg, "-y",
                        "-ss", str(start),
                        "-i", input_path,
                        "-t", str(length),
                        "-map", "0:v:0",
                        "-map", "0:a?",
                        "-c:v", "libx264",
                        "-preset", "veryfast",
                        "-crf", "20",
                        "-c:a", "aac",
                        "-b:a", "192k",
                        output
                    ], timeout=300)

                with open(list_file, "w") as f:
                    f.write("file '" + hook_file + "'\n")
                    f.write("file '" + main_file + "'\n")

                run_ffmpeg([
                    ffmpeg, "-y",
                    "-f", "concat",
                    "-safe", "0",
                    "-i", list_file,
                    "-c", "copy",
                    "-movflags", "+faststart",
                    joined_file
                ], timeout=300)

                if captions:
                    add_captions(
                        ffmpeg, joined_file, final_file, workdir
                    )
                else:
                    shutil.copy2(joined_file, final_file)

                archive.write(
                    final_file,
                    arcname=f"short_{index:02d}.mp4"
                )

        return FileResponse(
            output_zip,
            media_type="application/zip",
            filename="AI_Hook_Shorts.zip",
            background=BackgroundTask(
                shutil.rmtree, workdir, ignore_errors=True
            )
        )

    except Exception as e:
        shutil.rmtree(workdir, ignore_errors=True)
        raise HTTPException(status_code=500, detail=str(e))
