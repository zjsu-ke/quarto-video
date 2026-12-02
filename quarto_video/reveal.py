"""Read speaker notes and render their Reveal.js states in a browser."""

from __future__ import annotations

import hashlib
import math
import shutil
import tempfile
import threading
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

from bs4 import BeautifulSoup
from playwright.async_api import async_playwright

from .media import HEIGHT, WIDTH, log, write_json

CAPTURE_CSS = """
.reveal .controls, .reveal .progress, .reveal .slide-number, .reveal .playback,
.slide-menu-button, .chalkboard-button, .speaker-notes { display: none !important; }
*, *::before, *::after { transition: none !important; animation: none !important; }
"""


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@contextmanager
def serve(directory):
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(QuietHandler, directory=str(directory))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def parse_deck(path):
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
    # A vertical slide stack is a wrapper. Reveal.getSlides() returns leaf slides.
    slides = [
        s
        for s in soup.select(".reveal .slides section")
        if not s.find("section", recursive=False)
    ]
    if not slides:
        raise ValueError(f"No Reveal.js slides in {path}")
    return soup, slides


def note_text(slide, aside=None):
    if aside is not None:
        return aside.get_text(" ", strip=True)
    return BeautifulSoup(slide.get("data-notes", ""), "html.parser").get_text(
        " ", strip=True
    )


def extract_scenes(path, *, strict_notes=False, pause_after=0.0):
    soup, slides = parse_deck(path)
    title = soup.title.get_text(" ", strip=True) if soup.title else path.stem
    scenes, skipped = [], []
    for slide_index, slide in enumerate(slides):
        slide_id = slide.get("id")
        heading = slide.find(["h1", "h2", "h3"])
        slide_title = (
            heading.get_text(" ", strip=True) if heading else f"Slide {slide_index + 1}"
        )
        label = slide_id or slide_title
        aside = slide.find("aside", class_="notes", recursive=False)
        narrations = aside.select(".narration") if aside else []
        for index, note in enumerate(narrations or [aside]):
            text = " ".join(note_text(slide, note).split())
            if not text:
                if strict_notes or narrations:
                    raise ValueError(f"Missing narration on {label}")
                skipped.append(label)
                continue
            fragment = (
                int(note["data-fragment"])
                if note and note.has_attr("data-fragment")
                else None
            )
            pause = (
                float(note.get("data-pause-after", pause_after))
                if note
                else pause_after
            )
            if not math.isfinite(pause) or pause < 0:
                raise ValueError(f"Invalid pause on {label}: {pause}")
            if fragment is not None and fragment < -1:
                raise ValueError(f"Invalid fragment on {label}: {fragment}")
            scenes.append(
                {
                    "id": f"{slide_index + 1:03d}-{index + 1:02d}",
                    "slide": slide_id,
                    "slide_index": slide_index,
                    "title": slide_title,
                    "text": text,
                    "fragment": fragment,
                    "pause_after": pause,
                    "part": slide.get("data-video-part"),
                }
            )
    if not scenes:
        raise ValueError("The deck has no speaker notes")
    return title, scenes, skipped


async def show_slide(page, scene):
    return await page.evaluate(
        """({id, index, fragment}) => {
            const slides = Reveal.getSlides();
            const slide = index === null ? slides.find(s => s.id === id) : slides[index];
            if (!slide) throw new Error('Missing slide: ' + (id || index));
            const indices = Reveal.getIndices(slide);
            const fragments = [...slide.querySelectorAll('.fragment')];
            const last = Math.max(-1, ...fragments.map(f => Number(f.dataset.fragmentIndex)));
            const target = fragment ?? last;
            if (target > last) throw new Error('Missing fragment ' + target + ' on ' + (id || index));
            Reveal.slide(indices.h, indices.v, target);
            return {id: slide.id || id, indices, fragment: target};
        }""",
        {
            "id": scene["slide"],
            "index": scene.get("slide_index"),
            "fragment": scene.get("fragment"),
        },
    )


async def capture(site_root: Path, deck: Path, scenes, build: Path, browser_path=None):
    """Store captures by their pixels, including changes made by CSS and images."""
    captures = {}
    root = build / "captures"
    root.mkdir(parents=True, exist_ok=True)
    executable = (
        browser_path or shutil.which("chromium") or shutil.which("google-chrome")
    )
    with serve(site_root) as base:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(executable_path=executable)
            try:
                page = await browser.new_page(
                    viewport={"width": WIDTH, "height": HEIGHT},
                    device_scale_factor=1,
                    reduced_motion="reduce",
                )
                url = f"{base}/{quote(deck.relative_to(site_root).as_posix())}"
                await page.goto(url, wait_until="load")
                await page.wait_for_function("window.Reveal && Reveal.isReady()")
                await page.evaluate("""Reveal.configure({
                    transition:'none', backgroundTransition:'none', autoSlide:0
                })""")
                await page.add_style_tag(content=CAPTURE_CSS)
                await page.evaluate("document.fonts.ready")
                states = {}
                for scene in scenes:
                    state = (scene["slide_index"], scene["fragment"])
                    if state not in states:
                        log(f"Capture {scene['id']}: {scene['title']}")
                        await show_slide(page, scene)
                        await page.evaluate("""async () => {
                            await Promise.all([...Reveal.getCurrentSlide().querySelectorAll('img')]
                                .filter(img => img.currentSrc || img.getAttribute('src'))
                                .map(img => img.decode()));
                            await document.fonts.ready;
                            await new Promise(resolve => requestAnimationFrame(
                                () => requestAnimationFrame(resolve)));
                        }""")
                        png = await page.screenshot(
                            animations="disabled", timeout=15000
                        )
                        key = hashlib.sha256(png).hexdigest()[:24]
                        folder = root / key
                        folder.mkdir(exist_ok=True)
                        image = folder / "0000.png"
                        if not image.exists():
                            with tempfile.NamedTemporaryFile(
                                dir=folder, delete=False
                            ) as tmp:
                                tmp.write(png)
                            Path(tmp.name).replace(image)
                        if not (folder / "capture.json").is_file():
                            write_json(folder / "capture.json", {"frames": 1})
                        states[state] = folder
                    captures[scene["id"]] = states[state]
            finally:
                await browser.close()
    return captures
