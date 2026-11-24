"""Optional OCR backend for scanned PDFs, driven by an external CLI binary."""

import os
import subprocess
import tempfile
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError

PAGE_SEP = "<PAGE>"
DET = "<|det|>"
DET_END = "<|/det|>"
EOS = "<｜end▁of▁sentence｜>"


class OcrError(Exception):
    pass


def _bin() -> str | None:
    path = os.environ.get("ELEARN_OCR_BIN")
    if path and os.path.isfile(path) and os.access(path, os.X_OK):
        return path
    return None


def available() -> bool:
    return _bin() is not None


def clean_output(raw: str) -> list[str]:
    """One cleaned string per page, port of the upstream Swift parser."""
    raw = raw.replace(EOS, "")
    pages = raw.split(PAGE_SEP)
    if pages and not pages[0].strip():  # leading section before the first <PAGE> is dropped
        pages = pages[1:]
    out = []
    for page in pages:
        blocks = []
        for part in page.split(DET)[1:]:
            # like upstream: a header without its closing tag has no content
            content = part.split(DET_END, 1)[1] if DET_END in part else ""
            content = content.strip()
            if content:
                blocks.append(content)
        if not blocks and page.strip():
            blocks = [page.strip()]
        out.append("\n\n".join(blocks))
    return out


def looks_scanned(path, sample: int = 5) -> bool:
    reader = PdfReader(str(path))
    total = len(reader.pages)
    if total == 0:
        return False
    n = min(sample, total)
    chars = 0
    for i in range(n):
        try:
            text = reader.pages[i].extract_text() or ""
        except PyPdfError:
            text = ""
        chars += len("".join(text.split()))
    return chars / n < 40


def ocr_pdf(path, first_page: int = 1, pages: int | None = None, batch: int = 8) -> str:
    bin = _bin()
    if bin is None:
        raise OcrError("ocr is not configured: set ELEARN_OCR_BIN")
    if first_page < 1 or batch < 1 or pages == 0:
        raise ValueError("first_page must be >= 1, batch >= 1, pages != 0")
    total = len(PdfReader(str(path)).pages)
    if first_page > total:
        raise ValueError(f"first_page {first_page} is past the end: pdf has {total} pages")
    last = min(total, first_page - 1 + (pages or total))
    cache_dir = Path(str(path) + ".ocr")
    cache_dir.mkdir(exist_ok=True)
    model = os.environ.get("ELEARN_OCR_MODEL", "hub")
    cache_env = os.environ.get("ELEARN_OCR_CACHE")
    sections = []
    k = first_page
    while k <= last:
        n = min(batch, last - k + 1)
        cache_file = cache_dir / f"p{k:04d}-p{k + n - 1:04d}.md"
        if not cache_file.exists():
            fd, tmp_name = tempfile.mkstemp(dir=cache_dir, suffix=".tmp")
            os.close(fd)
            tmp = Path(tmp_name)
            cmd = [
                bin,
                model,
                str(path),
                "--first-page",
                str(k),
                "--pages",
                str(n),
                "--out",
                str(tmp),
            ]
            if cache_env:
                cmd += ["--cache", cache_env]
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300 + 120 * n)
            except subprocess.TimeoutExpired as err:
                tmp.unlink(missing_ok=True)
                raise OcrError(f"ocr timed out on pages {k}-{k + n - 1}") from err
            if proc.returncode != 0:
                tmp.unlink(missing_ok=True)
                tail = (proc.stdout + proc.stderr)[-300:]
                raise OcrError(f"ocr failed on pages {k}-{k + n - 1}: {tail}")
            # mkstemp made the file already, so an empty file means the tool wrote nothing
            if not tmp.exists() or tmp.stat().st_size == 0:
                tmp.unlink(missing_ok=True)
                raise OcrError(f"ocr produced no output for pages {k}-{k + n - 1}")
            tmp.rename(cache_file)
        pages_text = clean_output(cache_file.read_text(encoding="utf-8"))
        if len(pages_text) == n:
            per_page = [f"## page {k + i}\n\n{text}" for i, text in enumerate(pages_text)]
            sections.append("\n\n".join(per_page))
        else:
            sections.append(f"## pages {k}-{k + n - 1}\n\n" + "\n\n".join(pages_text))
        k += n
    return "\n\n".join(sections)
