"""How an OCR job ends when its program is ended by a signal, for both
engines: a kill from outside is a failure that is retried and then marked,
only the worker's own signal is a cancellation.

A small stand-in script runs as a real child process in place of the OCR
program, and every job goes through the runner's ``_process``.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import pytest_asyncio
from httpx import AsyncClient
from obstore.store import MemoryStore

from shelf.db import session_factory
from shelf.models import AttachmentProcessing
from shelf.services import issue_reporting, storage
from shelf.worker import __main__ as runner
from shelf.worker import ocr, olmocr
from shelf.worker._db_client import SqlBackend

from .helpers import QueueMessage
from .test_ocr_worker import _login, _make_pdf_attachment

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs POSIX signals")

# argv: mode, directory for the marker files.
STAND_IN = """
import os, pathlib, signal, sys, time
mode, marks = sys.argv[1], pathlib.Path(sys.argv[2])
print("Parsing 3 pages with the stand-in", file=sys.stderr, flush=True)

def on_term(*_):
    (marks / "term").touch()
    if mode == "exits-1-on-term":
        sys.exit(1)
    while mode == "dies-of-term-later" and not (marks / "go").exists():
        time.sleep(0.01)
    if mode == "dies-of-term-later":
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), signal.SIGTERM)

if mode == "killed":
    os.kill(os.getpid(), signal.SIGKILL)
if mode != "dies-of-term":
    signal.signal(signal.SIGTERM, on_term)
(marks / "ready").touch()
while True:
    time.sleep(0.01)
"""


@dataclass
class Job:
    engine: ModuleType
    spec: runner.ConsumerSpec
    aid: uuid.UUID
    marks: Path
    set_mode: Callable[[str], None]
    started: list[int]

    async def deliver(self, delivery: int = 1) -> list[str]:
        """One delivery through the runner; what was done with the message."""
        msg = QueueMessage(self.aid, delivery)
        await runner._process(
            self.spec.name,
            msg,
            runner._load_callable(self.spec.handler_path),
            runner._load_callable(self.spec.terminal_path),
        )
        await issue_reporting.drain()
        return msg.answers

    async def status(self) -> str:
        row = await SqlBackend().get_processing(self.aid)
        assert row is not None
        return row.ocr_status

    async def set_status(self, status: str) -> None:
        """As the API does for a person, not through the workers' own path."""
        async with session_factory() as db:
            row = await db.get(AttachmentProcessing, self.aid)
            assert row is not None
            row.ocr_status = status
            await db.commit()

    async def marked(self, name: str) -> None:
        async with asyncio.timeout(60):
            while not (self.marks / name).exists():  # noqa: ASYNC110
                await asyncio.sleep(0.01)


@pytest_asyncio.fixture(params=["ocr", "ocr-gpu"])
async def job(
    request: pytest.FixtureRequest,
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> AsyncIterator[Job]:
    engine = {"ocr": ocr, "ocr-gpu": olmocr}[request.param]
    storage._store = MemoryStore()

    async def presign(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", presign)
    monkeypatch.setattr(olmocr, "_RUNNER_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(engine, "CANCEL_POLL_INTERVAL", 0.05)
    att = await _make_pdf_attachment(client, await _login(client), b"%PDF-1.4")

    mode = ["dies-of-term"]
    started: list[int] = []
    real_exec = asyncio.create_subprocess_exec

    async def exec_stand_in(*_cmd: str, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real_exec(
            sys.executable, "-c", STAND_IN, mode[0], str(tmp_path), **kwargs
        )
        started.append(proc.pid)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", exec_stand_in)
    yield Job(
        engine,
        runner.SPECS[request.param],
        uuid.UUID(att["id"]),
        tmp_path,
        lambda m: mode.__setitem__(0, m),
        started,
    )
    storage.reset_store()


async def _while_running(job: Job, act: Awaitable[None], delivery: int = 1) -> list[str]:
    """Deliver the job and run ``act`` once the stand-in is up."""

    async def when_ready() -> None:
        await job.marked("ready")
        await act

    async with asyncio.timeout(120):
        answers, _ = await asyncio.gather(job.deliver(delivery), when_ready())
    return answers


async def test_killed_program_is_retried_then_marked_failed(
    job: Job, caplog: pytest.LogCaptureFixture
) -> None:
    job.set_mode("killed")
    for delivery in range(1, runner.MAX_DELIVERIES):
        assert await job.deliver(delivery) == ["nak 10"]
        assert await job.status() == "running"
    assert "killed by signal 9" in caplog.text

    assert await job.deliver(runner.MAX_DELIVERIES) == ["ack"]
    assert await job.status() == "failed"
    assert len(job.started) == runner.MAX_DELIVERIES


@pytest.mark.parametrize("job", ["ocr-gpu"], indirect=True)
async def test_killed_gpu_runner_keeps_its_log(job: Job) -> None:
    job.set_mode("killed")
    await job.deliver()
    log = job.marks / "logs" / f"{job.aid}.log"
    assert "Parsing 3 pages" in log.read_text()


@pytest.mark.parametrize("mode", ["dies-of-term", "ignores-term", "exits-1-on-term"])
async def test_cancelled_run_ends_as_cancelled(
    job: Job, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However the program reacts to SIGTERM, also when it takes a SIGKILL."""
    if mode == "ignores-term":
        monkeypatch.setattr(job.engine, "CANCEL_GRACE_SECONDS", 0.1)
    job.set_mode(mode)
    answers = await _while_running(
        job, job.set_status("cancelled"), runner.MAX_DELIVERIES
    )
    assert answers == ["ack"]
    assert await job.status() == "cancelled"


async def test_cancelled_run_stays_cancelled_when_the_status_moves_on(job: Job) -> None:
    """Queued again while the program is still ending: the old run is no
    failure, and the new request keeps its status."""

    async def cancel_then_queue_again() -> None:
        await job.set_status("cancelled")
        await job.marked("term")
        await job.set_status("queued")
        (job.marks / "go").touch()

    job.set_mode("dies-of-term-later")
    assert await _while_running(job, cancel_then_queue_again()) == ["ack"]
    assert await job.status() == "queued"


@pytest.mark.parametrize("delivery", [1, runner.MAX_DELIVERIES])
async def test_cancellation_survives_a_kill_from_outside(
    job: Job, delivery: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled, but the program is killed by something else before the
    worker sees it, on the first and on the last delivery."""
    monkeypatch.setattr(job.engine, "CANCEL_POLL_INTERVAL", 3600)

    async def cancel_then_kill() -> None:
        await job.set_status("cancelled")
        os.kill(job.started[0], signal.SIGKILL)

    answers = await _while_running(job, cancel_then_kill(), delivery)
    if delivery < runner.MAX_DELIVERIES:
        assert answers == ["nak 10"]
        # The redelivery sees the cancellation and starts nothing.
        assert await job.deliver(delivery + 1) == ["ack"]
        assert len(job.started) == 1
    else:
        assert answers == ["ack"]
    assert await job.status() == "cancelled"
