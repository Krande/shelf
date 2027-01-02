"""Images to PDF: memory, equivalence with MuPDF's own conversion, limits.

The reference for "the same PDF" is ``Document.convert_to_pdf`` for the
whole file at once. All images are made here.
"""

from __future__ import annotations

import asyncio
import io
import os
import random
import struct
import subprocess
import sys
import textwrap
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import fitz
import pytest
from PIL import Image, ImageDraw

from shelf.worker import image_pdf
from shelf.worker.image_pdf import ImageConversionError


def _page(number: int, mode: str = "RGB", size: tuple[int, int] = (120, 90)) -> Image.Image:
    """A page of blocks and speckles, another one for every number."""
    r = random.Random(number)
    im = Image.new("RGB", size, (250, 245, 235))
    draw = ImageDraw.Draw(im)
    for _ in range(40):
        x, y = r.randrange(size[0]), r.randrange(size[1])
        colour = (r.randrange(256), r.randrange(256), r.randrange(256))
        draw.rectangle([x, y, x + r.randrange(1, 20), y + r.randrange(1, 9)], fill=colour)
    if mode in ("LA", "RGBA"):
        im.putalpha(Image.linear_gradient("L").resize(size))
    if mode == "I;16":
        return Image.frombytes(mode, size, r.randbytes(size[0] * size[1] * 2))
    return im.convert(mode)


def _tiff(pages: list[Image.Image], **options: Any) -> bytes:
    out = io.BytesIO()
    pages[0].save(out, "TIFF", save_all=True, append_images=pages[1:], **options)
    return out.getvalue()


def _convert(tmp_path: Path, body: bytes, ext: str = ".tif") -> bytes:
    source, target = tmp_path / "upload", tmp_path / "converted.pdf"
    source.write_bytes(body)
    image_pdf.image_to_pdf(source, target, ext)
    # Nothing is left of the pages and parts.
    assert sorted(p.name for p in tmp_path.iterdir()) == ["converted.pdf", "upload"]
    return target.read_bytes()


def _images(doc: fitz.Document, page: fitz.Page) -> list[tuple[Any, ...]]:
    out = []
    for xref, smask, *about, _name, filters, _ in page.get_images(full=True):
        streams = [doc.xref_stream(x) for x in (xref, smask) if x]
        out.append((about, filters, streams))
    return out


def _assert_same(pdf: bytes, body: bytes, ext: str = ".tif") -> fitz.Document:
    with fitz.open(stream=body, filetype=ext[1:]) as src:
        reference = src.convert_to_pdf()
    got, want = fitz.open("pdf", pdf), fitz.open("pdf", reference)
    assert got.page_count == want.page_count
    for a, b in zip(got, want, strict=True):
        assert a.mediabox == b.mediabox
        assert a.rotation == b.rotation
        assert a.get_pixmap(dpi=96).samples == b.get_pixmap(dpi=96).samples
        # The stored pixels too, bit for bit.
        assert _images(got, a) == _images(want, b)
    assert len(pdf) < len(reference) * 1.1 + 2000 + 200 * got.page_count
    return got


# ── memory ───────────────────────────────────────────────────────────────

# Runs one conversion as the worker does, and prints the largest resident
# size of any process that took part, in KiB. Only the database, the
# store and the queue are stand-ins. Its own size is VmHWM, because
# ru_maxrss starts at the size of the process that started this one.
_MEASURE = """
import asyncio, resource, sys, uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
import obstore
from obstore.store import MemoryStore
from shelf.services import queue, storage
from shelf.worker import convert

store = storage._store = MemoryStore()
body = open(sys.argv[1], "rb").read()
obstore.put(store, "upload", body)
db = AsyncMock()
db.get_attachment.return_value = SimpleNamespace(
    uploaded_at=1, filename="scan.tif", content_type="image/tiff", storage_key="upload")
convert.get_db = lambda: db
queue.publish_extract = AsyncMock()
asyncio.run(convert.convert_attachment(uuid.uuid4()))
assert db.insert_derivation.await_count == 1
own = next(line for line in open("/proc/self/status") if line.startswith("VmHWM"))
print(max(int(own.split()[1]), resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_peak_memory_does_not_grow_with_the_number_of_pages(tmp_path: Path) -> None:
    size = (1240, 1754)
    peaks = []
    for count in (5, 40):
        path = tmp_path / f"{count}.tif"
        path.write_bytes(_tiff([_page(i, size=size) for i in range(count)], compression="tiff_lzw"))
        run = subprocess.run(
            [sys.executable, "-c", _MEASURE, str(path)], capture_output=True, text=True
        )
        assert run.returncode == 0, run.stderr
        peaks.append(int(run.stdout) // 1024)
    one_page = size[0] * size[1] * 3 / 2**20
    # 35 more pages are 217 MiB of pixels.
    assert peaks[1] - peaks[0] < 5 * one_page, peaks


# ── the same PDF as before ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("mode", "options"),
    [
        ("1", {"compression": "group4"}),
        ("1", {"compression": "group3"}),
        ("L", {"compression": "tiff_lzw"}),
        ("L", {"compression": "jpeg"}),
        ("P", {"compression": "tiff_adobe_deflate"}),
        ("RGB", {}),
        ("RGB", {"compression": "tiff_lzw", "tiffinfo": {317: 2}}),
        ("RGB", {"compression": "tiff_adobe_deflate"}),
        ("RGB", {"compression": "jpeg", "quality": 80}),
        ("RGB", {"compression": "packbits"}),
        ("YCbCr", {}),
        ("LAB", {}),
        ("CMYK", {"compression": "tiff_lzw"}),
        ("I;16", {}),
        ("LA", {}),
        ("RGBA", {"compression": "tiff_adobe_deflate"}),
    ],
    ids=lambda v: v if isinstance(v, str) else v.get("compression", "raw"),
)
def test_tiff_pages_are_the_same(tmp_path: Path, mode: str, options: dict[str, Any]) -> None:
    body = _tiff([_page(i, mode) for i in range(3)], dpi=(200, 200), **options)
    _assert_same(_convert(tmp_path, body), body)


def test_pages_keep_their_own_size_resolution_and_order(tmp_path: Path) -> None:
    shapes = [
        ((120, 90), (150, 150)),
        ((60, 200), (200, 100)),
        ((90, 90), (72, 300)),
        ((33, 47), None),
    ]
    parts = []
    for i, (size, dpi) in enumerate(shapes):
        page = _page(i, "RGB" if i % 2 else "1", size)
        page.encoderinfo = {"dpi": dpi} if dpi else {}
        parts.append(page)
    body = _tiff(parts)
    doc = _assert_same(_convert(tmp_path, body), body)
    assert [tuple(p.rect.br) for p in doc][1] == pytest.approx((60 * 72 / 200, 200 * 72 / 100))


@pytest.mark.parametrize("orientation", [1, 3, 6, 8])
@pytest.mark.parametrize("ext", [".tif", ".jpg"])
def test_orientation_tag(tmp_path: Path, ext: str, orientation: int) -> None:
    out = io.BytesIO()
    if ext == ".tif":
        _page(1).save(out, "TIFF", tiffinfo={274: orientation}, dpi=(150, 100))
    else:
        exif = Image.Exif()
        exif[274] = orientation
        _page(1).save(out, "JPEG", exif=exif, dpi=(150, 100))
    _assert_same(_convert(tmp_path, out.getvalue(), ext), out.getvalue(), ext)


@pytest.mark.parametrize(
    ("ext", "mode"),
    [
        *[(".png", m) for m in ("1", "L", "P", "RGB", "RGBA", "LA", "I;16")],
        *[(".jpg", m) for m in ("L", "RGB", "CMYK")],
        *[(".bmp", m) for m in ("1", "L", "RGB")],
        (".gif", "P"),
    ],
)
def test_single_images_are_the_same(tmp_path: Path, ext: str, mode: str) -> None:
    out = io.BytesIO()
    _page(2, mode).save(out, {".jpg": "JPEG"}.get(ext, ext[1:].upper()), dpi=(120, 120))
    _assert_same(_convert(tmp_path, out.getvalue(), ext), out.getvalue(), ext)


def test_animated_gif_gives_its_first_frame(tmp_path: Path) -> None:
    out = io.BytesIO()
    _page(0, "P").save(out, "GIF", save_all=True, append_images=[_page(1, "P"), _page(2, "P")])
    doc = _assert_same(_convert(tmp_path, out.getvalue(), ".gif"), out.getvalue(), ".gif")
    assert doc.page_count == 1


def test_bitmap_array(tmp_path: Path) -> None:
    """Several bitmaps in one BMP file. The pixel offsets in it count
    from the start of the file."""
    body = b""
    for i in range(3):
        out = io.BytesIO()
        _page(i, size=(40 + i, 30)).save(out, "BMP")
        bitmap = bytearray(out.getvalue())
        at = len(body) + 14
        struct.pack_into("<I", bitmap, 10, struct.unpack_from("<I", bitmap, 10)[0] + at)
        following = at + len(bitmap) if i < 2 else 0
        body += b"BA" + struct.pack("<IIHH", 14, following, 0, 0) + bitmap
    doc = _assert_same(_convert(tmp_path, body, ".bmp"), body, ".bmp")
    assert doc.page_count == 3


def test_content_decides_when_the_name_is_wrong(tmp_path: Path) -> None:
    out = io.BytesIO()
    _page(3).save(out, "PNG")
    _assert_same(_convert(tmp_path, out.getvalue(), ".tif"), out.getvalue(), ".tif")
    pdf = fitz.open()
    pdf.new_page(width=200, height=100)
    pdf.new_page(width=100, height=200)
    doc = fitz.open("pdf", _convert(tmp_path, pdf.tobytes(), ".png"))
    assert [tuple(p.rect.br) for p in doc] == [(200, 100), (100, 200)]


def test_pages_are_joined_in_order_and_equal_ones_stored_once(tmp_path: Path) -> None:
    numbers = [0, 1, 1, 2, 1, 3, *range(4, 19)]
    body = _tiff([_page(n, "L", (30, 20)) for n in numbers], compression="tiff_lzw")
    doc = _assert_same(_convert(tmp_path, body), body)
    assert doc.page_count == len(numbers)
    assert doc[1].get_images()[0][0] == doc[2].get_images()[0][0]


# ── limits and damage ────────────────────────────────────────────────────


def _tiff_header(width: int, height: int, **tags: int) -> bytes:
    """A TIFF page of that size, with no pixels to speak of."""
    entries = {256: width, 257: height, 258: 8, 259: 1, 262: 2, 273: 8, 277: 3, 278: height}
    entries |= {279: 8} | {int(k[1:]): v for k, v in tags.items()}
    out = struct.pack("<2sHIQH", b"II", 42, 16, 0, len(entries))
    for tag, value in sorted(entries.items()):
        out += struct.pack("<HHII", tag, 4, 1, value)
    return out + struct.pack("<I", 0)


def _sizes(body: bytes, tmp_path: Path) -> list[tuple[int, int, int]]:
    import mmap

    path = tmp_path / "header"
    path.write_bytes(body)
    with path.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        mupdf = fitz.mupdf
        raw = mupdf.python_buffer_data(data)
        kind = mupdf.fz_recognize_image_format(raw)
        return list(image_pdf._sizes(mupdf, kind, data, 1))


def test_the_limit_leaves_room_for_large_formats(tmp_path: Path) -> None:
    a0_400 = (13244, 18724)
    ((_, _, colour),) = _sizes(_tiff_header(*a0_400), tmp_path)
    assert colour == 13244 * 18724 * 6 <= image_pdf.MAX_PAGE_BYTES
    a0_600 = (19866, 28087)
    ((_, _, bilevel),) = _sizes(_tiff_header(*a0_600, t258=1, t262=0, t277=1), tmp_path)
    assert bilevel <= image_pdf.MAX_PAGE_BYTES
    ((_, _, colour),) = _sizes(_tiff_header(*a0_600), tmp_path)
    assert colour > image_pdf.MAX_PAGE_BYTES


def _png_header(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (1, 1)).save(out, "PNG")
    body = bytearray(out.getvalue())
    struct.pack_into(">II", body, 16, width, height)
    return bytes(body)


def _bmp_header(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (1, 1)).save(out, "BMP")
    body = bytearray(out.getvalue())
    struct.pack_into("<ii", body, 18, width, -height)
    return bytes(body)


@pytest.mark.parametrize(
    ("ext", "header"),
    [(".tif", _tiff_header), (".png", _png_header), (".bmp", _bmp_header)],
    ids=["tif", "png", "bmp"],
)
def test_a_page_that_is_too_large_is_refused(
    tmp_path: Path, ext: str, header: Callable[[int, int], bytes]
) -> None:
    with pytest.raises(ImageConversionError, match=r"is too large.* 40000 x 30000 pixels"):
        _convert(tmp_path, header(40000, 30000), ext)


def test_sizes_are_checked_before_any_page_is_decoded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(image_pdf, "MAX_PAGE_BYTES", 300 * 200 * 6)
    pages = [_page(0), _page(1, size=(300, 200)), _page(2, size=(301, 200)), _page(3)]
    monkeypatch.setattr(image_pdf, "_write_pages", lambda *_: pytest.fail("a page was decoded"))
    with pytest.raises(ImageConversionError, match=r"page 3 of 4 is too large.*301 x 200"):
        _convert(tmp_path, _tiff(pages))


def _offsets(body: bytes) -> list[int]:
    """Where the pages of a little-endian TIFF begin."""
    at, out = struct.unpack_from("<I", body, 4)[0], []
    while at:
        out.append(at)
        at = struct.unpack_from("<I", body, at + 2 + 12 * struct.unpack_from("<H", body, at)[0])[0]
    return out


def _set_tag(body: bytearray, page: int, tag: int, value: int) -> None:
    at = _offsets(body)[page]
    for i in range(struct.unpack_from("<H", body, at)[0]):
        if struct.unpack_from("<H", body, at + 2 + 12 * i)[0] == tag:
            struct.pack_into("<HII", body, at + 4 + 12 * i, 4, 1, value)


def test_a_damaged_page_fails_the_whole_file(tmp_path: Path) -> None:
    body = bytearray(_tiff([_page(i) for i in range(5)], strip_size=10**6))
    _set_tag(body, 2, 273, len(body) + 1000)  # its pixels are outside the file
    with pytest.raises(Exception, match="invalid strip offset"):
        fitz.open(stream=bytes(body), filetype="tif").convert_to_pdf()
    with pytest.raises(ImageConversionError, match=r"page 3 of 5: .*invalid strip offset"):
        _convert(tmp_path, bytes(body))


def test_a_page_with_missing_rows_is_kept(tmp_path: Path) -> None:
    """Pixel data that ends early leaves the rest of the page blank; the
    page and all others are there."""
    body = bytearray(
        _tiff([_page(i) for i in range(3)], compression="tiff_adobe_deflate", strip_size=10**6)
    )
    _set_tag(body, 1, 279, 200)
    doc = _assert_same(_convert(tmp_path, bytes(body)), bytes(body))
    assert doc.page_count == 3


@pytest.mark.parametrize("body", [b"", b"abc", b"II*\0" + b"\xff" * 20, b"x" * 50])
def test_a_file_that_is_no_image(tmp_path: Path, body: bytes) -> None:
    with pytest.raises(Exception, match=r"."):
        _convert(tmp_path, body)
    assert not (tmp_path / "converted.pdf").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a limit on file sizes")
@pytest.mark.parametrize(
    ("pages", "limit"), [(1, 20_000), (6, 100_000)], ids=["one page", "the joined file"]
)
def test_a_write_that_fails_is_a_failure(tmp_path: Path, pages: int, limit: int) -> None:
    """A limit on the size of a file stands in for a full disk. Six pages
    of 64 KiB each fit below it, but not the PDF of all of them."""
    size = (256, 256)
    noise = [Image.frombytes("L", size, random.Random(i).randbytes(65536)) for i in range(pages)]
    source, target = tmp_path / "upload", tmp_path / "converted.pdf"
    source.write_bytes(_tiff(noise))
    code = f"""
        import resource
        from shelf.worker import image_pdf
        resource.setrlimit(resource.RLIMIT_FSIZE, ({limit}, resource.RLIM_INFINITY))
        image_pdf.main()
    """
    run = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code), str(source), str(target), ".tif"],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    reason = run.stderr.strip().splitlines()[-1]
    assert "File too large" in reason or "disk may be full" in reason


# ── the child process ────────────────────────────────────────────────────


async def test_the_reason_reaches_the_worker(tmp_path: Path) -> None:
    source = tmp_path / "upload"
    source.write_bytes(_tiff_header(40000, 30000))
    reason = r"^the image is too large to convert: .* 1\.5 GiB$"
    with pytest.raises(ImageConversionError, match=reason):
        await image_pdf.convert_file(source, tmp_path / "out.pdf", ".tif")


def _replace_child(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    real = asyncio.create_subprocess_exec

    async def fake(*args: str, **kwargs: Any) -> Any:
        return await real(sys.executable, "-c", textwrap.dedent(code), *args[3:], **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake)


@pytest.mark.skipif(sys.platform == "win32", reason="needs signals")
async def test_a_killed_child_is_a_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_child(monkeypatch, "import os; os.kill(os.getpid(), 9)")
    with pytest.raises(ImageConversionError, match="killed by signal 9"):
        await image_pdf.convert_file(tmp_path / "a", tmp_path / "b", ".tif")


@pytest.mark.skipif(sys.platform == "win32", reason="needs /proc or signal 0")
async def test_cancelling_stops_the_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_child(
        monkeypatch,
        """
        import os, sys, time
        open(sys.argv[2] + ".tmp", "w").write(str(os.getpid()))
        os.rename(sys.argv[2] + ".tmp", sys.argv[2])
        time.sleep(60)
        """,
    )
    target = tmp_path / "pid"
    task = asyncio.create_task(image_pdf.convert_file(tmp_path / "a", target, ".tif"))
    until = time.monotonic() + 20
    while not target.exists() and time.monotonic() < until:  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    pid = int(target.read_text())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.skipif(sys.platform != "linux", reason="the cap works on Linux only")
def test_the_child_has_a_hard_memory_cap(tmp_path: Path) -> None:
    """For memory the headers don't announce: a failure, not a kill."""
    code = """
        import sys
        from shelf.worker import image_pdf
        image_pdf._PROCESS_BYTES = 400 * 2**20
        image_pdf.image_to_pdf = lambda *_: bytearray(600 * 2**20)
        image_pdf.main()
    """
    run = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code), "a", "b", ".tif"],
        capture_output=True,
        text=True,
    )
    assert run.returncode == 1
    assert run.stderr.strip() == "the file needs more memory than a conversion may use"


# ── through the worker ───────────────────────────────────────────────────


@pytest.fixture
def job(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Converts a body as the worker does, with stand-ins for the
    database, the store and the queue. ``tmp`` is where it may write."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import obstore
    from obstore.store import MemoryStore

    from shelf.services import queue, storage
    from shelf.worker import convert

    store, db, tmp = MemoryStore(), AsyncMock(), tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(storage, "_store", store)
    monkeypatch.setattr(convert, "get_db", lambda: db)
    monkeypatch.setattr(queue, "publish_extract", AsyncMock())
    monkeypatch.setattr("tempfile.tempdir", str(tmp))

    async def run(body: bytes) -> bytes:
        await obstore.put_async(store, "upload", body)
        db.get_attachment.return_value = SimpleNamespace(
            uploaded_at=1, filename="scan.tif", content_type="image/tiff", storage_key="upload"
        )
        await convert.convert_attachment(uuid.uuid4())
        key = db.insert_derivation.await_args.kwargs["storage_key"]
        return bytes(await (await obstore.get_async(store, key)).bytes_async())

    return SimpleNamespace(run=run, db=db, tmp=tmp)


async def test_worker_stores_the_pdf_and_removes_its_files(job: Any) -> None:
    body = _tiff([_page(i) for i in range(3)])
    _assert_same(await job.run(body), body)
    assert list(job.tmp.iterdir()) == []


async def test_worker_keeps_the_reason_and_removes_its_files(job: Any) -> None:
    with pytest.raises(ImageConversionError):
        await job.run(_tiff_header(40000, 30000))
    assert "too large to convert" in job.db.upsert_processing.await_args.args[1]["convert_error"]
    assert list(job.tmp.iterdir()) == []
    job.db.insert_derivation.assert_not_awaited()


@pytest.mark.skipif(sys.platform == "win32", reason="needs signals")
async def test_worker_removes_its_files_when_cancelled(
    job: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _replace_child(
        monkeypatch,
        """
        import sys, time
        open(sys.argv[2] + ".part", "w").close()
        time.sleep(60)
        """,
    )
    task = asyncio.create_task(job.run(_tiff([_page(0)])))
    until = time.monotonic() + 20
    while not list(job.tmp.glob("*/*.part")) and time.monotonic() < until:  # noqa: ASYNC110
        await asyncio.sleep(0.02)
    assert list(job.tmp.glob("*/*.part"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert list(job.tmp.iterdir()) == []


async def test_other_jobs_run_during_a_conversion(job: Any) -> None:
    """PyMuPDF holds the interpreter lock while it compresses, which takes
    a second or more for these pages."""
    size = (1240, 1754)
    few_levels = bytes(i & 15 for i in range(256))
    pages = [
        Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3).translate(few_levels))
        for _ in range(10)
    ]
    task = asyncio.create_task(job.run(_tiff(pages)))
    longest, last = 0.0, time.monotonic()
    while not task.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        longest, last = max(longest, now - last), now
    await task
    assert longest < 0.5
