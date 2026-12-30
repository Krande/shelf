"""Publishing and the worker after the queue server lost its data.

The same scenarios run twice: on ``FakeServer``, an in-memory stand-in for
the part of JetStream used here, and on a real nats-server, which is
skipped where no ``nats-server`` is on PATH.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import signal
import socket
import subprocess
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import nats
import pytest
import pytest_asyncio
from nats.errors import ConnectionClosedError
from nats.errors import TimeoutError as NatsTimeoutError
from nats.js.api import ConsumerConfig, StreamConfig
from nats.js.errors import (
    BadRequestError,
    NoStreamResponseError,
    NotFoundError,
    ServiceUnavailableError,
)

from shelf.config import settings
from shelf.services import queue
from shelf.worker import __main__ as runner

from .helpers import QueueMessage

STREAM = queue.STREAM_NAME
EXTRACT = runner.SPECS["extract"]

# ── the two servers ──────────────────────────────────────────────────────


class FakeServer:
    """One JetStream account in memory. Doubles as nats-py's client, its
    JetStream context and (``FakePull``) its pull subscription."""

    def __init__(self) -> None:
        self.streams: dict[str, StreamConfig] = {}
        self.consumers: dict[str, ConsumerConfig] = {}
        self.jobs: list[tuple[str, bytes]] = []
        self.broken = False
        self.clients: list[FakeClient] = []

    async def connect(self, *_: object, **__: object) -> FakeClient:
        self.clients.append(FakeClient(self))
        return self.clients[-1]

    # What a test does to the server.
    async def restart_empty(self) -> None:
        self.streams, self.consumers, self.jobs = {}, {}, []

    async def delete_stream(self) -> None:
        await self.restart_empty()

    async def delete_consumer(self, name: str) -> None:
        del self.consumers[name]

    async def change_stream(self, **settings_: Any) -> None:
        self.streams[STREAM] = self.streams[STREAM].evolve(**settings_)

    async def change_consumer(self, name: str, **settings_: Any) -> None:
        self.consumers[name] = self.consumers[name].evolve(**settings_)

    async def stream_config(self) -> StreamConfig | None:
        return self.streams.get(STREAM)

    async def consumer_config(self, name: str) -> ConsumerConfig | None:
        return self.consumers.get(name)

    async def waiting(self) -> int:
        return len(self.jobs)

    async def stop(self) -> None: ...


class FakeClient:
    def __init__(self, server: FakeServer) -> None:
        self.server = server
        self.is_closed = False

    @property
    def is_connected(self) -> bool:
        return not self.is_closed

    async def close(self) -> None:
        self.is_closed = True

    drain = close

    def jetstream(self) -> FakeClient:
        return self

    def _api(self) -> FakeServer:
        if self.is_closed:
            raise ConnectionClosedError
        if self.server.broken:
            raise ServiceUnavailableError
        return self.server

    async def add_stream(self, config: StreamConfig) -> None:
        name = str(config.name)
        if self._api().streams.setdefault(name, config) != config:
            raise BadRequestError(code=400, err_code=10058, description="name in use")

    async def publish(self, subject: str, payload: bytes) -> None:
        if self.is_closed:
            raise ConnectionClosedError
        if self.server.broken or STREAM not in self.server.streams:
            raise NoStreamResponseError
        self.server.jobs.append((subject, payload))

    async def consumer_info(self, stream: str, name: str) -> None:
        if name not in self._api().consumers or stream not in self.server.streams:
            raise NotFoundError(code=404)

    async def add_consumer(self, stream: str, config: ConsumerConfig) -> None:
        if stream not in self._api().streams:
            raise NotFoundError(code=404)
        self.server.consumers[str(config.durable_name)] = config

    async def pull_subscribe_bind(self, consumer: str, stream: str) -> FakePull:
        return FakePull(self, consumer)


class FakePull:
    def __init__(self, client: FakeClient, consumer: str) -> None:
        self.client = client
        self.consumer = consumer

    async def fetch(self, batch: int, timeout: float) -> list[QueueMessage]:  # noqa: ASYNC109
        end = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < end:
            server = self.client._api()
            config = server.consumers.get(self.consumer)
            if config is None or STREAM not in server.streams:
                raise ServiceUnavailableError
            for job in server.jobs:
                if job[0] == config.filter_subject:
                    server.jobs.remove(job)
                    return [QueueMessage(json.loads(job[1])["attachment_id"])]
            await asyncio.sleep(0.005)
        raise NatsTimeoutError

    async def unsubscribe(self) -> None: ...


class RealServer:
    """A nats-server process with its own storage directory."""

    def __init__(self, binary: str, root: Path) -> None:
        self.binary = binary
        self.root = root
        self.starts = 0
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.url = f"nats://127.0.0.1:{self.port}"

    def _spawn(self) -> None:
        self.starts += 1
        storage = str(self.root / str(self.starts))
        self.process = subprocess.Popen(
            [self.binary, "-js", "-sd", storage, "-a", "127.0.0.1", "-p", str(self.port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    async def start(self) -> None:
        self._spawn()
        async with asyncio.timeout(60):
            # The port first: nats-py waits two seconds after a refused try.
            while True:
                try:
                    socket.create_connection(("127.0.0.1", self.port), 1).close()
                    async with self.admin() as js:
                        await js.account_info()
                    return
                except Exception:
                    await asyncio.sleep(0.02)

    async def stop(self) -> None:
        self.process.kill()
        self.process.wait()

    @asynccontextmanager
    async def admin(self) -> AsyncIterator[Any]:
        """A connection of the test's own, beside the one under test."""

        async def quiet(_: Exception) -> None: ...

        nc = await nats.connect(self.url, allow_reconnect=False, error_cb=quiet)
        try:
            yield nc.jetstream()
        finally:
            await nc.close()

    async def restart_empty(self) -> None:
        await self.stop()
        await self.start()

    async def delete_stream(self) -> None:
        async with self.admin() as js:
            await js.delete_stream(STREAM)

    async def delete_consumer(self, name: str) -> None:
        async with self.admin() as js:
            await js.delete_consumer(STREAM, name)

    async def change_stream(self, **settings_: Any) -> None:
        async with self.admin() as js:
            config = (await js.stream_info(STREAM)).config
            await js.update_stream(config.evolve(**settings_))

    async def change_consumer(self, name: str, **settings_: Any) -> None:
        async with self.admin() as js:
            config = (await js.consumer_info(STREAM, name)).config
            await js.add_consumer(STREAM, config.evolve(**settings_))

    async def stream_config(self) -> StreamConfig | None:
        async with self.admin() as js:
            try:
                return (await js.stream_info(STREAM)).config  # type: ignore[no-any-return]
            except NotFoundError:
                return None

    async def consumer_config(self, name: str) -> ConsumerConfig | None:
        async with self.admin() as js:
            try:
                return (await js.consumer_info(STREAM, name)).config  # type: ignore[no-any-return]
            except NotFoundError:
                return None

    async def waiting(self) -> int:
        async with self.admin() as js:
            return int((await js.stream_info(STREAM)).state.messages)


Server = FakeServer | RealServer


def _forget_connection() -> None:
    queue._nc = None
    queue._js = None
    queue._last_connect_failure = None


@pytest_asyncio.fixture(params=["fake", "nats-server"])
async def server(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> AsyncIterator[Server]:
    _forget_connection()
    server: Server
    if request.param == "fake":
        server = FakeServer()
        monkeypatch.setattr(nats, "connect", server.connect)
        monkeypatch.setattr(settings, "nats_url", "nats://fake")
    else:
        binary = shutil.which("nats-server")
        if binary is None:
            pytest.skip("no nats-server on PATH; the fake server covers the logic")
        server = RealServer(binary, tmp_path)
        await server.start()
        monkeypatch.setattr(settings, "nats_url", server.url)
    yield server
    await queue.close()
    await server.stop()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    """For faults a real server can't be made to have on demand."""
    _forget_connection()
    server = FakeServer()
    monkeypatch.setattr(nats, "connect", server.connect)
    monkeypatch.setattr(settings, "nats_url", "nats://fake")
    return server


# ── the worker under test ────────────────────────────────────────────────


class Workers:
    """Whole workers (``_run``) whose handler only notes what it was given."""

    def __init__(self) -> None:
        self.received: list[str] = []
        self.tasks: list[asyncio.Task[None]] = []

    async def start(self, server: Server, count: int = 1) -> None:
        self.tasks += [asyncio.create_task(runner._run()) for _ in range(count)]
        await self.until(
            lambda: all(not t.done() for t in self.tasks), "the workers run"
        )
        await self.consumer_exists(server)

    async def consumer_exists(self, server: Server) -> None:
        async with asyncio.timeout(60):
            while await server.consumer_config(EXTRACT.durable) is None:  # noqa: ASYNC110
                await asyncio.sleep(0.01)

    async def until(self, met: Callable[[], bool], what: str) -> None:
        try:
            async with asyncio.timeout(60):
                while not met():  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
        except TimeoutError:
            pytest.fail(f"never happened: {what}")

    async def handle(self, attachment_id: str) -> None:
        self.received.append(attachment_id)

    async def expect(self, *ids: uuid.UUID) -> None:
        """All of ``ids`` arrive, and each once."""
        wanted = sorted(str(i) for i in ids)
        await self.until(lambda: len(self.received) >= len(wanted), "jobs arrive")
        assert sorted(self.received) == wanted
        self.received.clear()


@pytest_asyncio.fixture
async def workers(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Workers]:
    w = Workers()
    monkeypatch.setenv("SHELF_WORKER_CONSUMERS", EXTRACT.name)
    monkeypatch.setattr(runner, "_load_callable", lambda _path: w.handle)
    monkeypatch.setattr(runner, "FETCH_TIMEOUT", 0.3)
    monkeypatch.setattr(runner, "REPAIR_PAUSE_SECONDS", 0.05, raising=False)
    yield w
    for task in w.tasks:
        task.cancel()
    await asyncio.gather(*w.tasks, return_exceptions=True)
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().remove_signal_handler(sig)


async def _publish(count: int = 1) -> list[uuid.UUID]:
    ids = [uuid.uuid4() for _ in range(count)]
    sent = await asyncio.gather(*(queue.publish_extract(i) for i in ids))
    assert sent == [True] * count
    return ids


# ── publishing ───────────────────────────────────────────────────────────


async def test_publishing_makes_a_deleted_stream_again(server: Server) -> None:
    await _publish()
    before = await server.stream_config()
    await server.delete_stream()

    await _publish()
    assert await server.stream_config() == before
    assert await server.waiting() == 1


async def test_many_publishes_at_once_repair_one_stream(server: Server) -> None:
    await _publish()
    await server.delete_stream()
    await _publish(20)
    assert await server.waiting() == 20


async def test_an_existing_stream_keeps_its_settings(server: Server) -> None:
    """Also when they differ from the ones a new stream gets."""
    await _publish()
    await server.change_stream(max_msgs=1000)
    before = await server.stream_config()

    await queue.close()
    await _publish()
    js = await queue._connect()
    assert js is not None
    await queue.ensure_stream(js)
    assert await server.stream_config() == before
    assert await server.waiting() == 2


async def test_publish_returns_false_when_the_stream_cannot_be_made(
    fake: FakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    await _publish()
    await fake.delete_stream()
    fake.broken = True
    assert await queue.publish_extract(uuid.uuid4()) is False

    fake.broken = False
    await _publish()
    assert await fake.waiting() == 1


async def test_connecting_tells_an_existing_stream_from_a_real_error(
    fake: FakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="shelf.services.queue")
    await _publish()
    await fake.change_stream(max_msgs=1000)
    await queue.close()
    await _publish()
    assert [r.levelno for r in caplog.records] == [logging.DEBUG]
    assert "exists with other settings" in caplog.text

    caplog.clear()
    await queue.close()
    fake.broken = True
    assert await queue._connect() is not None
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "could not make stream" in caplog.text


@pytest.mark.parametrize("hangs", ["publish", "add_stream"])
async def test_one_limit_covers_sending_and_repairing(
    fake: FakeServer, hangs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _publish()
    await fake.delete_stream()

    async def hang(*_: object, **__: object) -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(FakeClient, hangs, hang)
    monkeypatch.setattr(queue, "PUBLISH_DEADLINE_SECONDS", 0.1)
    assert await asyncio.wait_for(queue.publish_extract(uuid.uuid4()), 60) is False


# ── the worker ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("fault", ["stream deleted", "restarted empty"])
@pytest.mark.parametrize("count", [1, 2])
async def test_worker_goes_on_after_the_stream_is_lost(
    server: Server, workers: Workers, fault: str, count: int
) -> None:
    await workers.start(server, count)
    await workers.expect(*await _publish(3))
    before = await server.consumer_config(EXTRACT.durable)

    if fault == "stream deleted":
        await server.delete_stream()
    else:
        await server.restart_empty()
    await workers.expect(*await _publish(3))
    assert await server.consumer_config(EXTRACT.durable) == before
    # And it stays that way.
    await workers.expect(*await _publish(3))


async def test_worker_makes_the_stream_again_without_a_publish(
    server: Server, workers: Workers
) -> None:
    await workers.start(server)
    before = await server.stream_config()
    await server.delete_stream()
    await workers.consumer_exists(server)
    assert await server.stream_config() == before


@pytest.mark.parametrize("count", [1, 2])
async def test_worker_goes_on_after_its_consumer_is_deleted(
    server: Server, workers: Workers, count: int
) -> None:
    await workers.start(server, count)
    before = await server.consumer_config(EXTRACT.durable)
    await server.delete_consumer(EXTRACT.durable)
    await workers.expect(*await _publish(3))
    assert await server.consumer_config(EXTRACT.durable) == before


async def test_worker_goes_on_after_its_connection_closed(
    server: Server, workers: Workers
) -> None:
    """The client closes for good when reconnecting failed too often."""
    await workers.start(server)
    assert queue._nc is not None
    await queue._nc.close()
    await workers.expect(*await _publish())


async def test_repair_leaves_an_existing_consumer_alone(server: Server) -> None:
    js = await queue._connect()
    assert js is not None
    await runner._repair(EXTRACT)
    await server.change_consumer(EXTRACT.durable, ack_wait=60)
    before = await server.consumer_config(EXTRACT.durable)
    await runner._repair(EXTRACT)
    assert await server.consumer_config(EXTRACT.durable) == before


async def test_worker_waits_longer_each_time_the_repair_fails(
    fake: FakeServer, workers: Workers, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "REPAIR_PAUSE_SECONDS", 1.0)
    monkeypatch.setattr(runner, "REPAIR_PAUSE_MAX_SECONDS", 30.0)
    pauses: list[float] = []

    async def note(_stop: asyncio.Event, seconds: float) -> None:
        pauses.append(seconds)
        await asyncio.sleep(0)
        if len(pauses) == 7:
            fake.broken = False

    monkeypatch.setattr(runner, "_wait", note)
    await workers.start(fake)
    fake.broken = True
    await workers.until(lambda: len(pauses) >= 7, "seven tries")
    await workers.expect(*await _publish())
    assert pauses == [1, 2, 4, 8, 16, 30, 30]

    # Healthy again, so the next fault starts from the short pause.
    await fake.delete_consumer(EXTRACT.durable)
    await workers.expect(*await _publish())
    assert pauses[7:] == [1]


async def test_shutdown_ends_the_pause() -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().call_soon(stop.set)
    await asyncio.wait_for(runner._wait(stop, 3600), 60)


@pytest.mark.parametrize("delivery", [1, runner.MAX_DELIVERIES])
async def test_a_finished_job_whose_ack_cannot_be_sent_is_no_failure(
    delivery: int, caplog: pytest.LogCaptureFixture
) -> None:
    """The connection closed while the job ran."""
    failed: list[str] = []

    async def handler(_: str) -> None: ...

    async def terminal(attachment_id: str) -> None:
        failed.append(attachment_id)

    class Unanswerable(QueueMessage):
        async def ack(self) -> None:
            raise ConnectionClosedError

        async def nak(self, delay: float | None = None) -> None:
            raise ConnectionClosedError

    await runner._process("extract", Unanswerable(uuid.uuid4(), delivery), handler, terminal)
    assert failed == []
    assert "ack or nak not sent" in caplog.text
