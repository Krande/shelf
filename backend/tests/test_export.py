"""Integration tests for /api/items/{id}/export and /api/spaces/{slug}/export."""

import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile

import pytest
from httpx import AsyncClient

from shelf.config import settings
from shelf.services import storage

from .helpers import login, serve_objects


async def _login(client: AsyncClient, email: str = "alice@example.com") -> str:
    r = await client.post("/auth/dev-login", json={"email": email})
    assert r.status_code == 200, r.text
    me = await client.get("/api/me")
    user_id = me.json()["id"]
    return f"u-{user_id.replace('-', '')[:8]}"


async def _make_paper(
    client: AsyncClient, slug: str, title: str = "Quantum Foo"
) -> dict:
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={
            "item_type": "journalArticle",
            "data": {
                "title": title,
                "creators": [
                    {
                        "creatorType": "author",
                        "firstName": "Ada",
                        "lastName": "Lovelace",
                    },
                    {
                        "creatorType": "author",
                        "firstName": "Charles",
                        "lastName": "Babbage",
                    },
                ],
                "date": "2024-06-15",
                "publicationTitle": "Journal of Computing",
                "volume": "42",
                "issue": "3",
                "pages": "100-120",
                "DOI": "10.1234/jc.2024.42.100",
                "abstractNote": "An abstract about computing.",
            },
        },
    )
    assert r.status_code == 201
    return r.json()


async def test_bibtex_single_item(client: AsyncClient) -> None:
    slug = await _login(client)
    item = await _make_paper(client, slug)
    r = await client.get(
        f"/api/items/{item['id']}/export", params={"format": "bibtex"}
    )
    assert r.status_code == 200
    text = r.text
    assert text.startswith("@article{lovelace2024")
    assert "title = {Quantum Foo}" in text
    assert "author = {Lovelace, Ada and Babbage, Charles}" in text
    assert "year = {2024}" in text
    assert "journal = {Journal of Computing}" in text
    assert "doi = {10.1234/jc.2024.42.100}" in text
    assert r.headers["content-type"].startswith("application/x-bibtex")


async def test_bibtex_manual(client: AsyncClient) -> None:
    slug = await _login(client)
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={
            "item_type": "manual",
            "data": {
                "title": "Abaqus Keywords Reference Guide",
                "creators": [{"creatorType": "author", "name": "Dassault Systèmes"}],
                "date": "2024",
                "software": "Abaqus",
                "versionNumber": "2024",
                "company": "Dassault Systèmes",
                "manualType": "Keywords Reference",
            },
        },
    )
    assert r.status_code == 201, r.text
    r = await client.get(
        f"/api/items/{r.json()['id']}/export", params={"format": "bibtex"}
    )
    assert r.status_code == 200
    assert r.text.startswith("@manual{")
    assert "organization = {Dassault Systèmes}" in r.text
    assert "version = {2024}" in r.text


async def test_csl_json_single_item(client: AsyncClient) -> None:
    slug = await _login(client)
    item = await _make_paper(client, slug)
    r = await client.get(
        f"/api/items/{item['id']}/export", params={"format": "csl-json"}
    )
    assert r.status_code == 200
    payload = json.loads(r.text)
    assert isinstance(payload, list) and len(payload) == 1
    e = payload[0]
    assert e["type"] == "article-journal"
    assert e["title"] == "Quantum Foo"
    assert e["author"] == [
        {"family": "Lovelace", "given": "Ada"},
        {"family": "Babbage", "given": "Charles"},
    ]
    assert e["issued"] == {"date-parts": [[2024, 6, 15]]}
    assert e["container-title"] == "Journal of Computing"
    assert e["DOI"] == "10.1234/jc.2024.42.100"


async def test_zotero_rdf_single_item(client: AsyncClient) -> None:
    slug = await _login(client)
    paper = await _make_paper(client, slug)
    # Add a tag and a collection so the RDF emits both.
    tag = (
        await client.post(f"/api/spaces/{slug}/tags", json={"name": "physics"})
    ).json()
    coll = (
        await client.post(
            f"/api/spaces/{slug}/collections", json={"name": "Reading"}
        )
    ).json()
    await client.put(
        f"/api/items/{paper['id']}/tags", json={"tag_ids": [tag["id"]]}
    )
    await client.put(
        f"/api/items/{paper['id']}/collections",
        json={"collection_ids": [coll["id"]]},
    )

    r = await client.get(
        f"/api/items/{paper['id']}/export", params={"format": "rdf"}
    )
    assert r.status_code == 200
    body = r.text
    # Parse — it should be valid XML.
    root = ET.fromstring(body)
    ns = {
        "rdf": "http://www.w3.org/1999/02/22-rdf-syntax-ns#",
        "dc": "http://purl.org/dc/elements/1.1/",
        "dcterms": "http://purl.org/dc/terms/",
        "bib": "http://purl.org/net/biblio#",
        "foaf": "http://xmlns.com/foaf/0.1/",
        "z": "http://www.zotero.org/namespaces/export#",
    }
    article = root.find("bib:Article", ns)
    assert article is not None, "expected a bib:Article element"
    title = article.find("dc:title", ns)
    assert title is not None and title.text == "Quantum Foo"
    # Tag round-trips as dc:subject.
    subjects = [s.text for s in article.findall("dc:subject", ns)]
    assert "physics" in subjects
    # Collection link present.
    assert (
        f"#collection_{coll['id'].replace('-', '')}"
        in body
    )
    # Authors emitted in order.
    surnames = [
        s.text
        for s in article.iterfind(
            "bib:authors/rdf:Seq/rdf:li/foaf:Person/foaf:surname", ns
        )
    ]
    assert surnames == ["Lovelace", "Babbage"]


async def test_export_isolates_between_users(client: AsyncClient) -> None:
    a_slug = await _login(client, email="alice@example.com")
    a_item = await _make_paper(client, a_slug, title="Alice's paper")

    b_slug = await _login(client, email="bob@example.com")
    # Bob can't fetch Alice's item.
    r = await client.get(
        f"/api/items/{a_item['id']}/export", params={"format": "bibtex"}
    )
    assert r.status_code == 404
    # Bob's own space export is empty.
    r = await client.get(
        f"/api/spaces/{b_slug}/export", params={"format": "bibtex"}
    )
    assert r.status_code == 200
    assert r.text == ""


async def test_bulk_export_filters_by_tag(client: AsyncClient) -> None:
    slug = await _login(client)
    a = await _make_paper(client, slug, title="A paper")
    await _make_paper(client, slug, title="B paper")
    physics = (
        await client.post(f"/api/spaces/{slug}/tags", json={"name": "physics"})
    ).json()
    await client.put(
        f"/api/items/{a['id']}/tags", json={"tag_ids": [physics["id"]]}
    )
    # B has no tag.

    r = await client.get(
        f"/api/spaces/{slug}/export",
        params={"format": "bibtex", "tag": "physics"},
    )
    assert r.status_code == 200
    text = r.text
    assert "title = {A paper}" in text
    assert "title = {B paper}" not in text


async def test_bibtex_handles_missing_metadata(client: AsyncClient) -> None:
    slug = await _login(client)
    minimal = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={"item_type": "document", "data": {"title": "Bare"}},
        )
    ).json()
    r = await client.get(
        f"/api/items/{minimal['id']}/export", params={"format": "bibtex"}
    )
    assert r.status_code == 200
    # No author, no date — cite key falls back to anon+nd, which the
    # renderer rewrites to item<short-id>.
    assert re.search(r"@misc\{(item|anonnd)", r.text)
    assert "title = {Bare}" in r.text


async def test_rdf_bundle_zip_layout(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a bulk RDF export is requested with bundle=true (the
    default for /spaces/{slug}/export), the response is a ZIP that
    contains <slug>.rdf at the root and files/<id>/<filename> for
    every attachment. Mirrors Zotero's translator output."""
    fake_pdf = b"%PDF-1.4 fake bytes"

    async def fake_read_object(key: str) -> bytes:
        return fake_pdf

    async def fake_presign_upload(key: str, **_: object) -> str:
        return f"https://stub/upload/{key}"

    serve_objects(monkeypatch, fake_read_object)
    monkeypatch.setattr(storage, "presign_upload", fake_presign_upload)

    slug = await _login(client)
    paper = await _make_paper(client, slug, title="Bundled paper")
    # Register an attachment row (no real upload — the read_object
    # monkeypatch returns fake bytes when the export tries to fetch).
    r = await client.post(
        f"/api/items/{paper['id']}/attachments",
        json={
            "filename": "paper.pdf",
            "content_type": "application/pdf",
            "size_bytes": len(fake_pdf),
        },
    )
    assert r.status_code == 201
    att = r.json()["attachment"]

    r = await client.get(
        f"/api/spaces/{slug}/export", params={"format": "rdf"}
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/zip")

    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = set(zf.namelist())
    assert f"{slug}.rdf" in names
    expected_path = f"files/{att['id'].replace('-', '')}/paper.pdf"
    assert expected_path in names
    assert zf.read(expected_path) == fake_pdf

    # The .rdf must reference the bundled path via z:path.
    rdf_text = zf.read(f"{slug}.rdf").decode()
    assert f'<z:path rdf:resource="{expected_path}"/>' in rdf_text
    # Parent → attachment link uses #item_<attachment_id>.
    att_hex = att["id"].replace("-", "")
    assert f'<link:link rdf:resource="#item_{att_hex}"/>' in rdf_text


async def _attach(
    client: AsyncClient,
    item_id: str,
    filename: str,
    content_type: str = "application/pdf",
    size: int = 10,
) -> dict:
    r = await client.post(
        f"/api/items/{item_id}/attachments",
        json={
            "filename": filename,
            "content_type": content_type,
            "size_bytes": size,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["attachment"]


async def test_bulk_pdf_zip_bundles_selected_items(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bulk-select "Download PDFs" action zips every PDF attachment
    of the selected items into one flat archive, disambiguating
    duplicate filenames and skipping non-PDF attachments."""

    async def fake_read_object(key: str) -> bytes:
        return f"bytes-of-{key}".encode()

    serve_objects(monkeypatch, fake_read_object)

    slug = await _login(client)
    a = await _make_paper(client, slug, title="Paper A")
    b = await _make_paper(client, slug, title="Paper B")
    c = await _make_paper(client, slug, title="Paper C (not selected)")

    await _attach(client, a["id"], "report.pdf")
    # Same filename on a different item — must not collide in the ZIP.
    await _attach(client, b["id"], "report.pdf")
    # A non-PDF attachment on B is skipped.
    await _attach(client, b["id"], "notes.txt", content_type="text/plain")
    # C's PDF must not appear — it isn't in the selection.
    await _attach(client, c["id"], "other.pdf")

    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip",
        params={"item": [a["id"], b["id"]]},
    )
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/zip")
    assert r.headers["content-disposition"] == (
        f'attachment; filename="{slug}-pdfs.zip"'
    )

    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = zf.namelist()
    assert names == ["report.pdf", "report (2).pdf", "index.json"]
    # No non-PDF and nothing from the unselected item.
    assert not any(n.endswith(".txt") for n in names)
    assert "other.pdf" not in names
    # The index ties each file back to its document; an item selection
    # has no tree.
    index = json.loads(zf.read("index.json"))
    assert index["root_collection_id"] is None
    assert index["collections"] == []
    assert [
        (it["id"], it["data"]["title"], [f["path"] for f in it["files"]])
        for it in index["items"]
    ] == [
        (a["id"], "Paper A", ["report.pdf"]),
        (b["id"], "Paper B", ["report (2).pdf"]),
    ]


async def test_bulk_pdf_zip_reports_unfetchable_blobs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PDF whose blob can't be fetched (e.g. its original object was
    superseded and the key is gone) must not silently vanish: the good
    files still come through and the missing one is listed in
    _MISSING_FILES.txt. (No count header: the archive is streamed, so
    the headers are gone before the first blob is opened.)"""
    slug = await _login(client)
    good = await _make_paper(client, slug, title="Good")
    bad = await _make_paper(client, slug, title="Bad")
    await _attach(client, good["id"], "good.pdf")
    bad_att = await _attach(client, bad["id"], "gone.pdf")

    async def flaky_read_object(key: str) -> bytes:
        if bad_att["id"].replace("-", "") in key.replace("-", ""):
            raise FileNotFoundError(key)
        return b"good-bytes"

    serve_objects(monkeypatch, flaky_read_object)

    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip",
        params={"item": [good["id"], bad["id"]]},
    )
    assert r.status_code == 200, r.text
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = zf.namelist()
    assert "good.pdf" in names
    assert "gone.pdf" not in names
    assert "_MISSING_FILES.txt" in names
    assert "gone.pdf" in zf.read("_MISSING_FILES.txt").decode()
    # The index lists the files that made it in, and the one that didn't.
    index = json.loads(zf.read("index.json"))
    files = [f["path"] for it in index["items"] for f in it["files"]]
    assert files == ["good.pdf"]
    assert index["missing"] == [{"item_id": bad["id"], "filename": "gone.pdf"}]


async def test_bulk_pdf_zip_404_when_no_pdfs(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_read_object(key: str) -> bytes:
        return b"x"

    serve_objects(monkeypatch, fake_read_object)
    slug = await _login(client)
    item = await _make_paper(client, slug, title="No PDF here")
    await _attach(client, item["id"], "notes.txt", content_type="text/plain")

    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip", params={"item": [item["id"]]}
    )
    assert r.status_code == 404


async def test_bulk_pdf_zip_requires_an_item(client: AsyncClient) -> None:
    slug = await _login(client)
    r = await client.get(f"/api/spaces/{slug}/attachments-zip")
    assert r.status_code == 400


async def test_bulk_pdf_zip_isolated_between_users(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_read_object(key: str) -> bytes:
        return b"x"

    serve_objects(monkeypatch, fake_read_object)

    a_slug = await _login(client, email="alice@example.com")
    a_item = await _make_paper(client, a_slug, title="Alice paper")
    await _attach(client, a_item["id"], "alice.pdf")

    # Bob can't pull Alice's PDFs through his own space slug.
    b_slug = await _login(client, email="bob@example.com")
    r = await client.get(
        f"/api/spaces/{b_slug}/attachments-zip",
        params={"item": [a_item["id"]]},
    )
    # Alice's item isn't in Bob's space → nothing matches → 404.
    assert r.status_code == 404
    # And Bob can't read Alice's space either.
    r = await client.get(
        f"/api/spaces/{a_slug}/attachments-zip",
        params={"item": [a_item["id"]]},
    )
    assert r.status_code == 404


async def test_csl_json_treats_organisation_as_literal(client: AsyncClient) -> None:
    slug = await _login(client)
    item = (
        await client.post(
            f"/api/spaces/{slug}/items",
            json={
                "item_type": "report",
                "data": {
                    "title": "Org report",
                    "creators": [{"creatorType": "author", "name": "ACME Inc."}],
                },
            },
        )
    ).json()
    r = await client.get(
        f"/api/items/{item['id']}/export", params={"format": "csl-json"}
    )
    e = json.loads(r.text)[0]
    assert e["author"] == [{"literal": "ACME Inc."}]


async def _file_under(
    client: AsyncClient, slug: str, name: str, item_ids: list[str]
) -> str:
    """A collection holding the given items. Returns its id."""
    coll = (
        await client.post(f"/api/spaces/{slug}/collections", json={"name": name})
    ).json()["id"]
    for iid in item_ids:
        r = await client.put(
            f"/api/items/{iid}/collections", json={"collection_ids": [coll]}
        )
        assert r.status_code == 200, r.text
    return str(coll)


async def test_collection_zip_bundles_everything_filed_under_it(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """"Download PDFs" on a folder bundles its members, and nothing else.

    The collection id goes over the wire instead of an id per item, so a
    folder of several hundred documents doesn't build a query string
    long enough to be refused.
    """

    async def fake_read_object(key: str) -> bytes:
        return f"bytes-of-{key}".encode()

    serve_objects(monkeypatch, fake_read_object)

    slug = await _login(client)
    a = await _make_paper(client, slug, title="Filed A")
    b = await _make_paper(client, slug, title="Filed B")
    loose = await _make_paper(client, slug, title="Not in the folder")
    await _attach(client, a["id"], "a.pdf")
    await _attach(client, b["id"], "b.pdf")
    await _attach(client, loose["id"], "loose.pdf")

    coll = await _file_under(client, slug, "Drawings", [a["id"], b["id"]])

    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip", params={"collection": coll}
    )
    assert r.status_code == 200, r.text
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert sorted(names) == ["a.pdf", "b.pdf", "index.json"]
    assert "loose.pdf" not in names


async def test_collection_zip_includes_subcollections_as_folders(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A collection that only groups subcollections still downloads.

    Regression: a parent with no documents of its own 404'd with "No
    matching items" even though its subcollections were full.
    """

    async def fake_read_object(key: str) -> bytes:
        return b"x"

    serve_objects(monkeypatch, fake_read_object)

    slug = await _login(client)
    top = (
        await client.post(f"/api/spaces/{slug}/collections", json={"name": "Top"})
    ).json()["id"]
    mid = (
        await client.post(
            f"/api/spaces/{slug}/collections",
            json={"name": "Mid", "parent_id": top},
        )
    ).json()["id"]
    leaf = (
        await client.post(
            f"/api/spaces/{slug}/collections",
            json={"name": "Leaf", "parent_id": mid},
        )
    ).json()["id"]
    a = await _make_paper(client, slug, title="In mid")
    b = await _make_paper(client, slug, title="In leaf")
    both = await _make_paper(client, slug, title="In mid and leaf")
    await _attach(client, a["id"], "a.pdf")
    await _attach(client, b["id"], "b.pdf")
    await _attach(client, both["id"], "both.pdf")
    for iid, colls in (
        (a["id"], [mid]),
        (b["id"], [leaf]),
        (both["id"], [mid, leaf]),
    ):
        r = await client.put(
            f"/api/items/{iid}/collections", json={"collection_ids": colls}
        )
        assert r.status_code == 200, r.text

    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip", params={"collection": top}
    )
    assert r.status_code == 200, r.text
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    # Filed twice in the tree → written once, under the shallower folder.
    assert sorted(zf.namelist()) == [
        "Mid/Leaf/b.pdf",
        "Mid/a.pdf",
        "Mid/both.pdf",
        "index.json",
    ]
    index = json.loads(zf.read("index.json"))
    folders = {c["id"]: c["folder"] for c in index["collections"]}
    assert folders == {top: "", mid: "Mid", leaf: "Mid/Leaf"}
    by_id = {it["id"]: it for it in index["items"]}
    assert [f["path"] for f in by_id[b["id"]]["files"]] == ["Mid/Leaf/b.pdf"]
    # Every membership is kept, even though the file is written once.
    assert sorted(by_id[both["id"]]["collection_ids"]) == sorted([mid, leaf])
    assert [f["path"] for f in by_id[both["id"]]["files"]] == ["Mid/both.pdf"]


async def test_collection_zip_streams_bodies_intact(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Entries are streamed chunk by chunk with data descriptors; the
    archive must still verify (CRCs) and every body come back whole."""
    bodies = {
        "big.pdf": bytes(range(256)) * 1000,
        "small.pdf": b"%PDF-1.4 tiny",
    }
    slug = await _login(client)
    keys: dict[str, str] = {}
    ids = []
    for fname in bodies:
        it = await _make_paper(client, slug, title=fname)
        att = await _attach(client, it["id"], fname)
        keys[att["id"].replace("-", "")] = fname
        ids.append(it["id"])

    async def read(key: str) -> bytes:
        for hex_id, fname in keys.items():
            if hex_id in key.replace("-", ""):
                return bodies[fname]
        raise FileNotFoundError(key)

    serve_objects(monkeypatch, read, chunk_size=4096)
    coll = await _file_under(client, slug, "Streamed", ids)

    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip", params={"collection": coll}
    )
    assert r.status_code == 200, r.text
    assert r.headers["x-accel-buffering"] == "no"
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    assert zf.testzip() is None
    for fname, body in bodies.items():
        assert zf.read(fname) == body
        assert zf.getinfo(fname).compress_type == zipfile.ZIP_STORED


async def test_pdf_zip_summary_counts_without_fetching(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SPA's preflight: counts what the archive would hold, reads
    nothing from storage, and reports an empty collection as zero rather
    than an error."""

    async def must_not_read(key: str) -> bytes:
        raise AssertionError("summary must not touch storage")

    serve_objects(monkeypatch, must_not_read)
    slug = await _login(client)
    a = await _make_paper(client, slug, title="With PDF")
    b = await _make_paper(client, slug, title="Text only")
    await _attach(client, a["id"], "a.pdf")
    await _attach(client, a["id"], "a2.pdf")
    await _attach(client, b["id"], "b.txt", content_type="text/plain")
    coll = await _file_under(client, slug, "Counted", [a["id"], b["id"]])
    empty = await _file_under(client, slug, "Empty", [])

    url = f"/api/spaces/{slug}/attachments-zip/summary"
    r = await client.get(url, params={"collection": coll})
    assert r.status_code == 200, r.text
    assert r.json() == {"items": 2, "files": 2, "left_out": 0}
    r = await client.get(url, params={"collection": empty})
    assert r.json() == {"items": 0, "files": 0, "left_out": 0}
    r = await client.get(url, params={"item": [b["id"]]})
    assert r.json() == {"items": 1, "files": 0, "left_out": 0}
    assert (await client.get(url)).status_code == 400


async def test_stream_object_resumes_a_dropped_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A storage read that drops mid-object picks up where it left off
    with a Range request, so the archive entry isn't cut short."""
    import httpx

    body = bytes(range(256)) * 4096  # 1 MiB: several stream chunks
    cut = 300_000
    ranges: list[str | None] = []

    class Dropping(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield body[:cut]
            raise httpx.ReadError("connection reset")

    def handler(request: httpx.Request) -> httpx.Response:
        rng = request.headers.get("range")
        ranges.append(rng)
        if rng is None:
            return httpx.Response(
                200,
                headers={"content-length": str(len(body))},
                stream=Dropping(),
            )
        start = int(rng.removeprefix("bytes=").rstrip("-"))
        return httpx.Response(206, content=body[start:])

    async def fake_presign(key: str, **_: object) -> str:
        return f"http://store/{key}"

    monkeypatch.setattr(storage, "presign_download_internal", fake_presign)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        async with storage.stream_object("k", c) as (size, chunks):
            got = b"".join([chunk async for chunk in chunks])
    assert size == len(body)
    assert got == body
    # The resume asked for exactly the bytes not yet delivered.
    assert ranges[0] is None
    assert ranges[1] is not None
    assert int(ranges[1].removeprefix("bytes=").rstrip("-")) <= cut


async def test_collection_zip_ignores_a_trashed_member(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_read_object(key: str) -> bytes:
        return b"x"

    serve_objects(monkeypatch, fake_read_object)

    slug = await _login(client)
    keep = await _make_paper(client, slug, title="Keep")
    binned = await _make_paper(client, slug, title="Binned")
    await _attach(client, keep["id"], "keep.pdf")
    await _attach(client, binned["id"], "binned.pdf")
    coll = await _file_under(client, slug, "Mixed", [keep["id"], binned["id"]])
    assert (await client.delete(f"/api/items/{binned['id']}")).status_code in (
        200,
        204,
    )

    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip", params={"collection": coll}
    )
    assert r.status_code == 200, r.text
    assert zipfile.ZipFile(io.BytesIO(r.content)).namelist() == [
        "keep.pdf",
        "index.json",
    ]


async def test_collection_zip_404s_for_another_space_collection(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A folder id from elsewhere is a 404, not an empty archive."""
    monkeypatch.setattr(settings, "admin_emails", ["admin@example.com"])
    await login(client, "admin@example.com")
    mine = (
        await client.post("/api/spaces", json={"name": "Mine", "slug": "z-mine"})
    ).json()["slug"]
    other = (
        await client.post("/api/spaces", json={"name": "Other", "slug": "z-other"})
    ).json()["slug"]
    foreign = (
        await client.post(
            f"/api/spaces/{other}/collections", json={"name": "Theirs"}
        )
    ).json()["id"]

    r = await client.get(
        f"/api/spaces/{mine}/attachments-zip", params={"collection": foreign}
    )
    assert r.status_code == 404, r.text


async def test_collection_zip_rejects_both_selectors(
    client: AsyncClient,
) -> None:
    slug = await _login(client)
    item = await _make_paper(client, slug, title="Whatever")
    coll = await _file_under(client, slug, "Folder", [item["id"]])
    r = await client.get(
        f"/api/spaces/{slug}/attachments-zip",
        params={"collection": coll, "item": [item["id"]]},
    )
    assert r.status_code == 400, r.text
