"""Whether an OCR run is followed by a generated outline.

A generated outline replaces the PDF's bookmarks, so OCR must not ask for
one when the document brought bookmarks of its own — unless an outline
was asked for, or an earlier generated copy would hide the new OCR copy.

Only the OCR itself is faked: it returns the input under a new title,
bookmarks included, which is what both engines do (see the last two
tests). Everything else runs for real, on small PDFs.
"""

from __future__ import annotations

import asyncio
import shutil
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import fitz
import httpx
import obstore
import pytest
from httpx import ASGITransport, AsyncClient
from obstore.store import MemoryStore
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from shelf.api.attachments import current_versions
from shelf.auth.tokens import mint
from shelf.db import session_factory
from shelf.main import app
from shelf.models import (
    ApiToken,
    Attachment,
    AttachmentDerivation,
    AttachmentProcessing,
    Item,
    Space,
)
from shelf.services import queue, storage
from shelf.worker import _db_client, extract, ocr, olmocr, olmocr_runner, outline
from tests.helpers import login

OWN_TOC = [[1, "Alpha", 1], [2, "Beta", 2], [1, "Gamma", 3]]

RunOcr = Callable[[uuid.UUID], Awaitable[None]]


@pytest.fixture(autouse=True)
def memory_store() -> Iterator[None]:
    storage._store = MemoryStore()
    yield
    storage.reset_store()


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The kinds of the jobs published, in order."""
    sent: list[str] = []

    def record(kind: str) -> Callable[[uuid.UUID], Awaitable[bool]]:
        async def publish(_aid: uuid.UUID) -> bool:
            sent.append(kind)
            return True

        return publish

    for kind in ("extract", "ocr", "ocr_gpu", "outline"):
        monkeypatch.setattr(queue, f"publish_{kind}", record(kind))
    return sent


@pytest.fixture(params=["ocrmypdf", "olmocr"])
def run_ocr(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> RunOcr:
    """An OCR run with either engine."""
    runs = 0

    async def fake(_aid: uuid.UUID, source: Path, target: Path) -> bool:
        nonlocal runs
        runs += 1
        doc = fitz.open("pdf", source.read_bytes())  # noqa: ASYNC240
        doc.set_metadata({"title": f"ocr {runs}"})
        target.write_bytes(doc.tobytes())  # noqa: ASYNC240
        return True

    monkeypatch.setattr(ocr, "_run_ocrmypdf_async", fake)
    monkeypatch.setattr(olmocr, "_run_olmocr_async", fake)
    return ocr.ocr_attachment if request.param == "ocrmypdf" else olmocr.olmocr_attachment


def _pdf(
    toc: list[list[Any]] | None = None, *, pages: int = 4, headings: bool = True
) -> bytes:
    """Pages of body text, each under the same large running header."""
    doc = fitz.open()
    for n in range(1, pages + 1):
        page = doc.new_page()
        if headings:
            page.insert_text((72, 72), "Running header", fontsize=20)
        for line in range(5):
            page.insert_text((72, 140 + 20 * line), f"Page {n} body text " * 3, fontsize=11)
    if toc:
        doc.set_toc(toc)
    return bytes(doc.tobytes())


async def _attachment(client: AsyncClient, body: bytes, **processing: Any) -> uuid.UUID:
    user_id = uuid.UUID(await login(client, "alice@example.com"))
    async with session_factory() as db:
        space = (await db.execute(select(Space))).scalars().first()
        assert space is not None
        item = Item(
            space_id=space.id, item_type="document", data={"title": "T"}, created_by=user_id
        )
        db.add(item)
        await db.flush()
        att = Attachment(
            item_id=item.id,
            storage_key=f"spaces/{space.id}/{uuid.uuid4()}",
            filename="p.pdf",
            content_type="application/pdf",
            uploaded_at=datetime.now(UTC),
        )
        db.add(att)
        await db.flush()
        if processing:
            db.add(AttachmentProcessing(attachment_id=att.id, **processing))
        await db.commit()
        await obstore.put_async(storage.get_store(), att.storage_key, body)
        return att.id


async def _status(aid: uuid.UUID) -> str:
    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, aid)
        assert proc is not None
        return proc.outline_status


async def _shown(aid: uuid.UUID) -> tuple[str, list[list[Any]]]:
    """Title and bookmarks of the copy the reader shows by default."""
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        key, _ = (await current_versions(db, [att]))[aid]
    res = await obstore.get_async(storage.get_store(), key)
    doc = fitz.open("pdf", bytes(await res.bytes_async()))
    return doc.metadata["title"], doc.get_toc()


async def _use_worker_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the workers reach the database through the API. Needs a user."""
    minted = mint()
    async with session_factory() as db:
        owner = (await db.execute(select(Space.owner_id))).scalars().first()
        db.add(
            ApiToken(
                user_id=owner,
                name="worker",
                token_hash=minted.token_hash,
                prefix=minted.prefix,
                scopes=["worker"],
            )
        )
        await db.commit()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **_: real_client(transport=ASGITransport(app=app), base_url="http://test"),
    )
    monkeypatch.setattr(
        _db_client, "_db", _db_client.HttpBackend("http://test", minted.plaintext)
    )


@pytest.mark.parametrize("before", ["untouched", "done", "failed", "cancelled"])
async def test_own_bookmarks_are_left_alone(
    client: AsyncClient, published: list[str], run_ocr: RunOcr, before: str
) -> None:
    aid = await _attachment(client, _pdf(OWN_TOC), outline_status=before)

    await run_ocr(aid)

    assert published == ["extract"]
    assert await _status(aid) == before
    assert await _shown(aid) == ("ocr 1", OWN_TOC)


async def test_own_bookmarks_without_a_processing_row(
    client: AsyncClient, published: list[str], run_ocr: RunOcr
) -> None:
    aid = await _attachment(client, _pdf(OWN_TOC))
    await run_ocr(aid)
    assert published == ["extract"]
    assert await _status(aid) == "untouched"


@pytest.mark.parametrize("before", ["queued", "running"])
async def test_an_outline_already_asked_for_gets_its_job(
    client: AsyncClient, published: list[str], run_ocr: RunOcr, before: str
) -> None:
    """A run in progress read an older copy; its result would hide the
    new OCR copy, so it is superseded."""
    aid = await _attachment(client, _pdf(OWN_TOC), outline_status=before)

    await run_ocr(aid)

    assert published == ["outline", "extract"]
    assert await _status(aid) == "queued"
    await outline.outline_attachment(aid)
    assert await _status(aid) == "done"
    title, toc = await _shown(aid)
    assert title == "ocr 1"
    assert [t[1] for t in toc] == ["Running header"] * 4


async def test_no_bookmarks_gets_an_outline_and_a_new_run_renews_it(
    client: AsyncClient, published: list[str], run_ocr: RunOcr
) -> None:
    aid = await _attachment(client, _pdf())
    for n in (1, 2):
        published.clear()
        await run_ocr(aid)
        assert published == ["outline", "extract"]
        await outline.outline_attachment(aid)
        title, toc = await _shown(aid)
        assert title == f"ocr {n}"
        assert len(toc) == 4


async def test_a_generated_copy_is_renewed_despite_own_bookmarks(
    client: AsyncClient, published: list[str], run_ocr: RunOcr
) -> None:
    """The user replaced the bookmarks with a generated outline. That
    copy outranks the OCR copy, so it has to follow it."""
    aid = await _attachment(client, _pdf(OWN_TOC), outline_status="queued")
    await outline.outline_attachment(aid)

    await run_ocr(aid)

    assert published == ["outline", "extract"]
    await outline.outline_attachment(aid)
    assert (await _shown(aid))[0] == "ocr 1"


async def test_a_generated_copy_does_not_hide_an_ocr_without_headings(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    aid = await _attachment(client, _pdf())
    await outline.outline_attachment(aid)
    await run_ocr(aid)
    monkeypatch.setattr(outline, "_build_outline", lambda *_: (False, []))
    await outline.outline_attachment(aid)
    assert await _shown(aid) == ("ocr 1", [])
    assert await _status(aid) == "done"


@pytest.mark.parametrize("toc", [None, OWN_TOC[:2]])
async def test_the_extraction_after_ocr_does_not_ask_again(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    toc: list[list[Any]] | None,
) -> None:
    """Long enough, with few enough bookmarks, to need an outline."""
    aid = await _attachment(client, _pdf(toc, pages=40))
    await run_ocr(aid)
    if not toc:
        await outline.outline_attachment(aid)
    await extract.extract_attachment(aid)
    assert published == (["extract"] if toc else ["outline", "extract"])
    assert await _status(aid) == ("untouched" if toc else "done")


@pytest.mark.parametrize("toc", [None, OWN_TOC])
async def test_extraction_sends_a_queued_outline_again(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    toc: list[list[Any]] | None,
) -> None:
    """The message of a queued outline may be lost. If it wasn't, the
    second one does nothing."""
    aid = await _attachment(client, _pdf(toc), outline_status="queued")
    await run_ocr(aid)
    published.clear()

    await extract.extract_attachment(aid)

    assert published == ["outline"]
    assert await _status(aid) == "queued"
    for _ in range(2):
        await outline.outline_attachment(aid)
    assert await _status(aid) == "done"
    async with session_factory() as db:
        made = await db.scalars(
            select(AttachmentDerivation).where(
                AttachmentDerivation.attachment_id == aid,
                AttachmentDerivation.kind == "outline",
            )
        )
        assert len(made.all()) == 1


@pytest.mark.parametrize("count", [0, 1, 2])
async def test_extraction_leaves_own_bookmarks_alone(
    client: AsyncClient, published: list[str], count: int
) -> None:
    """A long document whose few bookmarks count as a thin outline. Only
    one without any gets an outline by itself; on request each does."""
    own = OWN_TOC[:count]
    aid = await _attachment(client, _pdf(own, pages=40))

    await extract.extract_attachment(aid)

    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, aid)
        assert proc is not None and proc.needs_outline
    assert published == ([] if own else ["outline"])
    assert await _status(aid) == ("untouched" if own else "queued")
    assert (await _shown(aid))[1] == own

    await _db_client.SqlBackend().upsert_processing(aid, {"outline_status": "queued"})
    await outline.outline_attachment(aid)
    assert len((await _shown(aid))[1]) == 40


class Gate:
    """Holds the first call of a function until the test opens it."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner: Any,
        name: str,
        *,
        after: bool = False,
        when: Callable[..., bool] = lambda *_args, **_kwargs: True,
    ) -> None:
        self.reached = asyncio.Event()
        self._open = asyncio.Event()
        call = getattr(owner, name)

        async def gated(*args: Any, **kwargs: Any) -> Any:
            if self.reached.is_set() or not when(*args, **kwargs):
                return await call(*args, **kwargs)
            result = await call(*args, **kwargs) if after else None
            self.reached.set()
            await self._open.wait()
            return result if after else await call(*args, **kwargs)

        monkeypatch.setattr(owner, name, gated)

    async def hold(self, run: Awaitable[None]) -> asyncio.Task[None]:
        """Start a run and return once it is held here."""
        task = asyncio.ensure_future(run)
        reached = asyncio.ensure_future(self.reached.wait())
        await asyncio.wait({task, reached}, return_when=asyncio.FIRST_COMPLETED)
        assert self.reached.is_set(), "the run ended without getting here"
        return task

    async def release(self, task: asyncio.Task[None]) -> None:
        self._open.set()
        await task


@pytest.fixture(params=["sql", "api"])
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


async def _raced_attachment(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, backend: str, headings: bool
) -> uuid.UUID:
    aid = await _attachment(client, _pdf(headings=headings), outline_status="queued")
    if backend == "api":
        await _use_worker_api(monkeypatch)
    else:
        monkeypatch.setattr(_db_client, "_db", _db_client.SqlBackend())
    return aid


async def _assert_made_from_the_ocr_copy(aid: uuid.UUID, headings: bool) -> None:
    """The reader's copy has the OCR's text, and no object lacks a row."""
    assert await _status(aid) == "done"
    title, toc = await _shown(aid)
    assert (title, len(toc)) == ("ocr 1", 4 if headings else 0)
    async with session_factory() as db:
        rows = set(
            await db.scalars(
                select(AttachmentDerivation.storage_key).where(
                    AttachmentDerivation.attachment_id == aid
                )
            )
        )
        proc = await db.get(AttachmentProcessing, aid)
        assert proc is not None and len(proc.outline_json) == len(toc)
    stored = {
        obj["path"] for batch in obstore.list(storage.get_store()) for obj in batch
    }
    assert {key for key in stored if "/derived/" in key} == rows


@pytest.mark.parametrize("headings", [True, False])
async def test_a_run_from_before_the_ocr_leaves_the_next_one_alone(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    headings: bool,
) -> None:
    """Two workers: the first read the PDF before OCR and finishes while
    the second is working on the OCR copy."""
    aid = await _raced_attachment(client, monkeypatch, backend, headings)
    first = Gate(monkeypatch, outline, "fetch_file", after=True)
    old = await first.hold(outline.outline_attachment(aid))
    await run_ocr(aid)
    assert published == ["outline", "extract"]
    second = Gate(monkeypatch, outline, "fetch_file", after=True)
    new = await second.hold(outline.outline_attachment(aid))

    await first.release(old)

    assert await _status(aid) == "running"
    assert await _shown(aid) == ("ocr 1", [])
    await second.release(new)
    await _assert_made_from_the_ocr_copy(aid, headings)


# Where the OCR finishes in an outline run that read the PDF before it.
_LATE = [
    pytest.param("put", True, "queued", id="object stored"),
    pytest.param("insert", True, "queued", id="before the row"),
    pytest.param("done", True, "done", id="before done"),
    pytest.param("done", False, "done", id="before done, no headings"),
]


def _late_gate(monkeypatch: pytest.MonkeyPatch, where: str) -> Gate:
    db = _db_client.get_db()
    if where == "put":
        return Gate(monkeypatch, outline, "put_file", after=True)
    if where == "insert":
        return Gate(
            monkeypatch,
            db,
            "insert_derivation",
            when=lambda *_args, kind, **_kwargs: kind == "outline",
        )
    return Gate(
        monkeypatch,
        db,
        "upsert_processing",
        when=lambda _aid, fields, **_kwargs: fields.get("outline_status") == "done",
    )


@pytest.mark.parametrize(("where", "headings", "left"), _LATE)
async def test_an_ocr_that_ends_during_the_last_steps_gets_its_outline(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    where: str,
    headings: bool,
    left: str,
) -> None:
    """One worker: the job the OCR published runs after this one. Even
    when 'done' was written over its 'queued', it must not be skipped."""
    aid = await _raced_attachment(client, monkeypatch, backend, headings)
    gate = _late_gate(monkeypatch, where)
    old = await gate.hold(outline.outline_attachment(aid))
    await run_ocr(aid)
    await gate.release(old)
    assert await _status(aid) == left

    await outline.outline_attachment(aid)

    await _assert_made_from_the_ocr_copy(aid, headings)


@pytest.mark.parametrize("headings", [True, False])
async def test_done_written_by_an_older_run_does_not_drop_the_newer_result(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    headings: bool,
) -> None:
    """Two workers, the first already past its last look at the source."""
    aid = await _raced_attachment(client, monkeypatch, backend, headings)
    first = _late_gate(monkeypatch, "done")
    old = await first.hold(outline.outline_attachment(aid))
    await run_ocr(aid)
    second = Gate(monkeypatch, outline, "fetch_file", after=True)
    new = await second.hold(outline.outline_attachment(aid))
    await first.release(old)
    assert await _status(aid) == "done"

    await second.release(new)

    await _assert_made_from_the_ocr_copy(aid, headings)


async def test_a_second_message_after_a_finished_run_does_nothing(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    aid = await _raced_attachment(client, monkeypatch, backend, True)
    await run_ocr(aid)
    await outline.outline_attachment(aid)
    await _assert_made_from_the_ocr_copy(aid, True)

    def fail(*_: object) -> Any:
        raise AssertionError("built again")

    monkeypatch.setattr(outline, "_build_outline", fail)
    await outline.outline_attachment(aid)
    await _assert_made_from_the_ocr_copy(aid, True)


async def test_extraction_does_not_reset_a_status_that_changed_meanwhile(
    client: AsyncClient,
    published: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The outline worker drops its result when the status is no longer
    'running', so extraction must not write back a stale status."""
    from sqlalchemy.dialects.postgresql import Insert as PgInsert

    aid = await _attachment(client, _pdf(), outline_status="queued")
    orig_execute = AsyncSession.execute

    async def start_outline_before_upsert(
        self: Any, stmt: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if (
            isinstance(stmt, PgInsert)
            and stmt.table.name == "attachment_processing"
        ):
            monkeypatch.setattr(AsyncSession, "execute", orig_execute)
            await _db_client.SqlBackend().upsert_processing(
                aid, {"outline_status": "running"}
            )
        return await orig_execute(self, stmt, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", start_outline_before_upsert)
    await extract.extract_attachment(aid)
    assert await _status(aid) == "running"


async def test_the_decision_works_over_the_worker_api(
    client: AsyncClient,
    published: list[str],
    run_ocr: RunOcr,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    own = await _attachment(client, _pdf(OWN_TOC))
    none = await _attachment(client, _pdf())
    await _use_worker_api(monkeypatch)

    await run_ocr(own)
    assert published == ["extract"]
    assert await _status(own) == "untouched"

    published.clear()
    await run_ocr(none)
    assert published == ["outline", "extract"]
    await outline.outline_attachment(none)
    assert await _status(none) == "done"


@pytest.mark.skipif(shutil.which("ocrmypdf") is None, reason="needs ocrmypdf")
async def test_ocrmypdf_keeps_bookmarks(client: AsyncClient, tmp_path: Path) -> None:
    aid = await _attachment(client, b"")
    source, target = tmp_path / "in.pdf", tmp_path / "out.pdf"
    source.write_bytes(_pdf(OWN_TOC))
    assert await ocr._run_ocrmypdf_async(aid, source, target)
    assert fitz.open(str(target)).get_toc() == OWN_TOC


def test_olmocr_runner_keeps_bookmarks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(olmocr_runner, "ocr_page", lambda *_: "recognised text")
    inp, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    inp.write_bytes(_pdf(OWN_TOC))
    olmocr_runner.process_pdf(None, None, None, inp, out)
    doc = fitz.open(str(out))
    assert "recognised text" in doc[0].get_text()
    assert doc.get_toc() == OWN_TOC
