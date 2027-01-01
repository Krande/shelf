"""Image file → PDF, one page per frame, in a process of its own.

``convert_file`` is what the convert worker calls. It runs this module
as a child process (``python -m shelf.worker.image_pdf IN OUT EXT``),
for three reasons: PyMuPDF holds the interpreter lock while it works, so
a thread would stall every other job of the worker; a child can be
stopped; and its memory is given back and can be capped.

Memory follows the largest page, not the number of pages. PyMuPDF's
``convert_to_pdf`` adds the uncompressed pixels of every page to one PDF
in memory and compresses them when it saves, at the end. Here the upload
is memory-mapped, each page is decoded, compressed and written to a file
before the next one, and the files are joined on disk. The PDF calls are
the ones ``convert_to_pdf`` makes, so a page comes out the same.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import math
import mmap
import os
import signal
import struct
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

log = logging.getLogger("shelf.worker.image_pdf")

# The most memory one page may need for its pixels. Decoding and writing
# a page takes about two uncompressed copies of it, so this is a colour
# page of 268 million pixels: A0 at 400 dpi (13,244 x 18,724) needs
# 1.39 GiB. The chart gives the whole worker 3 GiB, and other jobs run
# at the same time. There is no limit on the number of pages.
MAX_PAGE_BYTES = 1536 * 1024 * 1024

# A hard cap on the child's own memory, for what the estimate can't see
# (a header that lies, a file that isn't an image at all).
_PROCESS_BYTES = MAX_PAGE_BYTES + 512 * 1024 * 1024

_STDERR_CHARS = 8000


class ImageConversionError(RuntimeError):
    """The image can't be converted; the message says why."""


# ── the worker's side ────────────────────────────────────────────────────


async def convert_file(source: Path, target: Path, ext: str) -> None:
    """Convert ``source`` to a PDF at ``target``. Other files are written
    to the target's directory, which the caller removes.

    When cancelled, the child is stopped before this returns.
    """
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "shelf.worker.image_pdf",
        str(source),
        str(target),
        ext,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    assert proc.stderr is not None
    try:
        messages = await _tail(proc.stderr)
        rc = await proc.wait()
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
    if rc < 0:
        raise ImageConversionError(
            f"the conversion was killed by signal {-rc} ({signal.strsignal(-rc)}); "
            "the worker may have run out of memory"
        )
    if rc != 0:
        # The child prints its reason last, on one line.
        lines = messages.strip().splitlines() or [f"the conversion ended with code {rc}"]
        raise ImageConversionError(lines[-1])
    if messages.strip():
        log.warning("image conversion: %s", messages.strip())


async def _tail(stream: asyncio.StreamReader) -> str:
    """Read to the end, keeping only the last part: a damaged file can
    give a warning for every row."""
    kept = b""
    while chunk := await stream.read(4096):
        kept = (kept + chunk)[-_STDERR_CHARS:]
    return kept.decode("utf-8", "replace")


# ── the child's side ─────────────────────────────────────────────────────


def image_to_pdf(source: Path, target: Path, ext: str) -> None:
    import fitz

    mupdf = fitz.mupdf
    if source.stat().st_size == 0:
        raise ImageConversionError("the file is empty")
    with (
        source.open("rb") as f,
        mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):
        kind = mupdf.FZ_IMAGE_UNKNOWN
        if len(data) >= 8:
            kind = mupdf.fz_recognize_image_format(mupdf.python_buffer_data(data))
        if kind == mupdf.FZ_IMAGE_UNKNOWN:
            # Not an image, whatever its name says. MuPDF opens some of
            # these all the same, a PDF for example.
            with fitz.open(stream=data[:], filetype=ext.lstrip(".") or None) as doc:
                target.write_bytes(doc.convert_to_pdf())
        else:
            count, load = _frames(mupdf, kind, data)
            _check_sizes(mupdf, kind, data, count)
            _write_pages(mupdf, count, load, target)
        # Nothing may point into the map once it is closed.
        mupdf.fz_empty_store()
    _check_written(target)


def _frames(mupdf: Any, kind: int, data: mmap.mmap) -> tuple[int, Callable[[int], Any]]:
    """How many pages the file has, and a function that gives the image
    of one. The same choice as MuPDF's own image documents make."""
    raw, size = mupdf.python_buffer_data(data), len(data)
    several = {
        mupdf.FZ_IMAGE_TIFF: "tiff",
        mupdf.FZ_IMAGE_BMP: "bmp",
        mupdf.FZ_IMAGE_PNM: "pnm",
        mupdf.FZ_IMAGE_JBIG2: "jbig2",
    }.get(kind)
    if several is not None:
        count = getattr(mupdf, f"fz_load_{several}_subimage_count")(raw, size)
        if several != "jbig2" or count > 1:
            decode = getattr(mupdf, f"fz_load_{several}_subimage")
            return count, lambda i: mupdf.fz_new_image_from_pixmap(
                decode(raw, size, i), mupdf.FzImage()
            )
    # Stays compressed: a JPEG goes into the PDF as it is.
    return 1, lambda _: mupdf.fz_new_image_from_buffer(
        mupdf.fz_new_buffer_from_shared_data(raw, size)
    )


def _write_pages(mupdf: Any, count: int, load: Callable[[int], Any], target: Path) -> None:
    parts: list[Path] = []
    # Equal pages are stored once.
    seen: dict[bytes, Path] = {}
    for i in range(count):
        part = target.with_name(f"page-{i}.pdf")
        try:
            _write_page(mupdf, load, i, part)
        except ImageConversionError:
            raise
        except Exception as e:
            where = f"page {i + 1} of {count}: " if count > 1 else ""
            raise ImageConversionError(f"{where}{e}") from e
        if count == 1:
            part.replace(target)
            return
        with part.open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").digest()
        if digest in seen:
            part.unlink()
        parts.append(seen.setdefault(digest, part))
    _join(parts, target)


def _write_page(mupdf: Any, load: Callable[[int], Any], number: int, path: Path) -> None:
    """One page as a PDF of its own: ``convert_to_pdf`` for one page, but
    saved to a file, and with the pixels dropped before it is saved."""
    image = load(number)
    xres, yres = mupdf.fz_image_resolution(image)
    width, height = image.w() * 72 / xres, image.h() * 72 / yres
    orientation = mupdf.fz_image_orientation(image)
    if orientation != 0 and orientation % 2 == 0:
        width, height = image.h() * 72 / yres, image.w() * 72 / xres
    matrix = mupdf.fz_post_scale(mupdf.fz_image_orientation_matrix(image), width, height)
    box = mupdf.FzRect(0, 0, width, height)

    pdf = mupdf.PdfDocument()
    device, resources, contents = mupdf.pdf_page_write(pdf, box)
    mupdf.fz_fill_image(device, image, matrix, 1, mupdf.FzColorParams())
    mupdf.fz_close_device(device)
    del device, image
    mupdf.fz_empty_store()
    mupdf.pdf_insert_page(pdf, -1, mupdf.pdf_add_page(pdf, box, 0, resources, contents))

    options = mupdf.PdfWriteOptions()
    options.do_garbage = 4
    options.do_compress = 1
    options.do_compress_images = 1
    options.do_compress_fonts = 1
    options.do_sanitize = 1
    options.do_clean = 1
    mupdf.pdf_save_document(pdf, str(path), options)
    _check_written(path)


def _join(parts: list[Path], target: Path) -> None:
    """Join PDFs without loading their streams, and remove them.

    With qpdf's own job: moving pages between ``pikepdf.Pdf`` objects
    copies every stream into memory first.
    """
    import pikepdf

    job = pikepdf.Job(
        [
            "pikepdf",
            "--empty",
            "--min-version=1.7",
            "--remove-unreferenced-resources=no",
            # Opened one after the other, there can be thousands.
            "--keep-files-open=n",
            "--pages",
            *map(str, parts),
            "--",
            str(target),
        ]
    )
    job.run()
    # The job says nothing about a write that failed.
    _check_written(target)
    with pikepdf.open(target, attempt_recovery=False) as pdf:
        if len(pdf.pages) != len(parts):
            raise ImageConversionError(f"only {len(pdf.pages)} of {len(parts)} pages were written")
    for path in set(parts):
        path.unlink()


def _check_written(path: Path) -> None:
    """Neither MuPDF nor qpdf is sure to raise when the disk is full."""
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 32))
        if b"%%EOF" not in f.read():
            raise ImageConversionError(
                "the PDF could not be written completely; the disk may be full"
            )


# ── how much memory a page needs, from the file's headers ────────────────


def _check_sizes(mupdf: Any, kind: int, data: mmap.mmap, count: int) -> None:
    """Refuse a page that is too large, before any page is decoded."""
    for number, (width, height, needed) in enumerate(_sizes(mupdf, kind, data, count), 1):
        if needed > MAX_PAGE_BYTES:
            which = f"page {number} of {count}" if count > 1 else "the image"
            raise ImageConversionError(
                f"{which} is too large to convert: {width} x {height} pixels need "
                f"{needed / 2**30:.1f} GiB of memory, the limit is "
                f"{MAX_PAGE_BYTES / 2**30:.1f} GiB"
            )


def _sizes(mupdf: Any, kind: int, data: mmap.mmap, count: int) -> Iterator[tuple[int, int, int]]:
    """Width, height and the memory needed, page by page."""
    if kind == mupdf.FZ_IMAGE_TIFF:
        yield from _tiff_sizes(data, count)
    elif kind == mupdf.FZ_IMAGE_BMP:
        yield from _bmp_sizes(data, count)
    elif kind == mupdf.FZ_IMAGE_PNG:
        yield _png_size(data)
    elif kind not in (mupdf.FZ_IMAGE_JPEG, mupdf.FZ_IMAGE_JPX):
        image = mupdf.fz_new_image_from_buffer(
            mupdf.fz_new_buffer_from_shared_data(mupdf.python_buffer_data(data), len(data))
        )
        width, height = image.w(), image.h()
        yield width, height, _needed(width * height, 4, 3, 1)


def _needed(pixels: int, decoded: float, colours: int, alpha: int) -> int:
    """Bytes for one page. First the decoder's output (``decoded`` bytes
    a pixel) is unpacked to one byte per channel; then the colours, and
    the transparency as an image of its own, are copied into the PDF."""
    channels = colours + alpha
    return math.ceil(pixels * max(decoded + channels, channels + colours + 2 * alpha))


def _tiff_sizes(data: mmap.mmap, count: int) -> Iterator[tuple[int, int, int]]:
    order = "<" if data[:2] == b"II" else ">"
    widths = {1: "B", 3: "H", 4: "I"}
    (offset,) = struct.unpack_from(order + "I", data, 4)
    for _ in range(count):
        # The defaults MuPDF has for tags that are missing.
        tags = {258: 1, 277: 1, 259: 1, 262: 0, 278: 0xFFFFFFFF, 338: 0, 322: 0, 323: 0}
        tags |= {256: 0, 257: 0}
        try:
            (entries,) = struct.unpack_from(order + "H", data, offset)
            for at in range(offset + 2, offset + 2 + entries * 12, 12):
                tag, kind, values = struct.unpack_from(order + "HHI", data, at)
                if tag in tags and kind in widths:
                    value_at = at + 8
                    if struct.calcsize(widths[kind]) * values > 4:
                        (value_at,) = struct.unpack_from(order + "I", data, value_at)
                    (tags[tag],) = struct.unpack_from(order + widths[kind], data, value_at)
            (offset,) = struct.unpack_from(order + "I", data, offset + 2 + entries * 12)
        except struct.error as e:
            raise ImageConversionError("the TIFF file is damaged or incomplete") from e

        width, height, photometric = tags[256], tags[257], tags[262]
        sample = tags[277] * min(tags[258], 16) / 8
        alpha = 1 if tags[338] else 0
        colours = {0: 1, 1: 1, 32844: 1, 4: 0, 5: 4}.get(photometric, 3)
        if photometric == 4:
            alpha = 1
        needed = _needed(width * height, sample, colours, alpha)
        if photometric == 3:
            # Palette: looked up into 16 bits a channel first.
            looked_up = 2 * (3 + alpha)
            needed = math.ceil(width * height * (looked_up + max(sample, 3 + alpha)))
        # Tiles, and strips of subsampled colour, are decoded beside the page.
        if tags[322] and tags[323]:
            needed += math.ceil(tags[322] * tags[323] * sample)
        elif photometric == 6 and tags[259] not in (6, 7):
            needed += math.ceil(width * min(tags[278], height) * sample)
        yield width, height, needed


def _bmp_sizes(data: mmap.mmap, count: int) -> Iterator[tuple[int, int, int]]:
    offset = 0
    for _ in range(count):
        try:
            following = 0
            if data[offset : offset + 2] == b"BA":
                (following,) = struct.unpack_from("<I", data, offset + 6)
                offset += 14
            (header,) = struct.unpack_from("<I", data, offset + 14)
            width, height = struct.unpack_from("<HH" if header == 12 else "<ii", data, offset + 18)
        except struct.error as e:
            raise ImageConversionError("the BMP file is damaged or incomplete") from e
        width, height = abs(width), abs(height)
        yield width, height, _needed(width * height, 4, 3, 1)
        offset = following


def _png_size(data: mmap.mmap) -> tuple[int, int, int]:
    try:
        width, height, depth, kind = struct.unpack_from(">IIBB", data, 16)
    except struct.error as e:
        raise ImageConversionError("the PNG file is damaged or incomplete") from e
    colours, alpha = {0: (1, 0), 2: (3, 0), 3: (1, 0), 4: (1, 1), 6: (3, 1)}.get(kind, (3, 1))
    decoded = (colours + alpha) * depth / 8
    if kind == 3:
        colours, alpha = 3, 1
    elif not alpha and data.find(b"tRNS", 0, 65536) != -1:
        alpha = 1
    return width, height, _needed(width * height, decoded, colours, alpha)


# ── entry point of the child ─────────────────────────────────────────────


def _cap_memory() -> None:
    try:
        import resource

        _, hard = resource.getrlimit(resource.RLIMIT_DATA)
        resource.setrlimit(resource.RLIMIT_DATA, (_PROCESS_BYTES, hard))
    except (ImportError, OSError, ValueError):
        pass  # not on this system; the check of the page sizes remains


def main() -> None:
    source, target, ext = sys.argv[1:4]
    _cap_memory()
    try:
        image_to_pdf(Path(source), Path(target), ext)
    except MemoryError:
        reason = "the file needs more memory than a conversion may use"
    except Exception as e:
        reason = str(e) if isinstance(e, ImageConversionError) else f"{type(e).__name__}: {e}"
    else:
        return
    print("\n" + " ".join(reason.split()), file=sys.stderr, flush=True)
    # At once, so that nothing is printed after the reason.
    os._exit(1)


if __name__ == "__main__":
    main()
