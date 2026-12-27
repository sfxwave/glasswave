"""Read the words on a screenshot with Tesseract, locally. Positions are 0..1 of the screen's width and height."""
from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

from PIL import Image, ImageChops, ImageFilter, ImageOps

SCALE = 0.75
INSTALL = "install Tesseract OCR: " + (
    "winget install --id UB-Mannheim.TesseractOCR" if os.name == "nt" else
    "brew install tesseract" if sys.platform == "darwin" else
    "sudo pacman -S tesseract tesseract-data-eng (Arch), sudo apt install tesseract-ocr (Debian, Ubuntu), "
    "sudo dnf install tesseract (Fedora)")


class Line(NamedTuple):
    text: str
    x: float
    y: float


def binary() -> str | None:
    """Tesseract's path. Its Windows installer does not add it to PATH, so look where it goes too."""
    if found := os.environ.get("GLASSWAVE_TESSERACT") or shutil.which("tesseract"):
        return found
    if os.name == "nt":
        for var, rest in (("ProgramFiles", ""), ("LOCALAPPDATA", "Programs")):
            p = Path(os.environ.get(var, ""), rest, "Tesseract-OCR", "tesseract.exe")
            if p.is_file():
                return str(p)
    return None


def available() -> bool:
    return binary() is not None


def norm(t: str) -> str:
    return re.sub(r"[\W_]", "", t.casefold())


def _thin_bright(im: Image.Image) -> Image.Image:
    """Only the thin strokes brighter than what is around them (a top-hat filter), as dark ink on white: white text on a button of any
    colour, without the page around the button turning into one big dark shape that Tesseract gives up on."""
    r, g, b = im.resize((im.width // 2, im.height // 2), Image.Resampling.LANCZOS).split()
    low = ImageChops.darker(ImageChops.darker(r, g), b)
    opened = low
    for f in (ImageFilter.MinFilter, ImageFilter.MaxFilter):
        for _ in range(6):
            opened = opened.filter(f(3))
    return ImageOps.invert(ImageChops.subtract(low, opened))


def _plain(im: Image.Image) -> Image.Image:
    return _small(im.convert("L"))


def _inverted(im: Image.Image) -> Image.Image:
    return ImageOps.invert(_plain(im))


def _red(im: Image.Image) -> Image.Image:
    return _small(im.getchannel("R").point(lambda v: 0 if v > 191 else 255))


def _small(im: Image.Image) -> Image.Image:
    return im.resize((round(im.width * SCALE), round(im.height * SCALE)), Image.Resampling.LANCZOS)


# Readings of the screen, each with the confidence its words need: dark on light, light on dark, red text, white on buttons.
READINGS = ((_plain, 35), (_inverted, 35), (_red, 60), (_thin_bright, 60))


def _tesseract(path: Path) -> str:
    r = subprocess.run([binary() or "tesseract", str(path), "-", "-l", os.environ.get("GLASSWAVE_LANG", "eng"), "--oem", "1", "--psm", "11", "tsv"],
                       capture_output=True, encoding="utf-8", errors="replace", timeout=60,
                       env={**os.environ, "OMP_THREAD_LIMIT": "2"})
    if r.returncode:
        raise RuntimeError("tesseract failed: " + r.stderr.strip()[-300:])
    return r.stdout


class Box(NamedTuple):
    text: str
    x1: float
    y1: float
    x2: float
    y2: float

    def same_place(self, o: Box) -> bool:
        """One lies on the other, in both directions: two readings of the same words."""
        cx, cy, ox, oy = (self.x1 + self.x2) / 2, (self.y1 + self.y2) / 2, (o.x1 + o.x2) / 2, (o.y1 + o.y2) / 2
        return abs(cy - oy) < .012 and (o.x1 <= cx <= o.x2 or self.x1 <= ox <= self.x2)


def _parse(tsv: str, w: int, h: int, min_conf: float) -> list[Box]:
    rows: dict[tuple, list[tuple]] = {}
    for raw in tsv.splitlines()[1:]:
        c = raw.split("\t")
        if len(c) == 12 and c[11].strip() and float(c[10]) > min_conf:
            rows.setdefault(tuple(c[1:5]), []).append((*map(int, c[6:10]), c[11], float(c[10])))
    # A lone character is usually an icon misread, so it has to be a confident one (calculator keys are).
    rows = {k: ws for k, ws in rows.items() if len(norm("".join(a[4] for a in ws))) > 1 or max(a[5] for a in ws) > 85}
    return [Box(" ".join(a[4] for a in ws), min(a[0] for a in ws) / w, min(a[1] for a in ws) / h,
                max(a[0] + a[2] for a in ws) / w, max(a[1] + a[3] for a in ws) / h) for ws in rows.values()]


def merge(boxes: list[Box]) -> list[Box]:
    """Several readings see the same words, sometimes only part of them. Keep the fullest, once."""
    found: list[Box] = []
    for e in sorted(boxes, key=lambda b: -len(norm(b.text))):
        a = norm(e.text)
        if a and not any(a in norm(f.text) and e.same_place(f) for f in found):
            found.append(e)
    return found


def read(png: bytes) -> list[Line]:
    """Every line of text on the screenshot, top to bottom."""
    if not available():
        raise RuntimeError(f"reading text needs Tesseract: {INSTALL}. Until then use the screenshot and x/y taps.")

    screenshot = Image.open(io.BytesIO(png)).convert("RGB")

    def one(i: int) -> list[Box]:
        make, min_conf = READINGS[i]
        im, path = make(screenshot), Path(d) / f"{i}.pgm"
        if (lo_hi := im.getextrema())[1] - lo_hi[0] < 40:
            return []  # nothing of this kind on screen
        im.save(path)
        return _parse(_tesseract(path), *im.size, min_conf)

    with tempfile.TemporaryDirectory() as d, ThreadPoolExecutor(4) as pool:
        boxes = [b for bs in pool.map(one, range(len(READINGS))) for b in bs]
    lines = [Line(b.text, (b.x1 + b.x2) / 2, (b.y1 + b.y2) / 2) for b in merge(boxes)]
    return sorted(lines, key=lambda e: (round(e.y, 2), e.x))


def match(text: str, lines: list[Line]) -> list[Line]:
    """Whole-line matches win over partial ones. Case, spaces and punctuation are ignored."""
    n = norm(text)
    if not n:
        return []
    return ([e for e in lines if norm(e.text) == n] or [e for e in lines if n in norm(e.text)]
            or [e for e in lines if len(n) > 7 and n[1:] == norm(e.text)])  # OCR sometimes drops a first letter
