"""Turn Quarto or Reveal.js speaker notes into a narrated MP4."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import re
import shutil
from pathlib import Path

from playwright.async_api import Error as BrowserError

from .media import FONT, assemble_video, encode_scene, log, run, synthesize, write_json
from .reveal import capture, extract_scenes


def render_source(source):
    if source.suffix.lower() == ".html":
        return source, source.parent
    if source.suffix.lower() != ".qmd":
        raise ValueError("Input must be a Quarto .qmd or a rendered Reveal.js .html")
    if not shutil.which("quarto"):
        raise ValueError("Install Quarto or pass an already rendered .html")
    inspection = json.loads(run(["quarto", "inspect", source]))
    project = inspection.get("project", {})
    settings = project.get("config", {}).get("project", {})
    project_root = Path(project.get("dir", source.parent)).resolve()
    site_root = (project_root / settings.get("output-dir", ".")).resolve()
    relative = source.relative_to(project_root)
    log(f"Render {source}")
    run(["quarto", "render", relative, "--to", "revealjs"], cwd=project_root)
    output_name = (
        inspection.get("formats", {})
        .get("revealjs", {})
        .get("pandoc", {})
        .get("output-file")
        or relative.with_suffix(".html").name
    )
    deck = (site_root / relative.parent / output_name).resolve()
    if not deck.is_file():
        raise ValueError(
            f"Expected rendered deck at {deck}. Pass its .html if Quarto uses a custom output name."
        )
    return deck, site_root


def group_scenes(scenes, split):
    if not split:
        return {None: scenes}
    groups = {}
    for scene in scenes:
        label = scene["part"]
        if not label or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,59}", label):
            raise ValueError(f"Expected a valid data-video-part on {scene['title']}")
        groups.setdefault(label, []).append(scene)
    return groups


def speech_config(args):
    config = {
        "tts": args.tts,
        "voice": args.voice
        or ("en" if args.tts == "espeak" else "zh-CN-YunyangNeural"),
        "rate": args.rate,
        "fps": args.fps,
        "subtitle_font": args.subtitle_font,
        "subtitle_font_size": args.subtitle_size,
        "fit_subtitles": True,
        "subtitle_filename": "narration.srt",
    }
    if not args.prepare:
        for tool in ("ffmpeg", "ffprobe"):
            if not shutil.which(tool):
                raise ValueError(f"Missing executable: {tool}")
        if args.tts == "espeak":
            executable = shutil.which("espeak-ng") or shutil.which("espeak")
            if not executable:
                raise ValueError("Install eSpeak NG or select --tts edge")
            config["espeak_executable"] = executable
    return config


async def build_video(args):
    if not args.source.is_file():
        raise ValueError(f"Source file not found: {args.source}")
    config = speech_config(args)
    deck, site_root = render_source(args.source)
    site_root = args.site_root or site_root
    if not site_root.is_dir() or not deck.is_relative_to(site_root):
        raise ValueError(f"The deck must be inside the served directory: {site_root}")
    title, scenes, skipped = extract_scenes(
        deck, strict_notes=args.strict_notes, pause_after=args.pause_after
    )
    groups = group_scenes(scenes, args.split_parts)
    build = args.output_dir
    build.mkdir(parents=True, exist_ok=True)
    captures = await capture(site_root, deck, scenes, build, args.browser)
    write_json(
        build / "preparation.json",
        {
            "title": title,
            "source": str(args.source),
            "skipped_slides": skipped,
            "scenes": [
                {
                    **scene,
                    "capture": str(
                        captures[scene["id"]].relative_to(build) / "0000.png"
                    ),
                }
                for scene in scenes
            ],
        },
    )
    if skipped:
        log(f"Skipped {len(skipped)} slide(s) without notes. See preparation.json.")
    log(f"Prepared {len(scenes)} narration scene(s) across {len(groups)} video(s)")
    if args.prepare:
        return

    for part, selected in groups.items():
        folder = build if part is None else build / "parts" / part
        folder.mkdir(parents=True, exist_ok=True)
        segments, timeline, offset = [], [], 0.0
        for scene in selected:
            audio, timing = await synthesize(scene, config, build=build)
            segment, entry = await asyncio.to_thread(
                encode_scene,
                scene,
                config,
                captures[scene["id"]],
                audio,
                timing,
                offset,
                build=build,
            )
            segments.append(segment)
            timeline.append(entry)
            offset = entry["end"]
        part_title = title if part is None else f"{title} / {part}"
        await asyncio.to_thread(
            assemble_video,
            segments,
            timeline,
            folder,
            {**config, "scenes": selected},
            part_title,
            last_frame="last-frame.png",
        )
        log(f"Video ready: {folder / 'video.mp4'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", type=Path, help="Quarto .qmd or rendered Reveal.js .html"
    )
    parser.add_argument(
        "-o",
        "--output-dir",
        type=Path,
        help="Default: build/quarto-video/<source-name>",
    )
    parser.add_argument(
        "--site-root", type=Path, help="Directory to serve, including deck assets"
    )
    parser.add_argument("--browser", type=Path, help="Path to Chromium or Chrome")
    parser.add_argument("--tts", choices=["edge", "espeak"], default="edge")
    parser.add_argument("--voice", help="Edge voice name or eSpeak language")
    parser.add_argument(
        "--rate",
        default="+0%",
        help="Speech rate such as +5%% (use --rate=-10%% for slower)",
    )
    parser.add_argument("--fps", type=int, default=30)
    parser.add_argument("--subtitle-font", default=FONT)
    parser.add_argument("--subtitle-size", type=int, default=48)
    parser.add_argument(
        "--pause-after",
        type=float,
        default=0.0,
        help="Additional seconds after each narration",
    )
    parser.add_argument(
        "--strict-notes", action="store_true", help="Require notes on every slide"
    )
    parser.add_argument(
        "--split-parts", action="store_true", help="Group scenes by data-video-part"
    )
    parser.add_argument(
        "--prepare",
        action="store_true",
        help="Extract notes and capture slides without speech or encoding",
    )
    args = parser.parse_args()
    args.source = args.source.resolve()
    args.site_root = args.site_root.resolve() if args.site_root else None
    args.browser = args.browser.resolve() if args.browser else None
    args.output_dir = (
        args.output_dir or Path("build/quarto-video") / args.source.stem
    ).resolve()
    if not 1 <= args.fps <= 60 or not 12 <= args.subtitle_size <= 64:
        parser.error("Use an FPS from 1 to 60 and a subtitle size from 12 to 64")
    if not args.subtitle_font.strip() or any(c in args.subtitle_font for c in ",\r\n"):
        parser.error("Use a single subtitle font family")
    if not math.isfinite(args.pause_after) or args.pause_after < 0:
        parser.error("--pause-after must be finite and non-negative")
    if not re.fullmatch(r"[+-][0-9]{1,3}%", args.rate):
        parser.error("Specify the speech rate as a signed percentage, for example +5%")
    if args.tts == "espeak" and not -50 <= int(args.rate[:-1]) <= 100:
        parser.error("eSpeak speech rate must be between -50% and +100%")
    try:
        asyncio.run(build_video(args))
    except (BrowserError, OSError, RuntimeError, ValueError) as error:
        parser.exit(1, f"quarto-video: {error}\n")


if __name__ == "__main__":
    main()
