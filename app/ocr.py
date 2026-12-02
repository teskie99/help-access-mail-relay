"""OCR and page rendering for scanned attachments.

Uses the Tesseract and Poppler (pdftoppm) programs installed in the container. Nothing is sent to any outside
service: the attachment never leaves your server. The file is treated as hostile: every external program runs
with a time limit, page size is capped when rendering, and no shell is ever involved.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

OCR_ENABLED = os.environ.get("OCR_ENABLED", "1") != "0"
OCR_LANGS = os.environ.get("OCR_LANGS", "eng")
OCR_MAX_PAGES = int(os.environ.get("OCR_MAX_PAGES", "30"))          # most pages OCR'd per file
OCR_TOTAL_SECONDS = int(os.environ.get("OCR_TOTAL_SECONDS", "150"))  # time budget per file
OCR_PAGE_SECONDS = int(os.environ.get("OCR_PAGE_SECONDS", "60"))     # time limit per page
OCR_RENDER_PX = int(os.environ.get("OCR_RENDER_PX", "3300"))         # long side; about 300 DPI on Letter
OCR_MIN_CONFIDENCE = float(os.environ.get("OCR_MIN_CONFIDENCE", "60"))
VISION_RENDER_PX = int(os.environ.get("VISION_RENDER_PX", "1500"))
VISION_MAX_PAGES = int(os.environ.get("VISION_MAX_PAGES", "4"))      # page pictures returned per call

_gate = threading.Semaphore(int(os.environ.get("OCR_CONCURRENCY", "1")))  # OCR is heavy: one file at a time
_cache: OrderedDict[tuple[str, int, str], tuple[str, float]] = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_MAX_PAGES = 200


class OcrError(Exception):
    """A failure with a message that is safe to show to Claude."""


def available() -> bool:
    return OCR_ENABLED and bool(shutil.which("tesseract")) and bool(shutil.which("pdftoppm"))


def can_render() -> bool:
    return bool(shutil.which("pdftoppm"))


def _exec(cmd: list[str], timeout: int) -> subprocess.CompletedProcess:
    env = {**os.environ, "OMP_THREAD_LIMIT": "1"}
    return subprocess.run(cmd, capture_output=True, timeout=timeout, env=env, check=False)  # noqa: S603


def _parse_tsv(tsv: str) -> tuple[str, float]:
    """Rebuild reading-order text from Tesseract TSV output and return (text, mean word confidence 0-100)."""
    lines: list[list[str]] = []
    order: list[tuple[str, str, str]] = []
    index: dict[tuple[str, str, str], int] = {}
    confs: list[float] = []
    for row in tsv.splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or c[0] != "5":
            continue
        word = c[11].strip()
        if not word:
            continue
        key = (c[2], c[3], c[4])  # block, paragraph, line
        if key not in index:
            index[key] = len(lines)
            order.append(key)
            lines.append([])
        lines[index[key]].append(word)
        try:
            conf = float(c[10])
        except ValueError:
            continue
        if conf >= 0:
            confs.append(conf)
    out, prev = [], None
    for key, words in zip(order, lines):
        if prev is not None and key[:2] != prev[:2]:
            out.append("")  # blank line between paragraphs and blocks
        out.append(" ".join(words))
        prev = key
    return "\n".join(out), (sum(confs) / len(confs) if confs else 0.0)


def ocr_file(path: Path, timeout: int | None = None) -> tuple[str, float]:
    """OCR one image file on disk. Returns (text, mean confidence)."""
    try:
        r = _exec(["tesseract", str(path), "stdout", "-l", OCR_LANGS, "--psm", "3", "tsv"], timeout or OCR_PAGE_SECONDS)
    except subprocess.TimeoutExpired:
        raise OcrError("Text recognition took too long on this page.") from None
    if r.returncode != 0:
        raise OcrError("Text recognition failed on this page.")
    return _parse_tsv(r.stdout.decode("utf-8", errors="replace"))


def ocr_image_bytes(data: bytes, suffix: str) -> tuple[str, float]:
    with _gate, tempfile.TemporaryDirectory(prefix="ocr-") as d:
        p = Path(d) / f"in{suffix}"
        p.write_bytes(data)
        return ocr_file(p)


def _render(pdf: Path, page: int, px: int, fmt: str, outdir: Path) -> Path:
    prefix = outdir / f"p{page}"
    cmd = ["pdftoppm", "-f", str(page), "-l", str(page), "-scale-to", str(px), "-" + fmt]
    if fmt == "jpeg":
        cmd += ["-jpegopt", "quality=80"]
    cmd += [str(pdf), str(prefix)]
    try:
        r = _exec(cmd, OCR_PAGE_SECONDS)
    except subprocess.TimeoutExpired:
        raise OcrError(f"Page {page} took too long to render.") from None
    if r.returncode != 0:
        raise OcrError(f"Page {page} could not be rendered.")
    found = sorted(outdir.glob(f"p{page}-*.{'jpg' if fmt == 'jpeg' else fmt}"))
    if not found:
        raise OcrError(f"Page {page} could not be rendered.")
    return found[0]


def render_pdf_pages(data: bytes, first: int, count: int, total_pages: int) -> list[tuple[int, bytes]]:
    """Render pages as JPEG pictures for Claude to look at. Returns [(page_number, jpeg_bytes)]."""
    last = min(total_pages, first + max(1, count) - 1)
    pages: list[tuple[int, bytes]] = []
    with tempfile.TemporaryDirectory(prefix="render-") as d:
        pdf = Path(d) / "in.pdf"
        pdf.write_bytes(data)
        for page in range(max(1, first), last + 1):
            try:
                pages.append((page, _render(pdf, page, VISION_RENDER_PX, "jpeg", Path(d)).read_bytes()))
            except OcrError:
                continue
    return pages


def ocr_pdf_pages(data: bytes, pages: list[int]) -> tuple[dict[int, str], float, list[int]]:
    """OCR the given 1-based pages of a PDF.

    Returns (text by page, mean confidence over the words read, pages that were skipped for time or errors).
    Results are cached in memory by file checksum, so reading the same attachment twice does not repeat the work.
    """
    sha = hashlib.sha256(data).hexdigest()
    texts: dict[int, str] = {}
    weighted = 0.0
    words = 0
    todo: list[int] = []
    with _cache_lock:
        for p in pages:
            hit = _cache.get((sha, p, OCR_LANGS))
            if hit is not None:
                _cache.move_to_end((sha, p, OCR_LANGS))
                texts[p] = hit[0]
                n = len(hit[0].split())
                weighted += hit[1] * n
                words += n
            else:
                todo.append(p)
    skipped: list[int] = []
    if todo:
        with _gate:
            started = time.monotonic()
            with tempfile.TemporaryDirectory(prefix="ocr-") as d:
                pdf = Path(d) / "in.pdf"
                pdf.write_bytes(data)
                for p in todo:
                    if time.monotonic() - started > OCR_TOTAL_SECONDS:
                        skipped.append(p)
                        continue
                    try:
                        img = _render(pdf, p, OCR_RENDER_PX, "png", Path(d))
                        text, conf = ocr_file(img)
                    except OcrError:
                        skipped.append(p)
                        continue
                    finally:
                        for f in Path(d).glob(f"p{p}-*"):
                            f.unlink(missing_ok=True)
                    texts[p] = text
                    n = len(text.split())
                    weighted += conf * n
                    words += n
                    with _cache_lock:
                        _cache[(sha, p, OCR_LANGS)] = (text, conf)
                        while len(_cache) > _CACHE_MAX_PAGES:
                            _cache.popitem(last=False)
    return texts, (weighted / words if words else 0.0), skipped



def looks_unreliable(text: str, confidence: float) -> bool:
    """True when OCR found almost nothing, or was unsure of what it found."""
    return len(text.strip()) < 40 or confidence < OCR_MIN_CONFIDENCE
