"""The jobs that read a PDF keep it on disk, not in memory."""

import hashlib
import os
import shutil
import sys
import tempfile
import tracemalloc
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import fitz
import httpx
import obstore
import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore

from shelf.db import session_factory
from shelf.models import Attachment
from shelf.services import queue, storage
from shelf.worker import _db_client, _files, convert, extract, ocr, olmocr, outline

from .helpers import get_me, login, store_upload

# What the file is padded with, and what a job may allocate at most.
PADDING = 40 * 1024 * 1024
ALLOWED = 20 * 1024 * 1024


@pytest.fixture(autouse=True)
def worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    storage._store = MemoryStore()
    monkeypatch.setattr(_db_client, "_db", _db_client.SqlBackend())

    async def presign(*_: object, **__: object) -> str:
        return "https://stub"

    async def publish(_aid: uuid.UUID) -> bool:
        return True

    monkeypatch.setattr(storage, "presign_upload", presign)
    for kind in ("extract", "ocr", "ocr_gpu", "outline", "convert"):
        monkeypatch.setattr(queue, f"publish_{kind}", publish)

    async def recognise(_aid: uuid.UUID, *files: Any) -> Any:
        if len(files) == 1:  # a job that holds the bytes
            return b"%PDF-1.4"
        files[1].write_bytes(b"%PDF-1.4")
        return True

    monkeypatch.setattr(ocr, "_run_ocrmypdf_async", recognise)
    monkeypatch.setattr(olmocr, "_run_olmocr_async", recognise)
    yield
    storage.reset_store()


@pytest.fixture(scope="module")
def large_pdf() -> bytes:
    """A page with a heading, and an embedded file that no job has to read."""
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((20, 40), "1.1 A heading", fontsize=20)
    for line in range(6):
        page.insert_text((20, 80 + 20 * line), "body text of the page", fontsize=9)
    doc.embfile_add("padding.bin", os.urandom(PADDING))
    return bytes(doc.tobytes())


async def _attachment(
    client: AsyncClient,
    body: bytes,
    filename: str = "a.pdf",
    content_type: str = "application/pdf",
) -> uuid.UUID:
    await login(client, "a@example.com")
    slug = f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"
    item = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "document", "data": {"title": "T"}},
    )
    r = await client.post(
        f"/api/items/{item.json()['id']}/attachments",
        json={"filename": filename, "content_type": content_type},
    )
    aid = r.json()["attachment"]["id"]
    await store_upload(aid, body)
    assert (await client.post(f"/api/attachments/{aid}/complete")).status_code == 200
    return uuid.UUID(aid)


def _serve_in_pieces(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    """Answer downloads as a remote store does. The in-memory store hands
    out and takes in an object in one buffer, whoever asks."""

    class Served:
        meta = {"size": len(body)}  # noqa: RUF012

        async def stream(self, **_: object) -> Any:
            view = memoryview(body)
            for start in range(0, len(view), 1024 * 1024):
                yield view[start : start + 1024 * 1024]

        async def bytes_async(self) -> bytearray:
            return bytearray(view_of_body)

    view_of_body = memoryview(body)

    async def get(*_: object) -> Served:
        return Served()

    async def put(*_: object, **__: object) -> None:
        pass

    monkeypatch.setattr(obstore, "get_async", get)
    monkeypatch.setattr(obstore, "put_async", put)


def _job_dirs() -> set[Path]:
    return set(Path(tempfile.gettempdir()).glob("shelf-job-*"))


@pytest.mark.parametrize(
    "run",
    [
        extract.extract_attachment,
        ocr.ocr_attachment,
        olmocr.olmocr_attachment,
        outline.outline_attachment,
    ],
)
async def test_a_job_does_not_hold_the_file_in_memory(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    large_pdf: bytes,
    run: Callable[[uuid.UUID], Awaitable[None]],
) -> None:
    aid = await _attachment(client, large_pdf)
    _serve_in_pieces(monkeypatch, large_pdf)
    before = _job_dirs()

    tracemalloc.start()
    try:
        await run(aid)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < ALLOWED
    assert _job_dirs() == before


async def test_extraction_hashes_the_file_it_streams(
    client: AsyncClient, large_pdf: bytes
) -> None:
    aid = await _attachment(client, large_pdf)
    await extract.extract_attachment(aid)

    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        assert att.sha256 == hashlib.sha256(large_pdf).hexdigest()


async def test_a_short_download_is_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Short:
        meta = {"size": 10}  # noqa: RUF012

        async def stream(self, **_: object) -> Any:
            yield b"1234"

    async def get(*_: object) -> Short:
        return Short()

    monkeypatch.setattr(obstore, "get_async", get)
    with pytest.raises(RuntimeError, match="4 of 10"):
        await _files.fetch_file("k", tmp_path / "f")


@pytest.mark.skipif(sys.platform == "win32", reason="needs flock")
def test_only_the_directories_of_dead_jobs_are_removed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    abandoned = tmp_path / "shelf-job-abandoned"
    abandoned.mkdir()
    (abandoned / "source.pdf").write_bytes(b"x")

    with _files.scratch_dir() as running:
        _files.remove_abandoned_dirs()
        assert running.exists()
        assert not abandoned.exists()
    assert not running.exists()


class _Gotenberg(httpx.AsyncBaseTransport):
    """Reads a request and answers with ``pdf``, both in pieces."""

    def __init__(self, pdf: bytes) -> None:
        self.pdf = pdf
        self.received = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/version"):
            return httpx.Response(200, text="8")
        assert isinstance(request.stream, httpx.AsyncByteStream)
        async for chunk in request.stream:
            self.received += len(chunk)
        view = memoryview(self.pdf)

        class Pieces(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                for start in range(0, len(view), 1024 * 1024):
                    yield bytes(view[start : start + 1024 * 1024])

        return httpx.Response(200, stream=Pieces())


def _use_gotenberg(monkeypatch: pytest.MonkeyPatch, pdf: bytes) -> _Gotenberg:
    gotenberg = _Gotenberg(pdf)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: real(transport=gotenberg))
    monkeypatch.setattr(convert, "_gotenberg_version", None)
    return gotenberg


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


async def test_office_conversion_does_not_hold_the_files_in_memory(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, large_pdf: bytes
) -> None:
    aid = await _attachment(client, large_pdf, "a.docx", DOCX)
    _serve_in_pieces(monkeypatch, large_pdf)
    gotenberg = _use_gotenberg(monkeypatch, large_pdf)
    # What the client allocates to send and receive is 8 MiB at a time.
    monkeypatch.setattr(convert, "CHUNK_BYTES", 1024 * 1024)

    tracemalloc.start()
    try:
        await convert.convert_attachment(aid)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < ALLOWED
    assert gotenberg.received > len(large_pdf)


@pytest.mark.parametrize(
    ("filename", "content_type"), [("a.docx", DOCX), ("a.png", "image/png")]
)
async def test_conversion_refuses_a_short_download(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    content_type: str,
) -> None:
    aid = await _attachment(client, b"x" * 100, filename, content_type)
    _serve_in_pieces(monkeypatch, b"x" * 100)
    gotenberg = _use_gotenberg(monkeypatch, b"%PDF-1.7\n%%EOF\n")
    get = obstore.get_async

    async def short(*args: Any) -> Any:
        served = await get(*args)
        served.meta = {"size": 101}
        return served

    monkeypatch.setattr(obstore, "get_async", short)
    with pytest.raises(RuntimeError, match="100 of 101"):
        await convert.convert_attachment(aid)
    assert gotenberg.received == 0


@pytest.mark.parametrize(
    ("answer", "reason"),
    [(b"<html>", "isn't a PDF"), (b"%PDF-1.7\nstops short", "completely")],
)
async def test_conversion_refuses_what_is_no_whole_pdf(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    answer: bytes,
    reason: str,
) -> None:
    aid = await _attachment(client, b"PK", "a.docx", DOCX)
    _use_gotenberg(monkeypatch, answer)
    with pytest.raises(RuntimeError, match=reason):
        await convert.convert_attachment(aid)


def test_an_outlined_copy_cut_short_is_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A save that returns although only part of the file was written."""
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((20, 40), "1.1 A heading", fontsize=20)
    for line in range(6):
        page.insert_text((20, 80 + 20 * line), "body text of the page", fontsize=9)
    doc.save(tmp_path / "source.pdf")
    save = fitz.Document.save

    def save_part(self: Any, target: Path, **kwargs: Any) -> None:
        save(self, target, **kwargs)
        os.truncate(target, os.path.getsize(target) // 2)

    monkeypatch.setattr(fitz.Document, "save", save_part)
    with pytest.raises(RuntimeError, match="disk may be full"):
        outline._build_outline(tmp_path / "source.pdf", tmp_path / "outlined.pdf")


@pytest.mark.skipif(sys.platform == "win32", reason="needs flock")
@pytest.mark.parametrize("when", ["entry", "exit"])
def test_another_worker_cleaning_up_does_not_break_a_job(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, when: str
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    mkdtemp, rmtree = tempfile.mkdtemp, shutil.rmtree
    swept: list[str] = []

    def sweep() -> None:
        if not swept:
            swept.append(when)
            _files.remove_abandoned_dirs()

    def made_and_swept(*args: Any, **kwargs: Any) -> str:
        path = mkdtemp(*args, **kwargs)
        sweep()  # before the job has locked it
        return path

    def swept_while_removing(path: Any, *args: Any, **kwargs: Any) -> None:
        if not swept:
            sweep()
            # The job still holds its lock, so the other worker left it.
            assert Path(path).exists()
        rmtree(path, *args, **kwargs)

    if when == "entry":
        monkeypatch.setattr(tempfile, "mkdtemp", made_and_swept)
    else:
        monkeypatch.setattr(shutil, "rmtree", swept_while_removing)
    with _files.scratch_dir() as path:
        (path / "source.pdf").write_bytes(b"x")

    assert swept
    assert list(tmp_path.iterdir()) == []


def test_a_directory_that_is_gone_does_not_fail_the_job() -> None:
    with _files.scratch_dir() as path:
        shutil.rmtree(path)
