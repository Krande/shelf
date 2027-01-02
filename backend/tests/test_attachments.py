"""Integration tests for attachment registration + lifecycle.

Presign URL contents are not asserted because the local test stack
doesn't run a real S3 — we just check the row management. The
end-to-end upload + download path is exercised against Garage in
the live deployment.
"""

import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore

from shelf.services import storage

from .helpers import store_upload


@pytest.fixture(autouse=True)
def memory_store() -> None:
    """Swap the global S3 store for a MemoryStore for the duration of
    each attachment test, then restore. presign isn't supported on
    MemoryStore, so register_attachment / download endpoints are
    monkeypatched per-test rather than globally."""
    storage._store = MemoryStore()
    yield
    storage.reset_store()


async def _login(client: AsyncClient, email: str = "alice@example.com") -> str:
    r = await client.post("/auth/dev-login", json={"email": email})
    assert r.status_code == 200, r.text
    me = await client.get("/api/me")
    return f"u-{me.json()['id'].replace('-', '')[:8]}"


async def test_register_and_list_attachment(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_presign_upload(key: str, **_: object) -> str:
        return f"https://memory/upload/{key}?sig=stub"

    async def fake_presign_download(key: str, **_: object) -> str:
        return f"https://memory/download/{key}?sig=stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)
    monkeypatch.setattr(storage, "presign_download", fake_presign_download)

    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()

    r = await client.post(
        f"/api/items/{item['id']}/attachments",
        json={
            "filename": "paper.pdf",
            "content_type": "application/pdf",
            "size_bytes": 1234,
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["attachment"]["filename"] == "paper.pdf"
    assert body["attachment"]["item_id"] == item["id"]
    assert body["upload_url"].startswith("https://memory/upload/")
    att_id = body["attachment"]["id"]

    listing = (
        await client.get(f"/api/items/{item['id']}/attachments")
    ).json()
    assert [a["id"] for a in listing] == [att_id]

    download = (await client.get(f"/api/attachments/{att_id}/download")).json()
    assert download["url"].startswith("https://memory/download/")

    # The reader knows only the attachment id; this is how it finds the item.
    one = await client.get(f"/api/attachments/{att_id}")
    assert one.status_code == 200, one.text
    assert one.json()["item_id"] == item["id"]
    assert one.json()["filename"] == "paper.pdf"


async def test_delete_attachment_drops_row(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_presign_upload(key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "x", "content_type": "text/plain"},
        )
    ).json()["attachment"]

    r = await client.delete(f"/api/attachments/{att['id']}")
    assert r.status_code == 204
    listing = (
        await client.get(f"/api/items/{item['id']}/attachments")
    ).json()
    assert listing == []


async def test_cleanup_orphans_removes_pending_only(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import update

    from shelf.db import engine as db_engine
    from shelf.models import Attachment

    async def fake_presign_upload(_key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()

    # Three attachments: one finished, one pending-but-recent, one
    # pending-and-old. Only the third should be reaped.
    finished = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "ok.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]
    await store_upload(finished["id"])
    await client.post(f"/api/attachments/{finished['id']}/complete")

    fresh_pending = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "fresh.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]

    old_pending = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "old.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]
    # Backdate the old one's created_at past the default 60-min cutoff.
    async with db_engine.begin() as conn:
        await conn.execute(
            update(Attachment)
            .where(Attachment.id == __import__("uuid").UUID(old_pending["id"]))
            .values(created_at=datetime.now(UTC) - timedelta(hours=2))
        )

    r = await client.post("/api/me/attachments/cleanup-orphans")
    assert r.status_code == 200
    assert r.json()["deleted"] == 1

    listing = (
        await client.get(f"/api/items/{item['id']}/attachments")
    ).json()
    ids = {a["id"] for a in listing}
    assert finished["id"] in ids
    assert fresh_pending["id"] in ids
    assert old_pending["id"] not in ids


async def test_other_user_cannot_see_attachment(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_presign_upload(key: str, **_: object) -> str:
        return "https://stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    alice_slug = await _login(client, "alice@example.com")
    item = (
        await client.post(
            f"/api/spaces/{alice_slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "x", "content_type": "text/plain"},
        )
    ).json()["attachment"]

    await client.post("/auth/logout")
    await _login(client, "mallory@example.com")

    r = await client.get(f"/api/items/{item['id']}/attachments")
    assert r.status_code == 404
    r = await client.get(f"/api/attachments/{att['id']}/download")
    assert r.status_code == 404
    r = await client.get(f"/api/attachments/{att['id']}")
    assert r.status_code == 404
    r = await client.delete(f"/api/attachments/{att['id']}")
    assert r.status_code == 404


async def test_register_attachment_validates_filename(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_presign_upload(key: str, **_: object) -> str:
        return f"https://memory/upload/{key}?sig=stub"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()

    invalid_names = [
        "",
        "   ",
        "a\r\nX-Evil: 1.pdf",
        "trailing.pdf\r\n",
        "a\x00.pdf",
        "a\t.pdf",
        "a\x7f.pdf",
        "../a.pdf",
        "dir/a.pdf",
        "dir\\a.pdf",
        ".",
        "..",
        "a" * 256,
    ]
    for bad in invalid_names:
        r = await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": bad, "content_type": "application/pdf"},
        )
        assert r.status_code == 422, f"Expected 422 for {bad!r}, got {r.status_code}: {r.text}"

    valid_names = [
        "report.pdf",
        "Årsrapport 2026 (v1).pdf",
        "x",
        "a" * 255,
    ]
    for good in valid_names:
        r = await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": good, "content_type": "application/pdf"},
        )
        assert r.status_code == 201, f"Expected 201 for {good!r}, got {r.status_code}: {r.text}"
        assert r.json()["attachment"]["filename"] == good


async def test_stream_attachment_sanitises_legacy_content_disposition(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uuid

    import httpx
    from sqlalchemy import update

    from shelf.api import attachments as attachments_api
    from shelf.db import engine as db_engine
    from shelf.models import Attachment

    async def fake_presign_upload(key: str, **_: object) -> str:
        return f"https://memory/upload/{key}?sig=stub"

    async def fake_presign_download_internal(key: str, **_: object) -> str:
        return f"https://storage.internal/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)
    monkeypatch.setattr(
        storage, "presign_download_internal", fake_presign_download_internal
    )

    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "clean.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]

    # Simulate a pre-existing database row containing an unsanitised filename.
    async with db_engine.begin() as conn:
        await conn.execute(
            update(Attachment)
            .where(Attachment.id == uuid.UUID(att["id"]))
            .values(filename='../evil"\r\nX-Injected: 1; a.pdf')
        )

    class FakeUpstream:
        status_code = 200

        def __init__(self) -> None:
            self.headers = {"content-length": "9"}

        async def aiter_bytes(self):
            yield b"%PDF-1.4\n"

        async def aclose(self) -> None:
            pass

    class FakeHttpxClient:
        def __init__(self, **_: object) -> None:
            pass

        def build_request(self, method: str, url: str) -> httpx.Request:
            return httpx.Request(method, url)

        async def send(self, req: httpx.Request, stream: bool = False) -> FakeUpstream:
            return FakeUpstream()

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(attachments_api.httpx, "AsyncClient", FakeHttpxClient)

    r = await client.get(f"/api/attachments/{att['id']}/file")
    assert r.status_code == 200, r.text
    assert r.content == b"%PDF-1.4\n"
    cd = r.headers["content-disposition"]
    assert "\r" not in cd
    assert "\n" not in cd
    assert "\x00" not in cd
    assert "/" not in cd
    assert "\\" not in cd
    assert cd.startswith('attachment; filename="')
    assert cd.count('"') == 2
    assert "filename*=UTF-8''" in cd
    assert "x-injected" not in {k.lower() for k in r.headers}


async def test_stream_attachment_handles_upstream_errors_and_closes_client(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx
    from sqlalchemy import select

    from shelf.api import attachments as attachments_api
    from shelf.db import engine as db_engine
    from shelf.models import AuditEvent

    async def fake_presign_upload(key: str, **_: object) -> str:
        return f"https://memory/upload/{key}?sig=stub"

    async def fake_presign_download_internal(key: str, **_: object) -> str:
        return f"https://storage.internal/{key}"

    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)
    monkeypatch.setattr(
        storage, "presign_download_internal", fake_presign_download_internal
    )

    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "T"}},
        )
    ).json()
    att = (
        await client.post(
            f"/api/items/{item['id']}/attachments",
            json={"filename": "doc.pdf", "content_type": "application/pdf"},
        )
    ).json()["attachment"]

    async def download_audit_count() -> int:
        async with db_engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(AuditEvent.id).where(
                        AuditEvent.action == "attachment.download"
                    )
                )
            ).all()
            return len(rows)

    # 1. Timeout, ConnectError -> 503; ReadError -> 502; client closed, no audit row.
    cases: list[tuple[Exception, int]] = [
        (httpx.TimeoutException("timed out"), 503),
        (httpx.ConnectError("connection refused"), 503),
        (httpx.ReadError("connection reset"), 502),
    ]
    for exc, expected_status in cases:
        client_closes = 0

        class FailingClient:
            def __init__(self, **_: object) -> None:
                pass

            def build_request(self, method: str, url: str) -> httpx.Request:
                return httpx.Request(method, url)

            async def send(
                self, req: httpx.Request, stream: bool = False, _exc: Exception = exc
            ) -> object:
                raise _exc

            async def aclose(self) -> None:
                nonlocal client_closes
                client_closes += 1

        monkeypatch.setattr(attachments_api.httpx, "AsyncClient", FailingClient)
        r = await client.get(f"/api/attachments/{att['id']}/file")
        assert r.status_code == expected_status, f"{exc!r}: got {r.status_code} {r.text}"
        assert client_closes == 1, f"{exc!r}: expected 1 client.aclose(), got {client_closes}"
        assert await download_audit_count() == 0

    # 2. Non-200 status from storage -> 502; upstream and client both closed, no audit row.
    upstream_closes = 0
    client_closes = 0

    class Non200Upstream:
        status_code = 500

        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        async def aclose(self) -> None:
            nonlocal upstream_closes
            upstream_closes += 1

    class Non200Client:
        def __init__(self, **_: object) -> None:
            pass

        def build_request(self, method: str, url: str) -> httpx.Request:
            return httpx.Request(method, url)

        async def send(self, req: httpx.Request, stream: bool = False) -> Non200Upstream:
            return Non200Upstream()

        async def aclose(self) -> None:
            nonlocal client_closes
            client_closes += 1

    monkeypatch.setattr(attachments_api.httpx, "AsyncClient", Non200Client)
    r = await client.get(f"/api/attachments/{att['id']}/file")
    assert r.status_code == 502
    assert upstream_closes == 1
    assert client_closes == 1
    assert await download_audit_count() == 0

    # 3. record_read failure closes upstream AND client (even if upstream.aclose raises).
    upstream_closes = 0
    client_closes = 0

    class FailingCloseUpstream:
        status_code = 200

        def __init__(self) -> None:
            self.headers: dict[str, str] = {}

        async def aclose(self) -> None:
            nonlocal upstream_closes
            upstream_closes += 1
            raise RuntimeError("upstream close boom")

    class OkSendClient:
        def __init__(self, **_: object) -> None:
            pass

        def build_request(self, method: str, url: str) -> httpx.Request:
            return httpx.Request(method, url)

        async def send(
            self, req: httpx.Request, stream: bool = False
        ) -> FailingCloseUpstream:
            return FailingCloseUpstream()

        async def aclose(self) -> None:
            nonlocal client_closes
            client_closes += 1

    async def failing_record_read(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("audit write failed")

    monkeypatch.setattr(attachments_api.httpx, "AsyncClient", OkSendClient)
    monkeypatch.setattr(attachments_api, "record_read", failing_record_read)
    with pytest.raises(RuntimeError):
        await client.get(f"/api/attachments/{att['id']}/file")
    assert upstream_closes == 1
    assert client_closes == 1


def test_content_disposition_sanitises_edge_cases() -> None:
    from shelf.services.filenames import content_disposition

    for degenerate in ("", "   ", ".", "..", "\r\n", "\x00..\x00"):
        cd = content_disposition(degenerate)
        assert cd == 'attachment; filename="download"; filename*=UTF-8\'\'download'

    unicode_cd = content_disposition("Årsrapport 2026 (v1).pdf")
    assert unicode_cd == (
        'attachment; filename="?rsrapport 2026 (v1).pdf"; '
        "filename*=UTF-8''%C3%85rsrapport%202026%20%28v1%29.pdf"
    )

    tricky = content_disposition('a/b\\c"d;e\r\n\x00\x7f.pdf')
    assert "\r" not in tricky
    assert "\n" not in tricky
    assert "\x00" not in tricky
    assert "\x7f" not in tricky
    assert "/" not in tricky
    assert "\\" not in tricky
    assert tricky.count('"') == 2
    assert 'filename="a_b_c_d_e.pdf"' in tricky
    assert "filename*=UTF-8''a_b_c%22d%3Be.pdf" in tricky
