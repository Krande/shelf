"""The SQL and the Python form of "is a PDF" and "shelf converts this"."""

import sys
from itertools import product

from httpx import AsyncClient
from sqlalchemy import insert, select

from shelf.db import session_factory
from shelf.models import Attachment, Item, Space
from shelf.services import conversion

from .helpers import get_me, login

NAMES = [
    "",
    "noext",
    ".",
    "..",
    "...",
    ".pdf",
    "..pdf",
    "a..pdf",
    "a.pdf",
    "A.PDF",
    "a.Pdf",
    "a.pdf.",
    "a.pdf ",
    " .pdf",
    "a.pdf\n",
    "a\nb.pdf",
    "a.pdf\nb",
    "a.pdfx",
    "apdf",
    "a_pdf",
    "a%pdf",
    "a.pd_",
    "a.%",
    "%.pdf",
    "a.docx.pdf",
    "a.pdf.docx",
    "a.tar.gz",
    "dir/a.pdf",
    "dir/.pdf",
    "dir.pdf/a",
    "dir.pdf/",
    "dir.pdf//",
    "dir.pdf/.",
    "dir.pdf/./",
    "dir.pdf/..",
    "/",
    "/.pdf",
    "dir\\a.pdf",
    "dir\\.pdf",
    "a\\.pdf",
    "a.pdf\\",
    "a.pdf\\\\",
    "a.\\pdf",
    "a\\",
    "a'b\".pdf",
    "a(b)[c]{1}+?*^$|.pdf",
    "æøå.pdf",
    "文書.docx",
    "📄.pdf",
    "e\u0301.pdf",
    "a.\u212apdf",
    "a.T\u0130F",
    "a.g\u0131f",
    "a.\uff50\uff44\uff46",
    "a\u200b.pdf",
    "a.pdf\u00a0",
    "a.txt",
    *(f"a{ext}" for ext in conversion.SUPPORTED_EXTENSIONS),
    *(f"A{ext.upper()}" for ext in conversion.SUPPORTED_EXTENSIONS),
]

TYPES = [
    "",
    " ",
    ";",
    "; charset=binary",
    "application/pdf",
    "Application/PDF",
    " application/pdf ",
    "\tapplication/pdf\u00a0",
    "\u3000application/pdf\x1f",
    "\u200bapplication/pdf",
    "application/pdf; name=a.docx",
    "application/pdf ;x",
    "application/pdfx",
    "x-application/pdf",
    "application/x-pdf",
    "application/octet-stream",
    "APPLICATION/OCTET-STREAM; x=y",
    "binary/octet-stream",
    "text/plain",
    "text/plain; application/pdf",
    "image/png; q=1",
    "IMAGE/JPG",
    "image/svg+xml",
    "%",
    "application_pdf",
    *conversion._BY_CONTENT_TYPE,
]


async def personal_space(client: AsyncClient) -> str:
    await login(client, "alice@example.com")
    return f"u-{(await get_me(client))['id'].replace('-', '')[:8]}"


async def test_sql_and_python_agree(client: AsyncClient) -> None:
    slug = await personal_space(client)
    cases = list(product(NAMES, TYPES))
    async with session_factory() as db:
        space_id = await db.scalar(select(Space.id).where(Space.slug == slug))
        assert space_id is not None
        item = Item(space_id=space_id, item_type="document", data={})
        db.add(item)
        await db.flush()
        await db.execute(
            insert(Attachment),
            [
                {
                    "item_id": item.id,
                    "storage_key": f"key-{n}",
                    "filename": name,
                    "content_type": content_type,
                }
                for n, (name, content_type) in enumerate(cases)
            ],
        )
        rows = (
            await db.execute(
                select(
                    Attachment.filename,
                    Attachment.content_type,
                    conversion.is_pdf_clause(),
                    conversion.is_convertible_clause(),
                    conversion.is_document_clause(),
                )
            )
        ).all()
        await db.rollback()

    assert len(rows) == len(cases)
    wrong = []
    for name, content_type, pdf, convertible, document in rows:
        expect_pdf = conversion.is_pdf(content_type, name)
        expect_convertible = conversion.route_for(name, content_type) is not None
        if (pdf, convertible, document) != (
            expect_pdf,
            expect_convertible,
            expect_pdf or expect_convertible,
        ):
            wrong.append((name, content_type, pdf, convertible, document))
    assert wrong == []
    # Not vacuous: every combination that can happen does.
    assert {(r[2], r[3]) for r in rows} == {(True, False), (False, True), (False, False)}


def test_the_sql_form_trims_what_python_strips() -> None:
    every_space = {chr(c) for c in range(sys.maxunicode + 1) if chr(c).isspace()}
    assert set(conversion._WHITESPACE) == every_space
