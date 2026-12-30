"""Reading a PDF's text leaves the worker's event loop free."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore

from shelf.db import session_factory
from shelf.models import Attachment, AttachmentProcessing
from shelf.services import storage
from shelf.worker import extract

from .test_extraction import _build_pdf
from .test_ocr_worker import _login, _make_pdf_attachment

# Only a blocked loop ever waits this long.
GIVE_UP_SECONDS = 10


@pytest.fixture(autouse=True)
def memory_store(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    storage._store = MemoryStore()

    async def presign(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", presign)
    yield
    storage.reset_store()


@pytest.mark.parametrize("step", ["_extract_pages_and_toc", "assess_text_quality"])
async def test_the_loop_goes_on_while_a_slow_step_runs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The step waits for something only the running loop can do, so it
    ends in time exactly when the loop isn't blocked by it."""
    att = await _make_pdf_attachment(client, await _login(client), _build_pdf("word " * 40))
    loop = asyncio.get_running_loop()
    real: Callable[..., Any] = getattr(extract, step)
    loop_ran: list[bool] = []

    def slow(*args: Any) -> Any:
        turned = threading.Event()
        loop.call_soon_threadsafe(turned.set)
        loop_ran.append(turned.wait(GIVE_UP_SECONDS))
        return real(*args)

    monkeypatch.setattr(extract, step, slow)
    await extract.extract_attachment(att["id"])

    assert loop_ran == [True]
    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(att["id"]))
        processing = await db.get(AttachmentProcessing, uuid.UUID(att["id"]))
        assert row is not None and processing is not None
        assert row.extraction_status == "extracted"
        assert processing.page_count == 1


async def test_an_unreadable_pdf_still_fails_the_job(client: AsyncClient) -> None:
    att = await _make_pdf_attachment(client, await _login(client), b"not a pdf")
    with pytest.raises(Exception, match=r"(?i)pdf|stream|eof"):
        await extract.extract_attachment(att["id"])
