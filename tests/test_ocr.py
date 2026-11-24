import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter

from elearn_mcp import ocr
from elearn_mcp.ocr import OcrError, available, clean_output, looks_scanned, ocr_pdf


def make_pdf(tmp_path: Path, pages: int) -> Path:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    path = tmp_path / "doc.pdf"
    with path.open("wb") as f:
        writer.write(f)
    return path


def fake_run(raw: str, calls: list):
    def run(cmd, **kwargs):
        calls.append(cmd)
        out = cmd[cmd.index("--out") + 1]
        Path(out).write_text(raw)
        return subprocess.CompletedProcess(cmd, 0, stdout="progress line\n", stderr="")

    return run


RAW_TWO = (
    "\n<PAGE>"
    "<|det|>a [0, 0, 1, 1]<|/det|>hello<｜end▁of▁sentence｜>\n"
    "<|det|>b [2, 2, 3, 3]<|/det|>world\n"
    "<PAGE>plain page text"
)


class TestCleanOutput:
    def test_det_blocks(self):
        raw = "<PAGE><|det|>a [0,0,1,1]<|/det|>hello\n<|det|>b [2,2,3,3]<|/det|>world"
        assert clean_output(raw) == ["hello\n\nworld"]

    def test_no_det_page(self):
        assert clean_output("<PAGE>plain page text") == ["plain page text"]

    def test_leading_blank_section_dropped(self):
        assert clean_output("<PAGE>text") == ["text"]
        assert clean_output("   \n<PAGE>text") == ["text"]

    def test_eos_removed(self):
        assert clean_output("<PAGE><|det|>a<|/det|>hi<｜end▁of▁sentence｜> there") == ["hi there"]

    def test_empty_page_kept(self):
        assert clean_output("<PAGE>\n<PAGE>text") == ["", "text"]

    def test_two_pages(self):
        assert clean_output(RAW_TWO) == ["hello\n\nworld", "plain page text"]


class TestAvailable:
    def test_unset(self, monkeypatch):
        monkeypatch.delenv("ELEARN_OCR_BIN", raising=False)
        assert available() is False

    def test_missing_file(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ELEARN_OCR_BIN", str(tmp_path / "nope"))
        assert available() is False

    def test_not_executable(self, monkeypatch, tmp_path):
        p = tmp_path / "bin"
        p.write_text("#!/bin/sh\n")
        p.chmod(0o644)
        monkeypatch.setenv("ELEARN_OCR_BIN", str(p))
        assert available() is False

    def test_executable(self, monkeypatch, tmp_path):
        p = tmp_path / "bin"
        p.write_text("#!/bin/sh\n")
        p.chmod(0o755)
        monkeypatch.setenv("ELEARN_OCR_BIN", str(p))
        assert available() is True


class TestLooksScanned:
    def test_blank_pages(self, tmp_path):
        assert looks_scanned(make_pdf(tmp_path, 3)) is True

    def test_text_pages(self, monkeypatch, tmp_path):
        class FakeReader:
            def __init__(self, path):
                self.pages = [SimpleNamespace(extract_text=lambda: "x" * 200)] * 3

        monkeypatch.setattr(ocr, "PdfReader", FakeReader)
        assert looks_scanned(tmp_path / "doc.pdf") is False

    def test_zero_pages(self, monkeypatch):
        class FakeReader:
            def __init__(self, path):
                self.pages = []

        monkeypatch.setattr(ocr, "PdfReader", FakeReader)
        assert looks_scanned("doc.pdf") is False

    def test_error_counts_as_zero(self, monkeypatch, tmp_path):
        from pypdf.errors import PyPdfError

        def boom():
            raise PyPdfError("x")

        class FakeReader:
            def __init__(self, path):
                self.pages = [SimpleNamespace(extract_text=boom)] * 2

        monkeypatch.setattr(ocr, "PdfReader", FakeReader)
        assert looks_scanned(tmp_path / "doc.pdf") is True


class TestOcrPdf:
    def setup_method(self, method):
        self.calls = []

    def patch(self, monkeypatch, tmp_path, raw=RAW_TWO, rc=0, timeout=False):
        bin = tmp_path / "bin"
        bin.write_text("#!/bin/sh\n")
        bin.chmod(0o755)
        monkeypatch.setenv("ELEARN_OCR_BIN", str(bin))
        monkeypatch.setenv("ELEARN_OCR_MODEL", "mymodel")

        def run(cmd, **kwargs):
            self.calls.append(cmd)
            if timeout:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            out = cmd[cmd.index("--out") + 1]
            Path(out).write_text(raw)
            return subprocess.CompletedProcess(cmd, rc, stdout="progress\n", stderr="boom\n")

        monkeypatch.setattr(ocr.subprocess, "run", run)

    def test_not_configured(self, monkeypatch, tmp_path):
        monkeypatch.delenv("ELEARN_OCR_BIN", raising=False)
        with pytest.raises(OcrError, match="ocr is not configured: set ELEARN_OCR_BIN"):
            ocr_pdf(tmp_path / "doc.pdf")

    def test_bad_args(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path)
        pdf = make_pdf(tmp_path, 2)
        with pytest.raises(ValueError):
            ocr_pdf(pdf, first_page=0)
        with pytest.raises(ValueError):
            ocr_pdf(pdf, batch=0)
        with pytest.raises(ValueError):
            ocr_pdf(pdf, pages=0)

    def test_first_page_past_end(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path)
        pdf = make_pdf(tmp_path, 3)
        with pytest.raises(ValueError, match="has 3 pages"):
            ocr_pdf(pdf, first_page=4)

    def test_command_line(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path)
        monkeypatch.setenv("ELEARN_OCR_CACHE", "/cache")
        pdf = make_pdf(tmp_path, 2)
        result = ocr_pdf(pdf)
        cmd = self.calls[0]
        assert len(self.calls) == 1
        assert cmd[:7] == [
            str(tmp_path / "bin"),
            "mymodel",
            str(pdf),
            "--first-page",
            "1",
            "--pages",
            "2",
        ]
        assert cmd[7] == "--out"
        assert cmd[8].startswith(str(Path(pdf).with_suffix(".pdf.ocr") / ""))
        assert cmd[8].endswith(".tmp")
        assert cmd[9:] == ["--cache", "/cache"]
        assert result == "## page 1\n\nhello\n\nworld\n\n## page 2\n\nplain page text"

    def test_batching(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path)
        pdf = make_pdf(tmp_path, 10)
        ocr_pdf(pdf, batch=4)
        ranges = [(c[c.index("--first-page") + 1], c[c.index("--pages") + 1]) for c in self.calls]
        assert ranges == [("1", "4"), ("5", "4"), ("9", "2")]

    def test_cache_reuse(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path)
        pdf = make_pdf(tmp_path, 2)
        ocr_pdf(pdf)
        assert len(self.calls) == 1
        ocr_pdf(pdf)
        assert len(self.calls) == 1

    def test_page_count_mismatch(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path, raw="<PAGE>only one page")
        pdf = make_pdf(tmp_path, 2)
        result = ocr_pdf(pdf)
        assert result == "## pages 1-2\n\nonly one page"

    def test_nonzero_exit(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path, rc=1)
        pdf = make_pdf(tmp_path, 2)
        with pytest.raises(OcrError, match="boom"):
            ocr_pdf(pdf)

    def test_timeout(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path, timeout=True)
        pdf = make_pdf(tmp_path, 2)
        with pytest.raises(OcrError, match="ocr timed out on pages 1-2"):
            ocr_pdf(pdf)

    def test_no_temp_left_after_failure(self, monkeypatch, tmp_path):
        self.patch(monkeypatch, tmp_path, rc=1)
        pdf = make_pdf(tmp_path, 2)
        with pytest.raises(OcrError):
            ocr_pdf(pdf)
        leftovers = [p.name for p in (Path(pdf).with_suffix(".pdf.ocr")).iterdir()]
        assert leftovers == []


def test_det_header_without_closing_tag_has_no_content():
    assert clean_output("<PAGE><|det|>a [0,0,1,1] dangling<|det|>b [1,1,2,2]<|/det|>kept") == [
        "kept"
    ]


def test_empty_output_is_an_error_and_not_cached(tmp_path, monkeypatch):
    path = make_pdf(tmp_path, 2)
    tool = tmp_path / "ocr-tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setenv("ELEARN_OCR_BIN", str(tool))

    def run(cmd, **kwargs):  # exits 0 but writes nothing
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ocr.subprocess, "run", run)
    with pytest.raises(OcrError, match="no output"):
        ocr_pdf(path)
    assert list(Path(str(path) + ".ocr").iterdir()) == []


def test_persian_output_round_trips_as_utf8(tmp_path, monkeypatch):
    path = make_pdf(tmp_path, 1)
    tool = tmp_path / "ocr-tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setenv("ELEARN_OCR_BIN", str(tool))

    def run(cmd, **kwargs):
        Path(cmd[cmd.index("--out") + 1]).write_text("<PAGE>درس هوش مصنوعی", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(ocr.subprocess, "run", run)
    assert ocr_pdf(path) == "## page 1\n\nدرس هوش مصنوعی"
