"""Speech, subtitle timing, encoding, and MP4 validation for narrated slides."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import math
import os
import re
import subprocess
import tempfile
import unicodedata
from itertools import pairwise
from pathlib import Path

WIDTH, HEIGHT = 1920, 1080
FONT = "Source Han Sans CN"
SUBTITLE_TOP = 920


def log(message):
    print(message, flush=True)


def run(args, **kwargs):
    result = subprocess.run(
        [str(arg) for arg in args],
        encoding="utf-8",
        capture_output=True,
        check=False,
        **kwargs,
    )
    if result.returncode:
        raise RuntimeError(f"Command failed: {args[0]}\n{result.stderr[-6000:]}")
    return result.stdout


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:16]


def write_json(path, value):
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def probe(path):
    return json.loads(
        run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
                path,
            ]
        )
    )


async def synthesize(scene, config, *, build: Path):
    provider = config.get("tts", "edge")
    if provider == "espeak":
        return await asyncio.to_thread(synthesize_espeak, scene, config, build)
    if provider != "edge":
        raise ValueError(f"Unknown TTS provider: {provider}")
    import edge_tts

    key = digest(
        [scene["text"], config["voice"], config["rate"], "edge-tts-7.3.1-word-v1"]
    )
    audio = build / "audio" / f"{key}.mp3"
    metadata = audio.with_suffix(".json")
    if audio.exists() and metadata.exists():
        return audio, json.loads(metadata.read_text())
    audio.parent.mkdir(parents=True, exist_ok=True)
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    for attempt in range(3):
        log(f"Synthesize {scene['id']} (attempt {attempt + 1})")
        partial_audio = audio.with_suffix(".part")
        boundaries = []
        try:
            communicate = edge_tts.Communicate(
                scene["text"],
                config["voice"],
                rate=config["rate"],
                boundary="WordBoundary",
                proxy=proxy,
                connect_timeout=15,
                receive_timeout=40,
            )
            async with asyncio.timeout(120):
                with partial_audio.open("wb") as output:
                    async for chunk in communicate.stream():
                        if chunk["type"] == "audio":
                            output.write(chunk["data"])
                        elif chunk["type"] == "WordBoundary":
                            boundaries.append(
                                {
                                    "start": chunk["offset"] / 10_000_000,
                                    "end": (chunk["offset"] + chunk["duration"])
                                    / 10_000_000,
                                    "text": chunk["text"],
                                }
                            )
            if not boundaries or not partial_audio.stat().st_size:
                raise RuntimeError(
                    "The speech service returned no audio or subtitle timing"
                )
            duration = float(probe(partial_audio)["format"]["duration"])
            boundaries = group_word_boundaries(scene["text"], boundaries)
            if boundaries[-1]["start"] >= duration:
                raise RuntimeError("Subtitle timing exceeds synthesized audio")
            partial_audio.replace(audio)
            data = {"duration": duration, "boundaries": boundaries}
            write_json(metadata, data)
            return audio, data
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(2 * (attempt + 1))


def group_word_boundaries(text, words):
    """Retain source punctuation while deriving short captions from actual word times."""
    cursor = 0
    for word in words:
        token = html.unescape(word["text"])
        position = text.find(token, cursor)
        if position < 0:
            raise RuntimeError(f"Cannot align spoken word to source text: {token!r}")
        word["char_start"] = position
        word["char_end"] = position + len(token)
        cursor = word["char_end"]
    cues, first_word, first_char = [], 0, 0
    for index, word in enumerate(words):
        stop = words[index + 1]["char_start"] if index + 1 < len(words) else len(text)
        piece = text[first_char:stop]
        width = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in piece)
        gap = text[word["char_end"] : stop]
        next_width = 0
        if index + 1 < len(words):
            next_width = sum(
                2 if unicodedata.east_asian_width(c) in "WF" else 1
                for c in text[stop : words[index + 1]["char_end"]]
            )
        if (
            index == len(words) - 1
            or width + next_width > 70
            or (width >= 20 and any(c in gap for c in "，。！？；"))
        ):
            end = word["end"]
            if index + 1 < len(words):
                end = min(end, words[index + 1]["start"])
            cues.append(
                {"start": words[first_word]["start"], "end": end, "text": piece.strip()}
            )
            first_word, first_char = index + 1, stop
    return cues


def wrap_caption(text, limit=60):
    """Prefer phrase boundaries and keep English identifiers on one line."""
    text = text.strip()
    widths = [2 if unicodedata.east_asian_width(char) in "WF" else 1 for char in text]
    total = sum(widths)
    if total <= limit:
        return [text]
    candidates, left = [], 0
    for index in range(1, len(text)):
        left += widths[index - 1]
        if left > limit or total - left > limit:
            continue
        before, after = text[index - 1], text[index]
        if (
            before.isascii()
            and before.isalnum()
            and after.isascii()
            and after.isalnum()
        ):
            continue
        rank = (0 if before in "，；：、,;:" else 1, abs(total - 2 * left))
        candidates.append((rank, index))
    if not candidates:
        raise RuntimeError(f"Subtitle sentence needs more than two lines: {text}")
    split = min(candidates)[1]
    return [text[:split], text[split:]]


def ass_time(seconds):
    total = round(seconds * 100)
    return f"{total // 360000}:{total // 6000 % 60:02}:{total // 100 % 60:02}.{total % 100:02}"


def srt_time(seconds):
    total = round(seconds * 1000)
    return f"{total // 3600000:02}:{total // 60000 % 60:02}:{total // 1000 % 60:02},{total % 1000:03}"


def ass_escape(text):
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def write_ass(path, cues, font_size=42, font=FONT):
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font},{font_size},&H00FFFFFF,&H00FFFFFF,&H00202020,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,100,100,28,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for cue in cues:
        text = "\\N".join(ass_escape(line) for line in wrap_caption(cue["text"]))
        lines.append(
            f"Dialogue: 0,{ass_time(cue['start'])},{ass_time(cue['end'])},Default,,0,0,0,,{text}\n"
        )
    path.write_text(header + "".join(lines), encoding="utf-8")


def encode_scene(scene, config, folder, audio, audio_data, offset, *, build: Path):
    fps = config["fps"]
    lead = 0.35
    frame_count = math.ceil(
        (lead + audio_data["duration"] + 0.65 + scene.get("pause_after", 0)) * fps
    )
    duration = frame_count / fps
    cues = [
        {
            "start": lead + cue["start"],
            "end": min(lead + cue["end"], lead + audio_data["duration"]),
            "text": cue["text"],
        }
        for cue in audio_data["boundaries"]
    ]
    # Service sentence boundaries can overlap slightly; subtitles must not stack.
    for current, following in pairwise(cues):
        current["end"] = min(current["end"], following["start"])
    font_size = config.get("subtitle_font_size", 42)
    font = config.get("subtitle_font", FONT)
    fit = config.get("fit_subtitles", False)
    settings = [scene, folder.name, audio.name, fps, font_size, "encode-v3"]
    if fit or font != FONT:
        settings.extend([fit, font, "fit-v1"])
    key = digest(settings)
    segment_dir = build / "segments" / key
    segment_dir.mkdir(parents=True, exist_ok=True)
    subtitle_path = segment_dir / "captions.ass"
    write_ass(subtitle_path, cues, font_size, font)
    segment = segment_dir / "clip.mkv"
    frames = json.loads((folder / "capture.json").read_text())["frames"]
    if not segment.exists():
        log(f"Encode {scene['id']}: {duration:.1f}s")
        image_input = (
            ["-framerate", "15", "-i", folder / "%04d.png"]
            if frames > 1
            else ["-loop", "1", "-framerate", "1", "-i", folder / "0000.png"]
        )
        # Render from this directory so libass never has to parse an absolute path.
        fit_filter = (
            f"scale={WIDTH}:{SUBTITLE_TOP}:force_original_aspect_ratio=decrease:"
            "force_divisible_by=2,"
            f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:0:color=0x111c30,setsar=1,"
            if fit
            else ""
        )
        filters = (
            f"{fit_filter}fps={fps},tpad=stop_mode=clone:stop_duration={duration},"
            f"drawbox=x=0:y={SUBTITLE_TOP}:w=iw:h={HEIGHT - SUBTITLE_TOP}:color=0x111c30:t=fill,"
            "ass=captions.ass,format=yuv420p"
        )
        partial_segment = segment_dir / "clip.part.mkv"
        run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                *image_input,
                "-i",
                audio,
                "-vf",
                filters,
                "-af",
                f"adelay=350:all=1,apad,atrim=end_sample={frame_count * 48000 // fps}",
                "-t",
                f"{duration:.9f}",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "20",
                "-threads",
                "4",
                "-r",
                str(fps),
                "-c:a",
                "pcm_s16le",
                "-ar",
                "48000",
                "-ac",
                "1",
                partial_segment,
            ],
            cwd=segment_dir,
        )
        partial_segment.replace(segment)
    return segment, {
        "id": scene["id"],
        "title": scene["title"],
        "start": offset,
        "end": offset + duration,
        "duration": duration,
        "frames": frame_count,
        "audio": str(audio.relative_to(build)),
        "capture": str(folder.relative_to(build)),
        "cues": [
            {**cue, "start": cue["start"] + offset, "end": cue["end"] + offset}
            for cue in cues
        ],
    }


def validate_video(path, timeline, config, *, final_path=None):
    def normalize(text):
        return "".join(
            char for char in unicodedata.normalize("NFKC", text) if not char.isspace()
        )

    for scene, entry in zip(config["scenes"], timeline, strict=True):
        cues = entry["cues"]
        if normalize("".join(cue["text"] for cue in cues)) != normalize(scene["text"]):
            raise RuntimeError(f"Narration text does not match: {scene['id']}")
        if not all(
            entry["start"] <= cue["start"] < cue["end"] <= entry["end"] for cue in cues
        ):
            raise RuntimeError(f"Subtitle exceeds its scene: {scene['id']}")
        if any(a["end"] > b["start"] + 1e-6 for a, b in pairwise(cues)):
            raise RuntimeError(f"Subtitle cues overlap: {scene['id']}")
        if entry["end"] - cues[-1]["end"] < scene.get("pause_after", 0):
            raise RuntimeError(f"Thinking pause is too short: {scene['id']}")
    data = probe(path)
    if any(stream["codec_type"] == "subtitle" for stream in data["streams"]):
        raise RuntimeError("Burned-in video must not also contain subtitle tracks")
    subtitle_extensions = {".srt", ".ass", ".ssa", ".vtt", ".sub"}
    final_path = final_path or path
    sidecars = [
        candidate.name
        for candidate in final_path.parent.iterdir()
        if candidate.is_file()
        and candidate.suffix.lower() in subtitle_extensions
        and (
            candidate.stem == final_path.stem
            or candidate.stem.startswith(final_path.stem + ".")
        )
    ]
    if sidecars:
        raise RuntimeError(
            f"Subtitle sidecars would duplicate burned-in captions: {sidecars}"
        )
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    audio = next(s for s in data["streams"] if s["codec_type"] == "audio")
    expected_frames = sum(scene["frames"] for scene in timeline)
    duration = float(data["format"]["duration"])
    if (video["width"], video["height"]) != (WIDTH, HEIGHT):
        raise RuntimeError("Unexpected video dimensions")
    if int(video["nb_frames"]) != expected_frames:
        raise RuntimeError("Final video frame count does not match the timeline")
    if abs(duration - timeline[-1]["end"]) > 0.15:
        raise RuntimeError("Final video duration does not match the timeline")
    if (
        video["pix_fmt"] != "yuv420p"
        or video["codec_name"] != "h264"
        or audio["codec_name"] != "aac"
    ):
        raise RuntimeError("Unexpected output encoding")
    run(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-f", "null", "-"])
    return {
        "width": WIDTH,
        "height": HEIGHT,
        "fps": config["fps"],
        "frames": expected_frames,
        "duration_seconds": duration,
        "video_codec": video["codec_name"],
        "audio_codec": audio["codec_name"],
        "subtitle_cues": sum(len(scene["cues"]) for scene in timeline),
        "narration_text": "passed",
        "subtitle_timing": "passed",
        "subtitle_output": "burned-in only",
        "automatic_subtitle_sidecars": 0,
        "full_decode": "passed",
        "size_bytes": path.stat().st_size,
    }


def create_preview(path, timeline, fps, *, build: Path):
    if len(timeline) > 8:
        stride = math.ceil(len(timeline) / 8)
        timeline = timeline[::stride][:8]
    selection = "+".join(
        f"eq(n,{round(scene['start'] * fps) + min(5 * fps, scene['frames'] - 1)})"
        for scene in timeline
    )
    rows = math.ceil(len(timeline) / 2)
    run(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            path,
            "-vf",
            f"select='{selection}',scale=640:360,tile=2x{rows}",
            "-frames:v",
            "1",
            "-update",
            "1",
            build / "preview.jpg",
        ]
    )


def assemble_video(
    segments,
    timeline,
    destination,
    config,
    title,
    *,
    filename="video.mp4",
    last_frame="practice.png",
):
    with tempfile.TemporaryDirectory(dir=destination, prefix="assemble-") as staging:
        work = Path(staging)
        cues = [cue for scene in timeline for cue in scene["cues"]]
        subtitle_dir = work / "subtitle-export"
        subtitle_dir.mkdir(exist_ok=True)
        subtitle = config.get("subtitle_filename", "narration.zh-CN.srt")
        (subtitle_dir / subtitle).write_text(
            "\n".join(
                f"{i}\n{srt_time(cue['start'])} --> {srt_time(cue['end'])}\n"
                + "\n".join(wrap_caption(cue["text"]))
                + "\n"
                for i, cue in enumerate(cues, 1)
            ),
            encoding="utf-8",
        )
        write_json(work / "timeline.json", {"title": title, "scenes": timeline})
        (work / "concat.txt").write_text(
            "".join(
                "file '" + segment.resolve().as_posix().replace("'", "'\\''") + "'\n"
                for segment in segments
            ),
            encoding="utf-8",
        )
        metadata = ";FFMETADATA1\ntitle=" + escape_metadata(title) + "\n"
        for scene in timeline:
            metadata += (
                f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={round(scene['start'] * 1000)}\n"
                f"END={round(scene['end'] * 1000)}\ntitle={escape_metadata(scene['title'])}\n"
            )
        (work / "chapters.txt").write_text(metadata, encoding="utf-8")
        output = work / filename
        run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                "concat.txt",
                "-i",
                "chapters.txt",
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-map_metadata",
                "1",
                "-map_chapters",
                "1",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-movflags",
                "+faststart",
                output,
            ],
            cwd=work,
        )
        report = validate_video(
            output, timeline, config, final_path=destination / filename
        )
        write_json(work / "validation.json", report)
        run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-sseof",
                str(-max(0.1, 1.5 / config["fps"])),
                "-i",
                output,
                "-frames:v",
                "1",
                "-update",
                "1",
                work / last_frame,
            ]
        )

        exported_subtitles = destination / "subtitle-export"
        exported_subtitles.mkdir(exist_ok=True)
        (subtitle_dir / subtitle).replace(exported_subtitles / subtitle)
        for name in (
            filename,
            last_frame,
            "timeline.json",
            "concat.txt",
            "chapters.txt",
            "validation.json",
        ):
            (work / name).replace(destination / name)
        return report


def escape_metadata(value):
    return re.sub(r"([\\=;#\n])", r"\\\1", value)


def synthesize_espeak(scene, config, build):
    """Provide offline speech with approximate caption spans."""
    executable = config["espeak_executable"]
    key = digest(
        [
            scene["text"],
            config["voice"],
            config["rate"],
            run([executable, "--version"]).strip(),
            "espeak-v1",
        ]
    )
    audio = build / "audio" / f"{key}.wav"
    metadata = audio.with_suffix(".json")
    if audio.exists() and metadata.exists():
        return audio, json.loads(metadata.read_text())
    audio.parent.mkdir(parents=True, exist_ok=True)
    temporary = audio.with_suffix(".part.wav")
    speed = round(175 * (1 + int(config["rate"].removesuffix("%")) / 100))
    log(f"Synthesize {scene['id']} with eSpeak")
    run(
        [
            executable,
            "-b",
            "1",
            "-v",
            config["voice"],
            "-s",
            speed,
            "-w",
            temporary,
            "--stdin",
        ],
        input=scene["text"],
    )
    duration = float(probe(temporary)["format"]["duration"])
    words = [
        {
            "text": token,
            "start": duration * match.start() / len(scene["text"]),
            "end": duration * match.end() / len(scene["text"]),
        }
        for match in re.finditer(r"[A-Za-z0-9_]+|[^\s]", scene["text"])
        for token in [match.group()]
    ]
    boundaries = group_word_boundaries(scene["text"], words)
    data = {"duration": duration, "boundaries": boundaries}
    temporary.replace(audio)
    write_json(metadata, data)
    return audio, data
