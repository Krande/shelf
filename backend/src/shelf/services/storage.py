"""Object-storage service.

Thin wrapper over obstore so the rest of the app talks to one interface
regardless of whether the backend is S3-compatible (Garage, AWS, MinIO),
Azure Blob, GCS, or a local filesystem. The backend is chosen by config.
"""

import asyncio
import hashlib
import logging
import secrets
import uuid
from collections.abc import AsyncIterator, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
import obstore
from obstore import (
    copy_async,
    delete_async,
    head_async,
    list_with_delimiter_async,
    sign_async,
)
from obstore.exceptions import InvalidPathError, NotFoundError
from obstore.store import (
    AzureStore,
    GCSStore,
    LocalStore,
    MemoryStore,
    ObjectStore,
    S3Store,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import Attachment, AttachmentDerivation

DEFAULT_PRESIGN_TTL = timedelta(minutes=15)

# How long one "is it there?" lookup may take. obstore retries a failing
# store by itself, for minutes when connections hang.
LOOKUP_TIMEOUT_SECONDS = 10.0

# How long a listing may take to give its next page.
LIST_TIMEOUT_SECONDS = 60.0
LIST_PAGE = 1000

log = logging.getLogger(__name__)


class StorageUnavailableError(Exception):
    """Storage gave no usable answer, so nothing is known about the object."""


def _build_store(endpoint: str) -> ObjectStore:
    """Construct an object store bound to ``endpoint``.

    For now only S3-compatible stores are wired (Garage in dev/prod). The
    function is structured so AzureStore / GCSStore / LocalStore / MemoryStore
    can be selected by config later without changing call sites.

    Takes the endpoint as an argument rather than reading it from settings so
    the same construction (and its allow_http rule below) is shared by the
    server-side store and the browser-facing signing store.
    """
    return S3Store(
        bucket=settings.s3_bucket,
        endpoint=endpoint,
        region=settings.s3_region,
        access_key_id=settings.s3_access_key_id,
        secret_access_key=settings.s3_secret_access_key,
        virtual_hosted_style_request=False,
        # obstore's own HTTP client refuses a plaintext endpoint unless it's
        # opted into, failing with reqwest's "BadScheme" before a request is
        # sent. Presigned URLs hide this — those are handed to the browser (or
        # to httpx in read_object) and work regardless — so what breaks is
        # exactly the server-side calls: head, delete and copy. That made
        # object_exists() report False for objects that exist, and
        # ensure_original() silently skip the OCR snapshot.
        #
        # Scoped to http:// endpoints so a misconfigured https:// deployment
        # still fails loudly rather than quietly downgrading.
        client_options={"allow_http": endpoint.startswith("http://")},
    )


_store: ObjectStore | None = None
_browser_store_cache: ObjectStore | None = None


def get_store() -> ObjectStore:
    """The store used for server-side calls: head, delete, copy, put."""
    global _store
    if _store is None:
        _store = _build_store(settings.s3_endpoint)
    return _store


def _browser_store() -> ObjectStore:
    """The store used to sign URLs that are handed to a browser.

    Falls back to the server-side store when s3_endpoint_public is unset or
    identical, so single-network deployments keep exactly one store and the
    previous behaviour.
    """
    public = settings.s3_endpoint_public
    if not public or public == settings.s3_endpoint:
        return get_store()
    global _browser_store_cache
    if _browser_store_cache is None:
        _browser_store_cache = _build_store(public)
    return _browser_store_cache


def reset_store() -> None:
    """Force re-construction of both stores (used by tests)."""
    global _store, _browser_store_cache
    _store = None
    _browser_store_cache = None


SigningStore = S3Store | AzureStore | GCSStore


def _signing_store(store: ObjectStore) -> SigningStore:
    if not isinstance(store, S3Store | AzureStore | GCSStore):
        raise RuntimeError(
            f"presign requires a cloud-backed store; got {type(store).__name__}"
        )
    return store


async def presign_upload(
    key: str, expires_in: timedelta = DEFAULT_PRESIGN_TTL
) -> str:
    """Upload URL for a browser to PUT to - signed for the public endpoint."""
    return await sign_async(_signing_store(_browser_store()), "PUT", key, expires_in)


async def presign_download(
    key: str, expires_in: timedelta = DEFAULT_PRESIGN_TTL
) -> str:
    """Download URL for a browser to GET - signed for the public endpoint."""
    return await sign_async(_signing_store(_browser_store()), "GET", key, expires_in)


async def presign_download_internal(
    key: str, expires_in: timedelta = DEFAULT_PRESIGN_TTL
) -> str:
    """Download URL for this process to fetch, signed for the server-side
    endpoint so the request stays on the network the server already uses."""
    return await sign_async(_signing_store(get_store()), "GET", key, expires_in)


async def head_object(key: str) -> dict[str, object]:
    meta = await head_async(get_store(), key)
    return dict(meta)


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    modified: datetime
    etag: str | None


async def _look_up(key: str) -> dict[str, object] | None:
    """What storage says of the object, or None when it says there is none."""
    try:
        return await asyncio.wait_for(head_object(key), LOOKUP_TIMEOUT_SECONDS)
    # obstore reports a 404 as the builtin; its own class covers the rest.
    except (FileNotFoundError, NotFoundError):
        return None
    except Exception as e:
        raise StorageUnavailableError(f"{type(e).__name__}: {e}") from e


async def stored_size(key: str) -> int | None:
    """The object's size in bytes, or None when storage says it isn't there.

    Unlike ``object_exists``, any other failure (store down, access
    denied, timeout) raises ``StorageUnavailableError`` instead of
    reading as "missing": callers delete or refuse things on that answer.
    """
    head = await _look_up(key)
    if head is None:
        return None
    size = head.get("size")
    if not isinstance(size, int):
        raise StorageUnavailableError(f"no size in the answer for {key}")
    return size


async def stored_object(key: str) -> StoredObject | None:
    """The object as a listing shows it. Fails as ``stored_size`` does."""
    head = await _look_up(key)
    if head is None:
        return None
    size, modified, etag = head.get("size"), head.get("last_modified"), head.get("e_tag")
    if not isinstance(size, int) or not isinstance(modified, datetime):
        raise StorageUnavailableError(f"no size or date in the answer for {key}")
    return StoredObject(key, size, modified, etag if isinstance(etag, str) else None)


async def list_objects(directory: str) -> AsyncIterator[list[StoredObject]]:
    """Everything under ``directory``, page by page.

    Raises ``StorageUnavailableError`` when the listing can't be finished,
    so one that ends without an error is complete.
    """
    try:
        pages = aiter(obstore.list(get_store(), prefix=directory, chunk_size=LIST_PAGE))
        while True:
            page = await asyncio.wait_for(anext(pages, None), LIST_TIMEOUT_SECONDS)
            if page is None:
                return
            yield [
                StoredObject(m["path"], m["size"], m["last_modified"], m["e_tag"]) for m in page
            ]
    except Exception as e:
        raise StorageUnavailableError(f"{type(e).__name__}: {e}") from e


async def list_top_level() -> list[str]:
    """The names at the top of the bucket, directories with a ``/`` at the
    end. Fails as ``list_objects`` does."""
    try:
        top = await asyncio.wait_for(list_with_delimiter_async(get_store()), LIST_TIMEOUT_SECONDS)
    except InvalidPathError:
        # A key obstore can't represent, such as one with a control character.
        return ["(names that can't be shown)"]
    except Exception as e:
        raise StorageUnavailableError(f"{type(e).__name__}: {e}") from e
    return sorted(
        [*(f"{d}/" for d in top["common_prefixes"]), *(m["path"] for m in top["objects"])]
    )


async def object_sha256(key: str, client: httpx.AsyncClient) -> tuple[str, int] | None:
    """Reads the whole object: its SHA-256 and how many bytes that took.
    None when it isn't there; other failures as in ``stored_size``."""
    digest = hashlib.sha256()
    read = 0
    try:
        async with stream_object(key, client) as (_, chunks):
            async for chunk in chunks:
                digest.update(chunk)
                read += len(chunk)
    # Signing the URL fails with obstore's errors, or a RuntimeError.
    except Exception as e:
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
            return None
        raise StorageUnavailableError(f"{type(e).__name__}: {e}") from e
    return digest.hexdigest(), read


async def read_object(key: str) -> bytes:
    """Download an object's full body. Used by bulk-export ZIP
    assembly; the presign + httpx round-trip is the lowest-common-
    denominator path that works for every backend obstore supports.
    """
    url = await presign_download_internal(key)
    async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as c:
        r = await c.get(url)
        r.raise_for_status()
        return r.content


# Small enough that a stream of hundreds of objects stays within a few
# hundred KiB of buffering, large enough that per-chunk overhead (one CRC
# update and one socket write each) is noise.
STREAM_CHUNK_SIZE = 256 * 1024

# How often a read that drops mid-object is resumed with a Range request
# before the stream gives up.
_RESUME_ATTEMPTS = 3


def object_client() -> httpx.AsyncClient:
    """A pooled HTTP client for reading many objects in a row.

    One per bulk download rather than one per object, so hundreds of
    reads share a handful of connections. The timeout applies to each
    network operation, not the whole transfer: a large object read at
    the pace of a slow downloader must not be cut off just for taking a
    while.
    """
    return httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60.0))


@asynccontextmanager
async def stream_object(
    key: str, client: httpx.AsyncClient
) -> AsyncIterator[tuple[int | None, AsyncIterator[bytes]]]:
    """Open an object for streaming: yields ``(size, chunks)``.

    Entering raises if the object can't be fetched at all (missing key,
    store down), before a single byte is handed out, so a caller can skip
    it cleanly. ``size`` is the Content-Length when the store sends one.

    Once chunks are flowing, a dropped connection is resumed from the
    last byte delivered with a Range request (re-signed, since a long
    download can outlive the URL's TTL). Only after that fails repeatedly
    does iteration raise -- by then the caller has already written part
    of the object and can only abort.
    """
    url = await presign_download_internal(key)
    async with client.stream("GET", url) as first:
        first.raise_for_status()
        length = first.headers.get("content-length")
        size = int(length) if length is not None else None
        yield size, _resumable_chunks(key, client, first)


async def _resumable_chunks(
    key: str, client: httpx.AsyncClient, first: httpx.Response
) -> AsyncIterator[bytes]:
    resp = first
    sent = 0
    attempts = 0
    while True:
        try:
            async for chunk in resp.aiter_bytes(STREAM_CHUNK_SIZE):
                sent += len(chunk)
                yield chunk
            return
        except httpx.TransportError as exc:
            if attempts >= _RESUME_ATTEMPTS:
                raise
            attempts += 1
            log.warning(
                "storage: read of %s dropped at byte %d (%s); resuming",
                key,
                sent,
                exc,
            )
        finally:
            if resp is not first:
                await resp.aclose()
        url = await presign_download_internal(key)
        resp = await client.send(
            client.build_request("GET", url, headers={"Range": f"bytes={sent}-"}),
            stream=True,
        )
        if resp.status_code != 206:
            await resp.aclose()
            raise OSError(
                f"resuming {key} at byte {sent}: store answered "
                f"{resp.status_code}, not a partial response"
            )


async def delete_object(key: str) -> None:
    await delete_async(get_store(), key)


# ── Key layout ───────────────────────────────────────────────────────────────


def attachment_storage_key(
    space_id: uuid.UUID, item_id: uuid.UUID, attachment_id: uuid.UUID
) -> str:
    """Where a newly registered attachment's bytes live.

    Leading with the space makes the bucket mirror the ownership model:
    everything one space holds sits under a single prefix, so a bucket
    policy, a lifecycle rule or a "delete this space" sweep can address it
    without consulting the database.

    Only new registrations use this. Keys are stored per row, so
    attachments written under the older flat ``items/{id}/...`` layout
    keep working untouched — there is no rewrite and no dual-read path,
    and derivations follow whatever their parent key already is.

    The filename is deliberately absent: it lives on the row, and the URL
    is presigned, so putting original names in the path would leak them
    for nothing.
    """
    return f"spaces/{space_id}/items/{item_id}/attachments/{attachment_id}"


# ── Original-blob preservation ───────────────────────────────────────────────
# Each mutable attachment blob lives at ``storage_key``. The first time we're
# about to mutate it (OCR rewrite, future re-renders) we copy the live bytes
# to ``original_key(storage_key)`` and never touch that copy again. The SPA
# can then issue a restore that copies the .original blob back over the live
# one if a worker pass produced something worse than the input.

ORIGINAL_SUFFIX = ".original"


def original_key(storage_key: str) -> str:
    return storage_key + ORIGINAL_SUFFIX


def derived_prefix(storage_key: str) -> str:
    """The "directory" every derivation of ``storage_key`` lives under."""
    return f"{storage_key}/derived/"


def derived_key(storage_key: str, kind: str) -> str:
    """Generate a unique storage key for a derivation of ``storage_key``.

    Layout: ``<storage_key>/derived/<kind>-<8 hex>.pdf`` — the original
    key acts as a "directory" so all derivations live next to (and are
    cleaned up with) their source attachment. The 8-hex random suffix
    is enough that re-running the same kind on the same source never
    collides; the table's UNIQUE constraint on storage_key is the
    backstop.
    """
    suffix = secrets.token_hex(4)
    return f"{derived_prefix(storage_key)}{kind}-{suffix}.pdf"


async def attachment_blob_keys(
    db: AsyncSession, attachment_ids: Collection[uuid.UUID]
) -> list[str]:
    """Every object key the given attachments own in the bucket.

    That is each attachment's live blob, its ``.original`` snapshot (listed
    whether or not one was ever made; deleting a missing key is harmless)
    and every derivation's key. Must run before the rows are deleted: the
    derivation rows cascade with their attachment, and with them the only
    record of where the derived PDFs live.
    """
    ids = list(attachment_ids)
    if not ids:
        return []
    live = (
        await db.execute(
            select(Attachment.storage_key).where(Attachment.id.in_(ids))
        )
    ).scalars().all()
    derived = (
        await db.execute(
            select(AttachmentDerivation.storage_key).where(
                AttachmentDerivation.attachment_id.in_(ids)
            )
        )
    ).scalars().all()
    keys: list[str] = []
    for key in live:
        keys += [key, original_key(key)]
    keys += derived
    return keys


async def delete_objects(keys: Collection[str]) -> None:
    """Delete each key, logging rather than raising on a failure.

    Meant to run after the rows naming these keys are committed away: the
    row removal is what the caller asked for, and one unreachable object
    must not stop the others from going. A leftover object is an orphan in
    the bucket, never a dangling reference.
    """
    for key in keys:
        try:
            await delete_object(key)
        except Exception as exc:
            log.warning("storage: could not delete %s: %s", key, exc)


@asynccontextmanager
async def delete_attachment_blobs(
    db: AsyncSession, attachment_ids: Collection[uuid.UUID]
) -> AsyncIterator[None]:
    """Delete the attachments' objects once the block that removes their
    rows has finished.

    Keys are collected on entry, while the rows (and their derivation rows)
    still exist. The block deletes the rows and commits; only if it exits
    without raising are the objects deleted, so a failed commit leaves the
    bucket untouched and every surviving row still points at its bytes::

        async with storage.delete_attachment_blobs(db, [att.id]):
            await db.delete(att)
            await db.commit()
    """
    keys = await attachment_blob_keys(db, attachment_ids)
    yield
    await delete_objects(keys)


async def object_exists(key: str) -> bool:
    """HEAD the key; return True iff present.

    obstore raises on 404 for any backend; we don't import the
    backend-specific exception class because it varies (S3
    NotFoundError, GCS, Azure …) so a broad catch is the
    pragmatic shape.
    """
    try:
        await head_async(get_store(), key)
        return True
    except Exception:
        return False


async def copy_object(src_key: str, dst_key: str) -> None:
    """Server-side object copy when the backend supports it (S3
    CopyObject, GCS rewrite, Azure copy-blob). For local /
    in-memory stores obstore falls back to a fetch+put."""
    await copy_async(get_store(), src_key, dst_key)


async def ensure_original(storage_key: str) -> bool:
    """Create the ``.original`` sibling once, idempotently.

    Returns True if the copy was made on this call, False otherwise
    — including the (common) case where the sibling already exists,
    the source object isn't there yet (upload not finalised), or
    the backend is unreachable. We keep this best-effort because
    the snapshot is a fallback feature; a copy failure shouldn't
    block whatever upload / OCR flow it's running inside of.
    """
    dst = original_key(storage_key)
    if await object_exists(dst):
        return False
    if not await object_exists(storage_key):
        # Source missing — nothing to snapshot. Common in tests that
        # finalise the row before putting bytes; also possible if a
        # client crashed mid-upload. Either way: silent no-op.
        return False
    try:
        await copy_object(storage_key, dst)
    except Exception:
        return False
    return True


async def restore_from_original(storage_key: str) -> bool:
    """Copy the preserved original back over the live blob.

    Returns False if no original exists (caller should surface that
    to the user — there's nothing to restore). The live blob is
    overwritten via a fresh server-side copy, keeping the same
    storage_key so existing presigned URLs stay valid.
    """
    src = original_key(storage_key)
    if not await object_exists(src):
        return False
    await copy_object(src, storage_key)
    return True


__all__ = [
    "ORIGINAL_SUFFIX",
    "STREAM_CHUNK_SIZE",
    "AzureStore",
    "GCSStore",
    "LocalStore",
    "MemoryStore",
    "ObjectStore",
    "S3Store",
    "StorageUnavailableError",
    "StoredObject",
    "attachment_blob_keys",
    "copy_object",
    "delete_attachment_blobs",
    "delete_object",
    "delete_objects",
    "derived_key",
    "derived_prefix",
    "ensure_original",
    "get_store",
    "head_object",
    "list_objects",
    "list_top_level",
    "object_client",
    "object_exists",
    "object_sha256",
    "original_key",
    "presign_download",
    "presign_download_internal",
    "presign_upload",
    "read_object",
    "reset_store",
    "restore_from_original",
    "stored_object",
    "stored_size",
    "stream_object",
]
