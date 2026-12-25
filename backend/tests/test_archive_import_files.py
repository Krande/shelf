"""Which of an archive's files an import asks for.

A hash known on both sides decides alone; the filename decides only when
either side has none, and one attachment never stands in for two files.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient

from shelf.db import session_factory
from shelf.models import Attachment

from .helpers import login

A, B, C = "a" * 64, "b" * 64, "c" * 64

# (filename, hash or None)
File = tuple[str, str | None]


def _index(files: list[File], item_id: str) -> dict[str, Any]:
    return {
        "format": "shelf.archive",
        "version": "1.0",
        "created_at": "2026-01-01T00:00:00Z",
        "items": [
            {
                "id": item_id,
                "item_type": "report",
                "data": {"title": "Alpha"},
                "files": [
                    {"path": f"{n}.pdf", "filename": name, "sha256": sha}
                    for n, (name, sha) in enumerate(files)
                ],
            }
        ],
    }


async def _setup(client: AsyncClient) -> tuple[str, str]:
    """A space with one document; returns (slug, item id)."""
    await login(client, "editor@example.com")
    slug = str((await client.get("/api/me/spaces")).json()[0]["slug"])
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "report", "data": {"title": "Alpha"}},
    )
    assert r.status_code == 201, r.text
    return slug, str(r.json()["id"])


async def _have(item_id: str, files: list[File], *, uploaded: bool = True) -> None:
    async with session_factory() as db:
        for name, sha in files:
            db.add(
                Attachment(
                    item_id=uuid.UUID(item_id),
                    storage_key=f"test/{uuid.uuid4()}",
                    filename=name,
                    content_type="application/pdf",
                    sha256=sha,
                    uploaded_at=datetime.now(UTC) if uploaded else None,
                )
            )
        await db.commit()


async def _import(
    client: AsyncClient, slug: str, index: dict[str, Any]
) -> tuple[list[str], int]:
    """Paths the import asks for, and how many files it says are here."""
    r = await client.post(
        f"/api/spaces/{slug}/archive-import", json={"index": index}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    return [u["path"] for u in body["uploads"]], body["files_existing"]


@pytest.mark.parametrize(
    ("here", "archive", "asked"),
    [
        pytest.param(
            [("r.pdf", A)],
            [("r.pdf", A), ("r.pdf", B)],
            ["1.pdf"],
            id="same-name-other-bytes",
        ),
        pytest.param([("old.pdf", A)], [("new.pdf", A)], [], id="same-bytes-renamed"),
        pytest.param([("r.pdf", None)], [("r.pdf", A)], [], id="no-hash-here"),
        pytest.param([("r.pdf", A)], [("r.pdf", None)], [], id="no-hash-in-archive"),
        pytest.param(
            [("r.pdf", None)],
            [("r.pdf", A), ("r.pdf", B)],
            ["1.pdf"],
            id="one-unhashed-here-for-two",
        ),
        pytest.param(
            [("r.pdf", A)],
            [("r.pdf", None), ("r.pdf", None)],
            ["1.pdf"],
            id="one-here-for-two-unhashed",
        ),
        pytest.param(
            [("r.pdf", None), ("r.pdf", None)],
            [("r.pdf", A), ("r.pdf", B)],
            [],
            id="both-here-unhashed",
        ),
        pytest.param(
            # The unhashed attachment has to be the second file: the
            # first is accounted for by its hash, whatever the order.
            [("r.pdf", None), ("r.pdf", B)],
            [("r.pdf", A), ("r.pdf", B)],
            [],
            id="hash-matches-are-taken-first",
        ),
        pytest.param(
            [("r.pdf", A)],
            [("r.pdf", None), ("r.pdf", A)],
            ["0.pdf"],
            id="hash-match-uses-up-the-name",
        ),
        pytest.param(
            [("r.pdf", None), ("r.pdf", C)],
            [("r.pdf", None), ("r.pdf", A)],
            [],
            id="unhashed-file-leaves-the-unhashed-attachment",
        ),
        pytest.param(
            [("r.pdf", A), ("s.pdf", A)],
            [("s.pdf", A), ("r.pdf", None)],
            [],
            id="hash-match-prefers-its-own-name",
        ),
        pytest.param(
            [("r.pdf", A), ("r.pdf", A)],
            [("r.pdf", A), ("r.pdf", A)],
            [],
            id="same-bytes-twice-finished",
        ),
        pytest.param(
            [("r.pdf", A)],
            [("r.pdf", A), ("s.pdf", A)],
            [],
            id="same-bytes-twice-one-here",
        ),
    ],
)
async def test_what_an_import_asks_for(
    client: AsyncClient, here: list[File], archive: list[File], asked: list[str]
) -> None:
    slug, item_id = await _setup(client)
    await _have(item_id, here)
    paths, existing = await _import(client, slug, _index(archive, item_id))
    assert paths == asked
    assert existing == len(archive) - len(asked)


async def test_an_unfinished_upload_is_asked_for_again(client: AsyncClient) -> None:
    slug, item_id = await _setup(client)
    await _have(item_id, [("r.pdf", A)], uploaded=False)
    assert await _import(client, slug, _index([("r.pdf", A)], item_id)) == (
        ["0.pdf"],
        0,
    )


async def test_two_archived_documents_landing_on_one_share_its_files(
    client: AsyncClient,
) -> None:
    """A document and a copy imported from it both match the original;
    its one attachment accounts for one of their files."""
    slug, item_id = await _setup(client)
    await _have(item_id, [("r.pdf", None)])
    index = _index([("r.pdf", A)], item_id)
    copy = _index([("r.pdf", B)], str(uuid.uuid4()))["items"][0]
    copy["origin_id"] = item_id
    copy["files"][0]["path"] = "copy.pdf"
    index["items"].append(copy)
    assert await _import(client, slug, index) == (["copy.pdf"], 1)
