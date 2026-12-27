"""olmocr_runner's own behaviour: what counts as a failed run.

``ocr_page`` is faked, so these need neither a GPU nor the model; the
PDFs are real and go through PyMuPDF. Loading the model is tested with
stand-ins for torch and transformers, which this environment doesn't have.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import fitz
import pytest

from shelf.worker import olmocr
from shelf.worker import olmocr_runner as runner


def _pdf(path: Path, pages: int) -> Path:
    doc = fitz.open()
    for _ in range(pages):
        doc.new_page()
    doc.save(str(path))
    doc.close()
    return path


def _fake_ocr(
    monkeypatch: pytest.MonkeyPatch, page_text: Callable[[int], str]
) -> None:
    def fake(
        _model: object,
        _processor: object,
        _device: object,
        _path: str,
        page_num: int,
        _existing: str = "",
    ) -> str:
        return page_text(page_num)

    monkeypatch.setattr(runner, "ocr_page", fake)


def _texts(path: Path) -> list[str]:
    doc = fitz.open(str(path))
    try:
        return [page.get_text().strip() for page in doc]
    finally:
        doc.close()


def test_every_page_failing_is_an_error_without_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(page_num: int) -> str:
        raise RuntimeError(f"out of memory\non page {page_num}")

    _fake_ocr(monkeypatch, fail)
    out = tmp_path / "out.pdf"

    with pytest.raises(SystemExit) as exc:
        runner.process_pdf(
            None, None, None, _pdf(tmp_path / "in.pdf", 3), out
        )

    assert exc.value.code == 1
    assert not out.exists()
    # The last line names the reason: the worker reports the log's tail.
    last = capsys.readouterr().err.splitlines()[-1]
    assert last == (
        "olmocr_runner: all 3 pages failed; first error: "
        "RuntimeError: out of memory on page 1"
    )


def test_some_pages_failing_keeps_the_rest_and_reports_which(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def text(page_num: int) -> str:
        if page_num in (2, 4, 5, 6):
            raise RuntimeError("boom")
        return f"page {page_num}"

    _fake_ocr(monkeypatch, text)
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, _pdf(tmp_path / "in.pdf", 6), out)

    assert _texts(out) == ["page 1", "", "page 3", "", "", ""]
    assert capsys.readouterr().err.splitlines()[-1] == (
        "olmocr_runner: 4 of 6 pages failed: 2, 4-6"
    )


def test_empty_pages_are_not_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _fake_ocr(monkeypatch, lambda _page: "")
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, _pdf(tmp_path / "in.pdf", 2), out)

    assert _texts(out) == ["", ""]
    assert "failed" not in capsys.readouterr().err


def test_one_empty_page_among_failures_is_a_partial_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def text(page_num: int) -> str:
        if page_num == 1:
            return ""
        raise RuntimeError("boom")

    _fake_ocr(monkeypatch, text)
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, _pdf(tmp_path / "in.pdf", 2), out)

    assert out.exists()
    assert "1 of 2 pages failed: 2" in capsys.readouterr().err


def test_pdf_without_pages_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    inp = tmp_path / "in.pdf"
    inp.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
        b"trailer<</Root 1 0 R/Size 3>>\n%%EOF\n"
    )
    out = tmp_path / "out.pdf"

    with pytest.raises(SystemExit) as exc:
        runner.process_pdf(None, None, None, inp, out)

    assert exc.value.code == 1
    assert not out.exists()
    assert "has no pages" in capsys.readouterr().err


def test_unwritable_output_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_ocr(monkeypatch, lambda _page: "text")

    with pytest.raises(Exception, match="missing"):
        runner.process_pdf(
            None,
            None,
            None,
            _pdf(tmp_path / "in.pdf", 1),
            tmp_path / "missing" / "out.pdf",
        )


def test_model_load_failure_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_model(_profile: object) -> object:
        raise OSError("weights not found")

    monkeypatch.setattr(runner, "detect_hardware", lambda: {})
    monkeypatch.setattr(runner, "build_profile", lambda _hw: {})
    monkeypatch.setattr(runner, "load_model", no_model)
    out = tmp_path / "out.pdf"
    monkeypatch.setattr(
        sys, "argv", ["runner", str(_pdf(tmp_path / "in.pdf", 1)), str(out)]
    )

    with pytest.raises(OSError, match="weights not found"):
        runner.main()
    assert not out.exists()


@pytest.mark.parametrize(
    ("capability", "vram_mb", "model_id", "quantized"),
    [
        ("8.6", 24000, "allenai/olmOCR-2-7B-1025-FP8", False),
        ("8.6", 8000, "allenai/olmOCR-2-7B-1025", True),
        ("6.1", 11000, "allenai/olmOCR-2-7B-1025", True),
    ],
)
def test_every_profile_loads_safetensors_only(
    monkeypatch: pytest.MonkeyPatch,
    capability: str,
    vram_mb: int,
    model_id: str,
    quantized: bool,
) -> None:
    """Pickle weights would go through torch.load, which can run code."""
    transformers = MagicMock()
    from_pretrained = (
        transformers.Qwen2_5_VLForConditionalGeneration.from_pretrained
    )
    model = from_pretrained.return_value.eval.return_value
    model.parameters.side_effect = lambda: iter([SimpleNamespace(device="cuda:0")])
    monkeypatch.setitem(sys.modules, "torch", MagicMock())
    monkeypatch.setitem(sys.modules, "transformers", transformers)

    profile = runner.build_profile(
        {"gpu_compute_capability": capability, "gpu_vram_mb": vram_mb}
    )
    runner.load_model(profile)

    from_pretrained.assert_called_once()
    assert from_pretrained.call_args.args == (model_id,)
    kwargs = from_pretrained.call_args.kwargs
    assert kwargs["use_safetensors"] is True
    assert ("quantization_config" in kwargs) is quantized


# ── The text layer ──────────────────────────────────────────────────────────

# Thai, for which MuPDF embeds a small OpenType font: the inputs' own font.
_EMBEDDED_TEXT = "\u0e2a\u0e27\u0e19"
_CHINESE = ["第一页 文字", "第二张 图纸", "第三节 说明"]


def _embedded_font() -> bytes:
    """The bytes of a whole font, as MuPDF embeds it."""
    doc = fitz.open()
    page = doc.new_page()
    writer = fitz.TextWriter(page.rect)
    writer.append((10, 10), _EMBEDDED_TEXT, font=fitz.Font("helv"))
    writer.write_text(page)
    (font,) = [f for f in page.get_fonts() if f[1] == "otf"]
    data: bytes = doc.extract_font(font[0])[-1]
    doc.close()
    return data


def _pdf_with_text(path: Path, pages: int = 1) -> Path:
    """Visible text in helv and in an embedded font, and a hidden layer."""
    font = _embedded_font()
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page()
        page.draw_rect(fitz.Rect(5, 5, 60, 30), color=(1, 0, 0), fill=(1, 1, 0))
        page.insert_text((72, 100), "visible words", fontsize=20)
        page.insert_font(fontname="Own", fontbuffer=font)
        page.insert_text((72, 200), _EMBEDDED_TEXT, fontname="Own", fontsize=30)
        page.insert_text((72, 100), "old layer", fontsize=20, render_mode=3)
    doc.save(str(path))
    doc.close()
    return path


def _pixels(path: Path) -> list[bytes]:
    doc = fitz.open(str(path))
    try:
        return [page.get_pixmap(dpi=100).samples for page in doc]
    finally:
        doc.close()


def _spans(path: Path) -> list[list[tuple[str, int, float]]]:
    """Text, render mode and size of each span, by page."""
    doc = fitz.open(str(path))
    try:
        return [
            [
                ("".join(chr(c[0]) for c in s["chars"]), s["type"], s["size"])
                for s in page.get_texttrace()
            ]
            for page in doc
        ]
    finally:
        doc.close()


def _embedded_fonts(path: Path) -> dict[str, bytes]:
    doc = fitz.open(str(path))
    try:
        return {
            f[3]: doc.extract_font(f[0])[-1]
            for page in doc
            for f in page.get_fonts()
            if f[1] in ("otf", "ttf")
        }
    finally:
        doc.close()


def test_new_text_is_in_the_hidden_render_mode_and_paints_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inp = _pdf_with_text(tmp_path / "in.pdf", 2)
    lines = {1: "first line\nsecond 文字 line", 2: "αβγ → ✓"}
    _fake_ocr(monkeypatch, lambda page: lines[page])
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, inp, out)

    for before, after in zip(_spans(inp), _spans(out), strict=True):
        assert after[: len(before)] == before
        new = after[len(before) :]
        assert new
        # The runner's own text is written at size 1.
        assert {(mode, size) for _, mode, size in new} == {(3, 1.0)}
    assert _pixels(out) == _pixels(inp)


def test_chinese_text_does_not_embed_the_whole_fallback_font(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_ocr(monkeypatch, lambda page: _CHINESE[page - 1])
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, _pdf(tmp_path / "in.pdf", 3), out)

    assert out.stat().st_size < 500_000
    assert _texts(out) == _CHINESE
    # A subset's name says so, and every glyph the text uses is in it.
    ((name, data),) = _embedded_fonts(out).items()
    assert re.match(r"[A-Z]{6}\+", name)
    font = fitz.Font(fontbuffer=data)
    for char in "".join(_CHINESE).replace(" ", ""):
        box = font.glyph_bbox(ord(char))
        assert not box.is_empty, char


def test_glyphs_are_kept_when_a_form_uses_the_same_font_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A form on the page has resources of its own, so a font in it can have
    the name that the new font gets on the page."""
    source = fitz.open()
    writer = fitz.TextWriter(source.new_page().rect)
    writer.append((72, 100), _EMBEDDED_TEXT, font=fitz.Font("helv"))
    writer.write_text(source[0])
    doc = fitz.open()
    doc.new_page().show_pdf_page(doc[0].rect, source, 0)
    inp = tmp_path / "in.pdf"
    doc.save(str(inp))
    doc.close()
    _fake_ocr(monkeypatch, lambda _page: "文字")
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, inp, out)

    result = fitz.open(str(out))
    names = [f[4] for f in result[0].get_fonts()]
    result.close()
    assert len(names) == 2 and len(set(names)) == 1
    (before,) = _embedded_fonts(inp).items()
    fonts = _embedded_fonts(out)
    assert before in fonts.items()
    (data,) = [d for name, d in fonts.items() if name != before[0]]
    assert len(data) < 1_000_000
    font = fitz.Font(fontbuffer=data)
    assert not any(font.glyph_bbox(ord(c)).is_empty for c in "文字")


def test_input_text_and_fonts_are_left_as_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inp = _pdf_with_text(tmp_path / "in.pdf")
    _fake_ocr(monkeypatch, lambda _page: "new 文字")
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, inp, out)

    text = _texts(out)[0]
    for part in ("visible words", _EMBEDDED_TEXT, "old layer", "new 文字"):
        assert part in text
    (before,) = _embedded_fonts(inp).items()
    # Whole and under its own name: the input may need more of its glyphs
    # than the pages show, to fill in a form field for one.
    assert before in _embedded_fonts(out).items()
    assert _pixels(out) == _pixels(inp)


def test_failing_subsetting_still_saves_every_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(_data: bytes, _glyphs: set[int]) -> bytes:
        raise ValueError("7 of 9 tables\n   3 bad")

    monkeypatch.setattr(runner, "_subset_font_file", fail)
    _fake_ocr(monkeypatch, lambda page: _CHINESE[page - 1])
    out = tmp_path / "out.pdf"

    runner.process_pdf(None, None, None, _pdf(tmp_path / "in.pdf", 3), out)

    assert _texts(out) == _CHINESE
    last = capsys.readouterr().err.splitlines()[-1]
    assert last == (
        "olmocr_runner: saving with whole fonts, subsetting failed: "
        "ValueError: 7 of 9 tables 3 bad"
    )
    for pattern in (
        olmocr._FAILED_PAGES_RE,
        olmocr._PAGE_LINE_RE,
        olmocr._TOTAL_LINE_RE,
    ):
        assert not pattern.match(last)


def test_no_subsetting_without_new_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subset = MagicMock()
    monkeypatch.setattr(runner, "_subset_new_fonts", subset)
    _fake_ocr(monkeypatch, lambda _page: " \n")

    runner.process_pdf(
        None, None, None, _pdf(tmp_path / "in.pdf", 2), tmp_path / "out.pdf"
    )

    subset.assert_not_called()


@pytest.mark.skipif(
    importlib.util.find_spec("ocrmypdf") is None
    or not all(shutil.which(tool) for tool in ("tesseract", "gs")),
    reason="needs ocrmypdf, tesseract and ghostscript",
)
def test_redo_ocr_removes_the_new_text_and_keeps_the_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_ocr(monkeypatch, lambda _page: "zebra 文字")
    out = tmp_path / "out.pdf"
    runner.process_pdf(
        None, None, None, _pdf_with_text(tmp_path / "in.pdf"), out
    )
    assert "zebra" in _texts(out)[0]
    redone = tmp_path / "redone.pdf"

    subprocess.run(
        [
            sys.executable,
            "-m",
            "ocrmypdf",
            "--redo-ocr",
            "--output-type=pdf",
            "--optimize=0",
            "--language=eng",
            str(out),
            str(redone),
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )

    text = _texts(redone)[0]
    assert "zebra" not in text
    assert "文字" not in text
    assert "visible words" in text
    assert _EMBEDDED_TEXT in text
