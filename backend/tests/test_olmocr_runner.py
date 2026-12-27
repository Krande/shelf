"""olmocr_runner's own behaviour: what counts as a failed run.

``ocr_page`` is faked, so these need neither a GPU nor the model; the
PDFs are real and go through PyMuPDF. Loading the model is tested with
stand-ins for torch and transformers, which this environment doesn't have.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import fitz
import pytest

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
