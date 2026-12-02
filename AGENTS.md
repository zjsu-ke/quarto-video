# Repository guidelines

`quarto-video` turns Quarto or rendered Reveal.js speaker notes into narrated MP4s. Keep the package usable from an unrelated checkout and with presentations from other projects.

## Layout

- `quarto_video/cli.py` handles inputs, options, and scene order.
- `quarto_video/reveal.py` extracts notes and captures slides and fragments.
- `quarto_video/media.py` handles speech, subtitle timing, encoding, and output validation. Downstream Python callers also use these helpers.
- `examples/smoke.qmd` exercises plain notes, fragment narration, pauses, and video parts.
- `pyproject.toml` defines the CLI and dependencies. Update `uv.lock` with dependency changes.

## Development

Use Python 3.11 or newer and `uv sync --locked`. The example also needs Quarto, Chromium or Chrome, FFmpeg with libx264 and libass, FFprobe, and eSpeak NG. Use the offline speech provider for routine validation.

```bash
uv run --locked quarto-video --help
uv run --locked quarto-video examples/smoke.qmd --prepare --output-dir build/smoke
uv run --locked quarto-video examples/smoke.qmd --tts espeak --voice en \
  --split-parts --output-dir build/smoke
uv build --wheel
```

The sample prepares three scenes, including a pair on the same slide with different fragment visibility. Check that `build/smoke/parts/01/` and `build/smoke/parts/02/` each contain a video, an SRT, and a successful `validation.json`. Build and run the wheel outside the checkout when changing packaging or the public entry point.

## Source and compatibility

- Keep generated videos, screenshots, reports, speech caches, rendered examples, and virtual environments out of Git.
- Keep notes and slide content in UTF-8. Preserve narration order and the link between fragment state, narration, and subtitle timing.
- Keep course-specific demos, practice tasks, and reports in their respective course repositories.
- Changes to shared helpers should account for the JavaScript course adapter in the `zjsu-cs/site` repository.
