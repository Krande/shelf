"""Files the PDF archive doesn't carry are counted and named, not dropped
without a word."""

import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient, Response
from obstore import put_async
from obstore.store import MemoryStore

from shelf.db import session_factory
from shelf.models import Attachment
from shelf.services import storage

from .helpers import login, serve_objects

LEFT_OUT = "_LEFT_OUT_FILES.txt"


@pytest.fixture
async def slug(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[str]:
    storage._store = MemoryStore()

    async def body_for(key: str) -> bytes:
        return b"%PDF-1.4"

    async def fake_presign(key: str, **_: object) -> str:
        return f"https://memory/{key}"

    serve_objects(monkeypatch, body_for)
    monkeypatch.setattr(storage, "presign_upload", fake_presign)
    await login(client, "alice@example.com")
    yield str((await client.get("/api/me/spaces")).json()[0]["slug"])
    storage.reset_store()


async def _item(client: AsyncClient, slug: str, title: str | None) -> str:
    data = {} if title is None else {"title": title}
    r = await client.post(
        f"/api/spaces/{slug}/items", json={"item_type": "report", "data": data}
    )
    assert r.status_code == 201, r.text
    return str(r.json()["id"])


async def _attach(
    client: AsyncClient,
    item_id: str,
    filename: str,
    content_type: str = "text/csv",
    *,
    complete: bool = True,
) -> str:
    r = await client.post(
        f"/api/items/{item_id}/attachments",
        json={"filename": filename, "content_type": content_type},
    )
    assert r.status_code == 201, r.text
    att = str(r.json()["attachment"]["id"])
    if complete:
        # What the browser's PUT to the presigned URL leaves behind.
        async with session_factory() as db:
            row = await db.get(Attachment, uuid.UUID(att))
            assert row is not None
            await put_async(storage.get_store(), row.storage_key, b"%PDF-1.4")
        r = await client.post(f"/api/attachments/{att}/complete")
        assert r.status_code == 200, r.text
    return att


async def _set_stored_filename(attachment_id: str, filename: str) -> None:
    """Seed a pre-existing database row with a filename containing control characters."""
    async with session_factory() as db:
        row = await db.get(Attachment, uuid.UUID(attachment_id))
        assert row is not None
        row.filename = filename
        await db.commit()


async def _summary(client: AsyncClient, slug: str) -> dict[str, Any]:
    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip/summary", params={"whole_space": True}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert isinstance(body, dict)
    return body


async def _download(client: AsyncClient, slug: str) -> Response:
    return await client.get(
        f"/api/spaces/{slug}/attachments-zip", params={"whole_space": True}
    )


async def test_left_out_files_are_counted_and_listed(
    client: AsyncClient, slug: str
) -> None:
    alpha = await _item(client, slug, "Alpha")
    beta = await _item(client, slug, "Beta")
    await _attach(client, alpha, "alpha.pdf", "application/pdf")
    await _attach(client, alpha, "values.csv")
    await _attach(client, beta, "bundle.zip", "application/zip")
    # Converted to PDF by shelf, so the archive carries it.
    await _attach(client, beta, "beta.docx", "application/octet-stream")
    # Never finished uploading: there is no file to miss.
    await _attach(client, beta, "pending.csv", complete=False)

    assert await _summary(client, slug) == {"items": 2, "files": 2, "left_out": 2}

    r = await _download(client, slug)
    assert r.status_code == 200, r.text
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = zf.namelist()
    assert sorted(names) == sorted(
        ["alpha.pdf", "beta.docx", LEFT_OUT, "index.json"]
    )
    # Still last, as the format promises.
    assert names[-1] == "index.json"
    listed = zf.read(LEFT_OUT).decode().split("\n\n", 1)[1].splitlines()
    assert listed == ["Alpha: values.csv", "Beta: bundle.zip"]


async def test_the_importer_ignores_the_list(client: AsyncClient, slug: str) -> None:
    """An import reads what index.json names, and that is not the list."""
    item = await _item(client, slug, "Alpha")
    await _attach(client, item, "alpha.pdf", "application/pdf")
    await _attach(client, item, "values.csv")
    zf = zipfile.ZipFile(io.BytesIO((await _download(client, slug)).content))
    assert LEFT_OUT in zf.namelist()
    index = json.loads(zf.read("index.json"))
    assert LEFT_OUT not in json.dumps(index)
    assert index["missing"] == []

    await login(client, "bob@example.com")
    other = (await client.get("/api/me/spaces")).json()[0]["slug"]
    r = await client.post(f"/api/spaces/{other}/archive-import", json={"index": index})
    assert r.status_code == 200, r.text
    assert [u["path"] for u in r.json()["uploads"]] == ["alpha.pdf"]


async def test_no_list_when_nothing_is_left_out(
    client: AsyncClient, slug: str
) -> None:
    item = await _item(client, slug, "Alpha")
    await _attach(client, item, "alpha.pdf", "application/pdf")
    await _attach(client, item, "pending.csv", complete=False)
    assert (await _summary(client, slug))["left_out"] == 0
    zf = zipfile.ZipFile(io.BytesIO((await _download(client, slug)).content))
    assert zf.namelist() == ["alpha.pdf", "index.json"]


async def test_a_line_break_in_a_name_cannot_fake_a_line(
    client: AsyncClient, slug: str
) -> None:
    item = await _item(client, slug, "Al\r\npha\u2028Fake: one.csv")
    untitled = await _item(client, slug, None)
    await _attach(client, item, "a.pdf", "application/pdf")
    bad_csv = await _attach(client, item, "legacy.csv")
    await _set_stored_filename(bad_csv, "v\nFake: two\u0085.csv")
    await _attach(client, untitled, "w.csv")
    zf = zipfile.ZipFile(io.BytesIO((await _download(client, slug)).content))
    listed = zf.read(LEFT_OUT).decode().split("\n\n", 1)[1].splitlines()
    assert listed == [
        "(untitled): w.csv",
        "Al pha Fake: one.csv: v Fake: two .csv",
    ]


async def test_a_line_break_cannot_fake_a_missing_file_either(
    client: AsyncClient, slug: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = await _item(client, slug, "Alpha")
    bad_pdf = await _attach(client, item, "gone.pdf", "application/pdf")
    await _set_stored_filename(bad_pdf, "gone\nfake.pdf")

    async def unreadable(key: str) -> bytes:
        raise FileNotFoundError(key)

    serve_objects(monkeypatch, unreadable)
    zf = zipfile.ZipFile(io.BytesIO((await _download(client, slug)).content))
    listed = zf.read("_MISSING_FILES.txt").decode().split("\n\n", 1)[1]
    assert listed.splitlines() == ["gone fake.pdf"]


@pytest.mark.parametrize(
    ("others", "detail"),
    [
        (0, "No PDF attachments in the selected items"),
        (1, "No PDF attachments in the selected items; 1 file of another type"),
        (2, "No PDF attachments in the selected items; 2 files of other types"),
    ],
)
async def test_without_a_pdf_the_404_counts_the_other_files(
    client: AsyncClient, slug: str, others: int, detail: str
) -> None:
    item = await _item(client, slug, "Alpha")
    for n in range(others):
        await _attach(client, item, f"values{n}.csv")
    r = await _download(client, slug)
    assert r.status_code == 404
    assert r.json()["detail"] == detail
    assert await _summary(client, slug) == {
        "items": 1,
        "files": 0,
        "left_out": others,
    }
