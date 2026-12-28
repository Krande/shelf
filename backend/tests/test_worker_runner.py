"""The runner's own decisions: how each delivery is answered, and which
consumers a worker runs."""

from __future__ import annotations

import logging
import uuid

import pytest

from shelf.config import settings
from shelf.worker import __main__ as runner

from .helpers import QueueMessage


class Recorder:
    """A handler and its terminal marker, either of which can fail."""

    def __init__(self, *, handler_fails: bool = False, marker_fails: bool = False) -> None:
        self.handler_fails = handler_fails
        self.marker_fails = marker_fails
        self.handled: list[str] = []
        self.marked_failed: list[str] = []

    async def handler(self, attachment_id: str) -> None:
        self.handled.append(attachment_id)
        if self.handler_fails:
            raise RuntimeError("handler failed")

    async def terminal(self, attachment_id: str) -> None:
        self.marked_failed.append(attachment_id)
        if self.marker_fails:
            raise RuntimeError("marking failed")

    async def deliver(self, msg: QueueMessage) -> list[str]:
        await runner._process("extract", msg, self.handler, self.terminal)
        return msg.answers


@pytest.fixture(autouse=True)
def no_failure_reports(monkeypatch: pytest.MonkeyPatch) -> None:
    """These jobs have no row in the database to report on."""
    monkeypatch.setattr(runner, "_report_failure", lambda *_, **__: None)


@pytest.mark.parametrize(
    "data",
    [b"not json", b"\xff\xfe", b"{}", b"[]", b"null"],
    ids=["not json", "not utf-8", "no id", "a list", "null"],
)
async def test_unreadable_message_is_acknowledged(data: bytes) -> None:
    """Delivering it again could never help."""
    worker = Recorder()
    msg = QueueMessage(uuid.uuid4())
    msg.data = data
    assert await worker.deliver(msg) == ["ack"]
    assert worker.handled == []
    assert worker.marked_failed == []


async def test_success_is_acknowledged() -> None:
    worker = Recorder()
    aid = uuid.uuid4()
    assert await worker.deliver(QueueMessage(aid)) == ["ack"]
    assert worker.handled == [str(aid)]
    assert worker.marked_failed == []


@pytest.mark.parametrize("delivery", range(1, runner.MAX_DELIVERIES))
async def test_failure_below_the_limit_is_handed_back(delivery: int) -> None:
    worker = Recorder(handler_fails=True)
    assert await worker.deliver(QueueMessage(uuid.uuid4(), delivery)) == ["nak 10"]
    assert worker.marked_failed == []


@pytest.mark.parametrize("marker_fails", [False, True])
async def test_failure_at_the_limit_is_marked_and_acknowledged(
    marker_fails: bool,
) -> None:
    worker = Recorder(handler_fails=True, marker_fails=marker_fails)
    aid = uuid.uuid4()
    msg = QueueMessage(aid, runner.MAX_DELIVERIES)
    assert await worker.deliver(msg) == ["ack"]
    assert worker.marked_failed == [str(aid)]


def _chosen(monkeypatch: pytest.MonkeyPatch, value: str | None) -> list[str]:
    if value is None:
        monkeypatch.delenv("SHELF_WORKER_CONSUMERS", raising=False)
    else:
        monkeypatch.setenv("SHELF_WORKER_CONSUMERS", value)
    return [spec.name for spec in runner._selected_consumers()]


def test_consumers_default_to_everything_but_the_gpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _chosen(monkeypatch, None) == ["extract", "ocr", "outline", "convert"]


def test_consumers_are_chosen_by_name(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert _chosen(monkeypatch, "ocr-gpu") == ["ocr-gpu"]
    assert _chosen(monkeypatch, " outline , ,extract,") == ["outline", "extract"]
    assert caplog.records == []

    assert _chosen(monkeypatch, "extract,nonsense") == ["extract"]
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "'nonsense'" in caplog.text


@pytest.mark.parametrize(
    ("url", "consumers"), [("", "extract"), ("nats://127.0.0.1:1", "nonsense")]
)
async def test_worker_exits_without_a_queue_or_a_consumer(
    url: str, consumers: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "nats_url", url)
    monkeypatch.setenv("SHELF_WORKER_CONSUMERS", consumers)
    with pytest.raises(SystemExit) as stopped:
        await runner._run()
    assert stopped.value.code == 2


@pytest.mark.parametrize("name", list(runner.SPECS))
def test_every_consumer_loads_its_handlers(name: str) -> None:
    """And its settings carry the delivery limit and the long ack wait."""
    spec = runner.SPECS[name]
    assert callable(runner._load_callable(spec.handler_path))
    assert callable(runner._load_callable(spec.terminal_path))
    config = runner._consumer_config(spec)
    assert (config.durable_name, config.filter_subject) == (spec.durable, spec.subject)
    assert (config.max_deliver, config.ack_wait) == (3, 3600)
