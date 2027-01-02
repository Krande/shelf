"""olmOCR (GPU) consumer tests — same structure as test_ocr_worker
but exercising the SUBJECT_OCR_GPU path. We never actually run
torch / Qwen here: either ``_run_olmocr_async`` is patched to return
canned bytes, or the real runner runs in a real child process with only
its model calls faked, so CI doesn't need a GPU or model weights.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

import obstore
import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore

from shelf.config import settings
from shelf.services import storage

from .helpers import store_upload


@pytest.fixture(autouse=True)
def memory_store() -> Any:
    storage._store = MemoryStore()
    yield
    storage.reset_store()


@pytest.fixture(autouse=True)
def _everyone_is_an_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The GPU trigger is admin-only; this file tests what it does.

    The role gate has its own tests in test_processing_admin_only.
    """
    monkeypatch.setattr(settings, "dev_login_role", "admin")


async def _login(client: AsyncClient, email: str = "alice@example.com") -> str:
    await client.post("/auth/dev-login", json={"email": email})
    me = (await client.get("/api/me")).json()
    return f"u-{me['id'].replace('-', '')[:8]}"


async def _make_pdf_attachment(
    client: AsyncClient, slug: str, body: bytes
) -> dict:
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "p.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]
    await store_upload(att["id"])
    await client.post(f"/api/attachments/{att['id']}/complete")

    from shelf.db import session_factory
    from shelf.models import Attachment

    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(att["id"]))
        assert row is not None
        await obstore.put_async(storage.get_store(), row.storage_key, body)
    return att


async def test_olmocr_roundtrip_writes_derivation_and_chains_jobs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end: queue a GPU OCR job, the worker writes the OCR'd
    PDF to a NEW derivation key (NOT overwriting the original),
    inserts an attachment_derivation row, marks ocr_status='done',
    and chains both the extract and outline jobs."""
    from sqlalchemy import select

    from shelf.db import session_factory
    from shelf.models import (
        Attachment,
        AttachmentDerivation,
        AttachmentProcessing,
    )
    from shelf.worker import olmocr as olmocr_mod

    async def fake_presign_upload(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug, b"original-pdf-bytes")

    new_bytes = b"olmocr-pdf-bytes"

    async def fake_run(_aid: uuid.UUID, _source: Path, target: Path) -> bool:
        target.write_bytes(new_bytes)  # noqa: ASYNC240
        return True

    monkeypatch.setattr(olmocr_mod, "_run_olmocr_async", fake_run)

    captured_extract: list[uuid.UUID] = []
    captured_outline: list[uuid.UUID] = []

    async def fake_publish_extract(aid: uuid.UUID) -> bool:
        captured_extract.append(aid)
        return True

    async def fake_publish_outline(aid: uuid.UUID) -> bool:
        captured_outline.append(aid)
        return True

    monkeypatch.setattr(
        olmocr_mod.queue, "publish_extract", fake_publish_extract
    )
    monkeypatch.setattr(
        olmocr_mod.queue, "publish_outline", fake_publish_outline
    )

    await olmocr_mod.olmocr_attachment(att["id"])

    # Original key untouched.
    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(att["id"]))
        assert row is not None
        res = await obstore.get_async(storage.get_store(), row.storage_key)
        body = bytes(await res.bytes_async())
        assert body == b"original-pdf-bytes"

    # New OCR derivation row + the OCR bytes live at its key.
    async with session_factory() as db:
        deriv = (
            await db.execute(
                select(AttachmentDerivation).where(
                    AttachmentDerivation.attachment_id
                    == uuid.UUID(att["id"]),
                    AttachmentDerivation.kind == "ocr",
                )
            )
        ).scalar_one()
        assert deriv.parent_storage_key == row.storage_key
        assert deriv.engine.startswith("olmocr/")
        res2 = await obstore.get_async(storage.get_store(), deriv.storage_key)
        assert bytes(await res2.bytes_async()) == new_bytes

    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, uuid.UUID(att["id"]))
        assert proc is not None
        assert proc.ocr_status == "done"
        assert proc.ocr_engine is not None
        assert proc.ocr_engine.startswith("olmocr/")
        assert proc.ocr_completed_at is not None
        # Outline auto-chained, marked queued so the SPA shows it.
        assert proc.outline_status == "queued"

    assert captured_extract == [uuid.UUID(att["id"])]
    assert captured_outline == [uuid.UUID(att["id"])]


async def test_olmocr_cancelled_pre_pickup_short_circuits(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ocr_status='cancelled' before the worker picks up, we
    return without spawning the runner and without rewriting
    storage."""
    from datetime import UTC, datetime

    from shelf.db import session_factory
    from shelf.models import Attachment, AttachmentProcessing
    from shelf.worker import olmocr as olmocr_mod

    async def fake_presign_upload(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug, b"untouched-bytes")

    async with session_factory() as db:
        now = datetime.now(UTC)
        await db.merge(
            AttachmentProcessing(
                attachment_id=uuid.UUID(att["id"]),
                ocr_status="cancelled",
                created_at=now,
                updated_at=now,
            )
        )
        await db.commit()

    async def boom(*_: object) -> bytes:
        raise AssertionError("runner must not be invoked when cancelled")

    monkeypatch.setattr(olmocr_mod, "_run_olmocr_async", boom)

    await olmocr_mod.olmocr_attachment(att["id"])

    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(att["id"]))
        assert row is not None
        res = await obstore.get_async(storage.get_store(), row.storage_key)
        body = bytes(await res.bytes_async())
        assert body == b"untouched-bytes"


async def test_olmocr_failure_marks_terminal(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from shelf.db import session_factory
    from shelf.models import AttachmentProcessing
    from shelf.worker import olmocr as olmocr_mod

    async def fake_presign_upload(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug, b"x")

    await olmocr_mod.mark_failed_terminal(att["id"])

    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, uuid.UUID(att["id"]))
        assert proc is not None
        assert proc.ocr_status == "failed"
        assert proc.ocr_engine is not None
        assert proc.ocr_engine.startswith("olmocr/")


async def test_trigger_ocr_gpu_endpoint_publishes_to_gpu_subject(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hitting the trigger endpoint sets status='queued' and
    publishes to the *gpu* subject, not the cpu one."""
    from shelf.api import processing as proc_api
    from shelf.db import session_factory
    from shelf.models import AttachmentProcessing

    captured_cpu: list[uuid.UUID] = []
    captured_gpu: list[uuid.UUID] = []

    async def fake_publish_ocr(aid: uuid.UUID) -> bool:
        captured_cpu.append(aid)
        return True

    async def fake_publish_ocr_gpu(aid: uuid.UUID) -> bool:
        captured_gpu.append(aid)
        return True

    monkeypatch.setattr(proc_api.queue, "publish_ocr", fake_publish_ocr)
    monkeypatch.setattr(
        proc_api.queue, "publish_ocr_gpu", fake_publish_ocr_gpu
    )

    async def fake_presign_upload(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug, b"x")

    r = await client.post(
        f"/api/attachments/{att['id']}/processing/ocr_gpu"
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["job"] == "ocr"
    assert body["enqueued"] is True

    assert captured_cpu == []
    assert captured_gpu == [uuid.UUID(att["id"])]

    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, uuid.UUID(att["id"]))
        assert proc is not None
        assert proc.ocr_status == "queued"


# Stands in for ``python -m shelf.worker.olmocr_runner`` in the child: the
# real runner, minus the GPU and the model. The first argument lists the
# pages whose OCR raises.
_RUNNER_WITHOUT_MODEL = """
import sys
from shelf.worker import olmocr_runner as r

failing = {int(n) for n in sys.argv.pop(1).split(",") if n}

def ocr_page(model, processor, device, path, page_num, existing=""):
    if page_num in failing:
        raise RuntimeError("out of memory")
    return f"text of page {page_num}"

r.detect_hardware = lambda: {}
r.build_profile = lambda hardware: {}
r.load_model = lambda profile: (None, None, None)
r.ocr_page = ocr_page
r.main()
"""


async def _run_job_through_runner(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    failing: str,
    delivered: int = 1,
) -> tuple[uuid.UUID, list[str]]:
    """Dispatch one GPU OCR message for a three-page PDF through the
    worker's own ``_process`` and a real runner process. Returns the
    attachment id and what happened to the message and the queue."""
    import fitz

    from shelf.services import issue_reporting
    from shelf.worker import __main__ as worker_main
    from shelf.worker import olmocr as olmocr_mod

    async def fake_presign_upload(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)
    monkeypatch.setattr(olmocr_mod, "_RUNNER_LOG_DIR", tmp_path)

    real_exec = asyncio.create_subprocess_exec

    async def exec_without_model(*cmd: str, **kwargs: Any) -> Any:
        python, dash_m, module, *paths = cmd
        assert (dash_m, module) == ("-m", "shelf.worker.olmocr_runner")
        return await real_exec(
            python, "-c", _RUNNER_WITHOUT_MODEL, failing, *paths, **kwargs
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_without_model)

    events: list[str] = []

    def record(name: str) -> Any:
        async def fake(_aid: uuid.UUID) -> bool:
            events.append(name)
            return True

        return fake

    monkeypatch.setattr(olmocr_mod.queue, "publish_extract", record("extract"))
    monkeypatch.setattr(olmocr_mod.queue, "publish_outline", record("outline"))

    doc = fitz.open()
    for _ in range(3):
        doc.new_page()
    slug = await _login(client)
    att = await _make_pdf_attachment(client, slug, doc.tobytes())
    events.clear()

    class Msg:
        data = json.dumps({"attachment_id": att["id"]}).encode()
        metadata = type("M", (), {"num_delivered": delivered})()

        async def ack(self) -> None:
            events.append("ack")

        async def nak(self, delay: int = 0) -> None:
            events.append("nak")

    spec = worker_main.SPECS["ocr-gpu"]
    await worker_main._process(
        spec.name,
        Msg(),
        worker_main._load_callable(spec.handler_path),
        worker_main._load_callable(spec.terminal_path),
    )
    await issue_reporting.drain()
    return uuid.UUID(att["id"]), events


async def _ocr_result(aid: uuid.UUID) -> tuple[Any, list[Any]]:
    from sqlalchemy import select

    from shelf.db import session_factory
    from shelf.models import AttachmentDerivation, AttachmentProcessing

    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, aid)
        derivations = (
            await db.execute(
                select(AttachmentDerivation).where(
                    AttachmentDerivation.attachment_id == aid
                )
            )
        ).scalars()
        return proc, list(derivations)


async def test_every_page_failing_retries_then_marks_failed(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """From the runner's exit code to the row: no OCR copy, no follow-up
    job, a redelivery first and ``failed`` once those run out."""
    from shelf.worker import __main__ as worker_main

    aid, events = await _run_job_through_runner(
        client, monkeypatch, tmp_path, failing="1,2,3"
    )
    proc, derivations = await _ocr_result(aid)
    assert events == ["nak"]
    assert derivations == []
    assert proc.ocr_status == "running"
    assert proc.outline_status == "untouched"
    assert (proc.progress_done, proc.progress_total) == (3, 3)
    assert "all 3 pages failed" in caplog.text
    assert "RuntimeError: out of memory" in caplog.text

    aid, events = await _run_job_through_runner(
        client,
        monkeypatch,
        tmp_path,
        failing="1,2,3",
        delivered=worker_main.MAX_DELIVERIES,
    )
    proc, derivations = await _ocr_result(aid)
    assert events == ["ack"]
    assert derivations == []
    assert proc.ocr_status == "failed"
    assert proc.ocr_completed_at is None


async def test_some_pages_failing_keeps_the_result_and_logs_which(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    aid, events = await _run_job_through_runner(
        client, monkeypatch, tmp_path, failing="1,3"
    )
    proc, derivations = await _ocr_result(aid)
    assert events == ["outline", "extract", "ack"]
    assert [d.kind for d in derivations] == ["ocr"]
    assert proc.ocr_status == "done"

    warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "shelf.worker.olmocr" and r.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert str(aid) in warnings[0]
    assert "2 of 3 pages failed: 1, 3" in warnings[0]
    # The reason for each page is only in the runner's log, so it stays.
    assert "1: ERROR RuntimeError: out of memory" in (
        tmp_path / f"{aid}.log"
    ).read_text()


async def test_clean_run_logs_no_failure_and_removes_the_runner_log(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    aid, events = await _run_job_through_runner(
        client, monkeypatch, tmp_path, failing=""
    )
    proc, _ = await _ocr_result(aid)
    assert events == ["outline", "extract", "ack"]
    assert proc.ocr_status == "done"
    assert "pages failed" not in caplog.text
    assert not (tmp_path / f"{aid}.log").exists()
