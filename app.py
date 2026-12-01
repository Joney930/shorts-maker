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
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


@app.get("/")
def home():
    return {
        "status": "online",
        "message": "AI Hook Shorts Running"
    }


def get_duration(ffmpeg, path):
    result = subprocess.run(
        [ffmpeg, "-i", path],
        capture_output=True,
        text=True,
        timeout=60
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
    models = [
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite"
    ]

    last_error = None

    for model in models:
        for attempt in range(3):
            try:
                print(
                    f"Trying {model}, attempt {attempt + 1}"
                )

                response = client.models.generate_content(
                    model=model,
                    contents=[uploaded, prompt]
                )

                if not response.text:
                    raise Exception("AI returned an empty response.")

                print(f"AI model succeeded: {model}")
                return response

            except Exception as error:
                last_error = error
                error_text = str(error)

                retryable = any(
                    code in error_text
                    for code in [
                        "503", "429", "500",
                        "502", "504",
                        "UNAVAILABLE",
                        "RESOURCE_EXHAUSTED",
                        "INTERNAL"
                    ]
                )

                print(
                    f"{model} failed: {error_text[:500]}"
                )

                if not retryable:
                    raise

                if attempt < 2:
                    wait_seconds = 5 * (2 ** attempt)
                    print(
                        f"Waiting {wait_seconds} seconds..."
                    )
                    time.sleep(wait_seconds)

        print(f"Switching to backup model.")

    raise Exception(
        "Both AI models are currently unavailable. "
        "Please try again later. Last error: "
        + str(last_error)[:700]
    )


def analyze_video(video_path, duration, clip_seconds):
    api_key = os.getenv("GEMINI_API_KEY")

    if not api_key:
        raise Exception(
            "GEMINI_API_KEY missing in Render."
        )

    client = genai.Client(api_key=api_key)

    uploaded = client.files.upload(file=video_path)

    try:
        for _ in range(120):
            uploaded = client.files.get(
                name=uploaded.name
            )

            state = uploaded.state.name

            if state == "ACTIVE":
                break

            if state == "FAILED":
                raise Exception(
                    "Google video processing failed."
                )

            time.sleep(5)

        else:
            raise Exception(
                "Video processing timed out."
            )

        prompt = f"""
Analyze this complete video, including its original
audio, dialogue, jokes, reactions and visual moments.

Find up to 10 best YouTube Shorts moments.

For EVERY short, select TWO separate timestamps:

1. hook_start_sec:
   Start of the most attention-grabbing 4-second moment.

2. main_start_sec:
   Beginning of the full story or context.

3. main_end_sec:
   End of the interesting story or moment.

OUTPUT ORDER:
First play the 4-second hook.
Immediately after that, play the main story.

The hook must come from this same original video.
Do not invent anything.

Choose funny, surprising, emotional or informative
moments. Avoid boring sections and duplicate moments.
Do not divide the video into equal intervals.

The main moment must be between 8 and
{clip_seconds} seconds.

The hook must be exactly 4 seconds.
All timestamps must be within the original video.

Video duration: {duration} seconds.

Return ONLY JSON in this format:
{{
  "clips": [
    {{
      "hook_start_sec": 25.0,
      "main_start_sec": 18.0,
      "main_end_sec": 48.0,
      "reason": "Funny surprising moment",
      "score": 9
    }}
  ]
}}
"""

        response = generate_with_retry(
            client,
            uploaded,
            prompt
        )

        answer = response.text or ""

        answer = re.sub(
            r"```(?:json)?",
            "",
            answer
        )

        answer = answer.replace(
            "```",
            ""
        ).strip()

        match = re.search(
            r"\{.*\}",
            answer,
            re.DOTALL
        )

        if not match:
            raise Exception(
                "AI did not return valid JSON."
            )

        data = json.loads(match.group(0))
        valid = []

        for clip in data.get("clips", []):
            try:
                hook = float(
                    clip["hook_start_sec"]
                )

                start = float(
                    clip["main_start_sec"]
                )

                end = float(
                    clip["main_end_sec"]
                )

                if (
                    hook >= 0
                    and hook + 4 <= duration
                    and start >= 0
                    and end > start
                    and end <= duration
                    and 8 <= end - start <= clip_seconds
                    and abs(hook - start) > 0.5
                ):
                    valid.append(clip)

            except (KeyError, TypeError, ValueError):
                continue

        valid.sort(
            key=lambda x: float(
                x.get("score", 0)
            ),
            reverse=True
        )

        if not valid:
            raise Exception(
                "No suitable hook moments found."
            )

        return valid[:10]

    finally:
        try:
            client.files.delete(
                name=uploaded.name
            )
        except Exception:
            pass


@app.post("/create-shorts")
async def create_shorts(
    video: UploadFile = File(...),
    clip_seconds: int = Form(30)
):
    if clip_seconds < 8 or clip_seconds > 180:
        raise HTTPException(
            status_code=400,
            detail="Duration must be 8 to 180 seconds."
        )

    workdir = tempfile.mkdtemp(
        prefix="shorts_"
    )

    try:
        input_path = os.path.join(
            workdir,
            "input.mp4"
        )

        output_zip = os.path.join(
            workdir,
            "shorts.zip"
        )

        with open(input_path, "wb") as f:
            while True:
                chunk = await video.read(
                    1024 * 1024
                )

                if not chunk:
                    break

                f.write(chunk)

        if os.path.getsize(input_path) == 0:
            raise Exception(
                "Uploaded video is empty."
            )

        ffmpeg = get_ffmpeg()

        duration = get_duration(
            ffmpeg,
            input_path
        )

        clips = analyze_video(
            input_path,
            duration,
            clip_seconds
        )

        with zipfile.ZipFile(
            output_zip,
            "w",
            zipfile.ZIP_DEFLATED
        ) as archive:

            for index, clip in enumerate(
                clips,
                1
            ):

                hook_start = float(
                    clip["hook_start_sec"]
                )

                main_start = float(
                    clip["main_start_sec"]
                )

                main_end = float(
                    clip["main_end_sec"]
                )

                hook_file = os.path.join(
                    workdir,
                    f"hook_{index}.mp4"
                )

                main_file = os.path.join(
                    workdir,
                    f"main_{index}.mp4"
                )

                list_file = os.path.join(
                    workdir,
                    f"list_{index}.txt"
                )

                final_file = os.path.join(
                    workdir,
                    f"short_{index:02d}.mp4"
                )

                segments = [
                    (hook_start, 4, hook_file),
                    (
                        main_start,
                        main_end - main_start,
                        main_file
                    )
                ]

                for start, length, output in segments:
                    result = subprocess.run(
                        [
                            ffmpeg,
                            "-y",
                            "-ss",
                            str(start),
                            "-i",
                            input_path,
                            "-t",
                            str(length),
                            "-map",
                            "0:v:0",
                            "-map",
                            "0:a?",
                            "-c:v",
                            "libx264",
                            "-preset",
                            "veryfast",
                            "-crf",
                            "20",
                            "-c:a",
                            "copy",
                            "-avoid_negative_ts",
                            "make_zero",
                            output
                        ],
                        capture_output=True,
                        text=True,
                        timeout=240
                    )

                    if result.returncode != 0:
                        raise Exception(
                            "Clip creation failed: "
                            + result.stderr[-1000:]
                        )

                with open(
                    list_file,
                    "w"
                ) as f:
                    f.write(
                        "file '" + hook_file + "'\n"
                    )

                    f.write(
                        "file '" + main_file + "'\n"
                    )

                result = subprocess.run(
                    [
                        ffmpeg,
                        "-y",
                        "-f",
                        "concat",
                        "-safe",
                        "0",
                        "-i",
                        list_file,
                        "-c",
                        "copy",
                        "-movflags",
                        "+faststart",
                        final_file
                    ],
                    capture_output=True,
                    text=True,
                    timeout=240
                )

                if result.returncode != 0:
                    raise Exception(
                        "Hook joining failed: "
                        + result.stderr[-1000:]
                    )

                archive.write(
                    final_file,
                    arcname=f"short_{index:02d}.mp4"
                )

        return FileResponse(
            output_zip,
            media_type="application/zip",
            filename="AI_Hook_Shorts.zip",
            background=BackgroundTask(
                shutil.rmtree,
                workdir,
                ignore_errors=True
            )
        )

    except Exception as e:
        shutil.rmtree(
            workdir,
            ignore_errors=True
        )

        raise HTTPException(
            status_code=500,
            detail=str(e)
        )
        
