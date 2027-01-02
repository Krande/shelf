"""Text the extraction worker must be able to store, whatever the PDF.

Two limits used to fail a whole document: Postgres refuses a tsvector
over 1 MB, and text that isn't valid UTF-8 (half a surrogate pair, NUL)
never reaches it.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import obstore
import pytest
from httpx import AsyncClient
from obstore.store import MemoryStore
from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
)
from sqlalchemy import select

from shelf.db import session_factory
from shelf.models import (
    Attachment,
    AttachmentPage,
    AttachmentProcessing,
    Item,
    Note,
    Space,
)
from shelf.services import storage
from shelf.services.pdf_quality import assess_text_quality
from shelf.worker import convert as convert_mod
from shelf.worker import extract as extract_mod
from shelf.worker import outline as outline_mod
from tests.helpers import login


@pytest.fixture(autouse=True)
def memory_store() -> Iterator[None]:
    storage._store = MemoryStore()
    yield
    storage.reset_store()


def _pdf(page_streams: list[bytes], to_unicode: bytes | None = None) -> bytes:
    """One page per content stream, all using font /F1, optionally with
    a ToUnicode map."""
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
            NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
        }
    )
    if to_unicode is not None:
        cmap = DecodedStreamObject()
        cmap.set_data(to_unicode)
        font[NameObject("/ToUnicode")] = writer._add_object(cmap)
    font_ref = writer._add_object(font)
    for content in page_streams:
        page = writer.add_blank_page(width=612, height=792)
        stream = DecodedStreamObject()
        stream.set_data(content)
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})}
        )
        page[NameObject("/Contents")] = writer._add_object(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _show(text: str) -> bytes:
    return f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")


# '1' and '2' map to the two halves of U+1F600, '3' to NUL.
_HALVES_CMAP = b"""/CIDInit /ProcSet findresource begin
begincmap
1 begincodespacerange
<00> <FF>
endcodespacerange
3 beginbfchar
<31> <D83D>
<32> <DE00>
<33> <0000>
endbfchar
endcmap
end
"""


async def _attachment(client: AsyncClient, body: bytes) -> tuple[str, uuid.UUID]:
    """A stored, uploaded PDF. Returns its space's slug and its id."""
    user_id = uuid.UUID(await login(client, "alice@example.com"))
    async with session_factory() as db:
        space = (await db.execute(select(Space))).scalars().first()
        assert space is not None
        item = Item(
            space_id=space.id,
            item_type="document",
            data={"title": "T"},
            created_by=user_id,
        )
        db.add(item)
        await db.flush()
        att = Attachment(
            item_id=item.id,
            storage_key=f"spaces/{space.id}/{uuid.uuid4()}",
            filename="p.pdf",
            content_type="application/pdf",
            uploaded_at=datetime.now(UTC),
        )
        db.add(att)
        await db.commit()
        await obstore.put_async(storage.get_store(), att.storage_key, body)
        return space.slug, att.id


@pytest.mark.parametrize("page_count", [1, 40])
async def test_text_over_the_tsvector_limit_is_stored_and_found(
    client: AsyncClient, page_count: int
) -> None:
    """1.2 million characters of distinct numbers, over the limit for the
    document as a whole and, on a single page, for that page too."""
    numbers = [str(n) for n in range(1_000_000, 1_150_000)]
    per_page = len(numbers) // page_count
    body = _pdf(
        [
            _show(" ".join(numbers[i * per_page : (i + 1) * per_page]))
            for i in range(page_count)
        ]
    )
    slug, aid = await _attachment(client, body)

    await extract_mod.extract_attachment(aid)

    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        assert att.extraction_status == "extracted"
        assert att.text_chars is not None and att.text_chars > 1_100_000
    found = await client.get(
        f"/api/spaces/{slug}/items", params={"q": "1149999", "scope": "fulltext"}
    )
    assert found.status_code == 200, found.text
    assert found.json()["total"] == 1


async def test_note_over_the_tsvector_limit_is_stored(client: AsyncClient) -> None:
    _, aid = await _attachment(client, b"")
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        text = " ".join(str(n) for n in range(1_000_000, 1_150_000))
        db.add(Note(item_id=att.item_id, content_html=text, content_text=text))
        await db.commit()


async def test_unstorable_characters_do_not_fail_the_document(
    client: AsyncClient,
) -> None:
    """A lone half becomes U+FFFD, two halves in a row the character they
    make, NUL disappears; the text around them is untouched."""
    body = _pdf(
        [_show("lone 1 half"), _show("pair 12 joined"), _show("nul 3 gone")],
        _HALVES_CMAP,
    )
    _, aid = await _attachment(client, body)

    await extract_mod.extract_attachment(aid)

    async with session_factory() as db:
        pages = (
            await db.execute(
                select(AttachmentPage.text)
                .where(AttachmentPage.attachment_id == aid)
                .order_by(AttachmentPage.page_number)
            )
        ).scalars().all()
        assert pages == [
            "lone \ufffd half",
            "pair \U0001f600 joined",
            "nul  gone",
        ]
        att = await db.get(Attachment, aid)
        assert att is not None
        assert att.text_content == "\n".join(pages)


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        ("plain, æøå, 漢字, \U0001f600, \ufffd\t\n", "plain, æøå, 漢字, \U0001f600, \ufffd\t\n"),
        ("a\ud83db", "a\ufffdb"),
        ("a\ude00", "a\ufffd"),
        ("\ud83d\ude00", "\U0001f600"),
        ("\ude00\ud83d", "\ufffd\ufffd"),
        ("\ud83d\ud83d\ude00", "\ufffd\U0001f600"),
        ("a\x00b", "ab"),
        ("", ""),
    ],
)
def test_storable_text(raw: str, stored: str) -> None:
    from shelf.worker._text import storable_text

    assert storable_text(raw) == stored
    stored.encode("utf-8")


def test_replaced_characters_weigh_like_any_unreadable_one() -> None:
    """One U+FFFD per lost character: a few in a readable page don't send
    it to OCR, a page of nothing else does."""
    from shelf.worker._text import storable_text

    readable = "word " * 200
    few = storable_text(readable + "\ud83d" * 5)
    assert few.count("\ufffd") == 5
    assert not assess_text_quality(few, 1).needs_ocr
    # Joined pairs lost nothing and don't count at all.
    pairs = storable_text(readable + "\ud83d\ude00" * 50)
    assert assess_text_quality(pairs, 1).replacement_char_ratio == 0
    assert assess_text_quality(storable_text("\ud83d" * 1000), 1).needs_ocr


async def test_outline_titles_are_storable(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """outline_json is JSONB, which refuses NUL and lone halves alike."""
    import fitz

    doc = fitz.open()
    doc.new_page()
    body = doc.tobytes()
    _, aid = await _attachment(client, body)

    def span(text: str, size: float) -> dict:
        return {"text": text, "size": size, "flags": 0}

    lines = [
        {"spans": [span("Alpha\x00 \ud83d", 20.0)], "bbox": (0, 0, 1, 1)},
        # The two halves of one character in neighbouring spans.
        {"spans": [span("Beta \ud83d", 20.0), span("\ude00", 20.0)], "bbox": (0, 0, 1, 1)},
        *({"spans": [span("body", 10.0)], "bbox": (0, 0, 1, 1)} for _ in range(5)),
    ]
    monkeypatch.setattr(
        fitz.Page, "get_text", lambda *_a, **_k: {"blocks": [{"lines": lines}]}
    )

    await outline_mod.outline_attachment(aid)

    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, aid)
        assert proc is not None
        assert proc.outline_status == "done"
        assert [e["title"] for e in proc.outline_json] == [
            "Alpha \ufffd",
            "Beta \U0001f600",
        ]


async def test_conversion_error_is_storable(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reason a conversion failed quotes the renderer's answer; the
    failure to report is the renderer's, not the database's."""
    _, aid = await _attachment(client, b"x")
    async with session_factory() as db:
        att = await db.get(Attachment, aid)
        assert att is not None
        att.filename, att.content_type = "p.png", "image/png"
        await db.commit()

    async def fail(_key: str, _new_key: str, _ext: str) -> tuple[int, int]:
        raise RuntimeError("bad\x00 frame \ud83d")

    monkeypatch.setattr(convert_mod, "_convert_image", fail)
    with pytest.raises(RuntimeError, match="bad"):
        await convert_mod.convert_attachment(aid)

    async with session_factory() as db:
        proc = await db.get(AttachmentProcessing, aid)
        assert proc is not None
        assert proc.convert_error == "RuntimeError: bad frame \ufffd"
