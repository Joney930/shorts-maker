
import os
import json
import uuid
import subprocess
from pathlib import Path

from flask import Flask, request, jsonify, send_file
from openai import OpenAI

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 500 * 1024 * 1024

BASE = Path("/tmp/shorts_maker")
UPLOADS = BASE / "uploads"
OUTPUTS = BASE / "outputs"

UPLOADS.mkdir(parents=True, exist_ok=True)
OUTPUTS.mkdir(parents=True, exist_ok=True)

@app.route("/")
def home():
    return "Shorts Maker processing server is running!"

@app.route("/health")
def health():
    return jsonify({"status": "running"})

def transcribe_video(path, client):
    audio = str(path.with_suffix(".mp3"))

    subprocess.run([
        "ffmpeg", "-y", "-i", str(path),
        "-vn", "-ac", "1", "-ar", "16000",
        "-b:a", "64k", audio
    ], check=True, capture_output=True)

    with open(audio, "rb") as f:
        result = client.audio.transcriptions.create(
            model="whisper-1",
            file=f,
            response_format="verbose_json"
        )

    return result.segments

def find_clips(segments, client):
    transcript = []

    for s in segments:
        transcript.append({
            "start": s.start,
            "end": s.end,
            "text": s.text
        })

    prompt = (
        "Select up to 5 interesting, self-contained short video moments "
        "from this transcript for vertical social media Shorts. "
        "Each clip should be 15 to 60 seconds, with a clear hook and "
        "complete context. Do not invent content. "
        "Return JSON only with a clips array containing start and end "
        "seconds and a short title. Transcript: "
        + json.dumps(transcript, ensure_ascii=False)
    )

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {
                "role": "system",
                "content": "Choose genuine interesting moments from transcript. "
                "Do not invent timestamps or content."
            },
            {"role": "user", "content": prompt}
        ]
    )

    data = json.loads(response.choices[0].message.content)
    return data.get("clips", [])

def make_srt(segments, start, end, path):
    lines = []
    index = 1

    for s in segments:
        a = max(float(s.start), start)
        b = min(float(s.end), end)

        if b <= a:
            continue

        text = s.text.strip()
        if not text:
            continue

        a -= start
        b -= start

        def stamp(t):
            ms = int(t * 1000)
            h = ms // 3600000
            m = (ms % 3600000) // 60000
            sec = (ms % 60000) // 1000
            millis = ms % 1000
            return f"{h:02}:{m:02}:{sec:02},{millis:03}"

        lines.append(
            f"{index}\n{stamp(a)} --> {stamp(b)}\n{text}\n"
        )
        index += 1

    path.write_text("\n".join(lines), encoding="utf-8")

def render_clip(video, start, end, segments, output):
    srt = output.with_suffix(".srt")
    make_srt(segments, start, end, srt)

    # FFmpeg subtitle filter path escaping
    subtitle_path = str(srt).replace("\\", "/")
    subtitle_path = subtitle_path.replace(":", "\\:")
    subtitle_path = subtitle_path.replace("'", "\\'")

    vf = (
        "scale=1080:1920:force_original_aspect_ratio=increase,"
        "crop=1080:1920,"
        f"subtitles='{subtitle_path}':"
        "force_style='FontSize=20,PrimaryColour=&H00FFFFFF,"
        "Outline=3,Shadow=1,Alignment=2,MarginV=120'"
    )

    subprocess.run([
        "ffmpeg", "-y",
        "-ss", str(start), "-i", str(video),
        "-t", str(end - start),
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        str(output)
    ], check=True, capture_output=True)

@app.route("/process", methods=["POST"])
def process():
    key = os.getenv("OPENAI_API_KEY")

    if not key:
        return jsonify({"error": "Server API key is not configured"}), 500

    if "video" not in request.files:
        return jsonify({"error": "Please upload a video"}), 400

    client = OpenAI(api_key=key)
    job = uuid.uuid4().hex
    video = UPLOADS / f"{job}.mp4"

    request.files["video"].save(video)

    try:
        segments = transcribe_video(video, client)
        clips = find_clips(segments, client)

        results = []

        for i, clip in enumerate(clips[:5]):
            start = max(0, float(clip.get("start", 0)))
            end = float(clip.get("end", 0))

            if end <= start or end - start < 15:
                continue

            end = min(end, start + 60)
            output = OUTPUTS / f"{job}_{i}.mp4"

            render_clip(video, start, end, segments, output)

            results.append({
                "title": clip.get("title", f"Short {i+1}"),
                "download": f"/download/{output.name}"
            })

        return jsonify({"shorts": results})

    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/download/<filename>")
def download(filename):
    if "/" in filename or "\\" in filename:
        return jsonify({"error": "Invalid filename"}), 400

    path = OUTPUTS / filename

    if not path.exists():
        return jsonify({"error": "File not found"}), 404

    return send_file(path, as_attachment=True)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=10000)
              
