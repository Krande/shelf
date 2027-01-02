"""A job's PDFs, on local disk rather than in memory.

A scan can be hundreds of MB, and several jobs run side by side, so the
workers move objects between the store and files in pieces, and hand the
libraries a path or an open file.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import shutil
import tempfile
from collections.abc import Buffer, Callable, Iterator
from pathlib import Path

import obstore

from ..services import storage

log = logging.getLogger(__name__)

# How much of an object is in memory while it is written to disk.
CHUNK_BYTES = 8 * 1024 * 1024
# Parts of a multipart upload held in memory at once.
UPLOAD_CONCURRENCY = 4

_DIR_PREFIX = "shelf-job-"
_DIR_ATTEMPTS = 5


@contextlib.contextmanager
def scratch_dir() -> Iterator[Path]:
    """A directory for one job's files, removed however the job ends.

    A process that is killed can't remove it. The lock held on it here is
    what tells ``remove_abandoned_dirs`` that nobody uses it any more, so
    it is held until the directory is gone. Removing it never fails the
    job, whose result may be committed by then.
    """
    for _ in range(_DIR_ATTEMPTS):
        path = Path(tempfile.mkdtemp(prefix=_DIR_PREFIX))
        with _locked(path) as locked:
            # Another worker may have taken it for abandoned before it
            # was locked. ``locked`` is None where there are no locks.
            if locked is False or not path.exists():
                continue
            try:
                yield path
            finally:
                shutil.rmtree(path, ignore_errors=True)
            return
    raise RuntimeError("could not make a temporary directory for the job")


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[bool | None]:
    """Lock a directory, if nobody else has. Yields whether it did, or None
    on Windows, which has no ``fcntl``."""
    try:
        import fcntl
    except ImportError:
        yield None
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        yield False
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def remove_abandoned_dirs() -> None:
    """Remove what jobs of a killed worker left on disk. In a pod the
    temporary directory outlives a restart of the container."""
    for path in Path(tempfile.gettempdir()).glob(f"{_DIR_PREFIX}*"):
        with contextlib.suppress(OSError), _locked(path) as abandoned:
            if abandoned:
                log.warning("removing %s, left by a worker that was killed", path)
                shutil.rmtree(path, ignore_errors=True)


def check_pdf_written(path: Path) -> None:
    """MuPDF can return without an error when the disk is full, and leave a
    PDF that stops short."""
    with open(path, "rb") as f:
        f.seek(max(0, path.stat().st_size - 32))
        if b"%%EOF" not in f.read():
            raise RuntimeError(
                "the PDF could not be written completely; the disk may be full"
            )


async def fetch_file(key: str, path: Path) -> str:
    """Write the object to ``path``; returns its SHA-256."""
    with open(path, "wb") as f:  # noqa: ASYNC230 (local; the writes are in a thread)
        return await _read(key, f.write)


async def hash_object(key: str) -> str:
    """The object's SHA-256, without keeping any of it."""
    return await _read(key, None)


async def _read(key: str, write: Callable[[Buffer], object] | None) -> str:
    res = await obstore.get_async(storage.get_store(), key)
    digest = hashlib.sha256()
    read = 0

    def take(chunk: Buffer) -> None:
        digest.update(chunk)
        if write is not None:
            write(chunk)

    async for chunk in res.stream(min_chunk_size=CHUNK_BYTES):
        read += len(chunk)
        await asyncio.to_thread(take, chunk)
    if read != res.meta["size"]:
        raise RuntimeError(f"storage sent {read} of {res.meta['size']} bytes")
    return digest.hexdigest()


async def put_file(key: str, source: Path | bytes) -> None:
    """Upload a new object that no row names yet, from a file or bytes.

    A failed upload may have arrived all the same, so it is deleted.
    """
    try:
        await obstore.put_async(
            storage.get_store(), key, source, max_concurrency=UPLOAD_CONCURRENCY
        )
    except BaseException:  # a cancelled task too
        await storage.discard_objects([key])
        raise
