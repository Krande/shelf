"""Outline / heading-extraction worker (Phase C).

Consumes ``shelf.jobs.attachment.outline`` jobs and produces a new
derivation of the attachment's PDF with PDF bookmarks (``set_toc``)
attached, plus a nested outline_json for the SPA's OutlinePanel.

Engine: a font-heuristic lifted out of the GPU runner. Cluster every
text span by font size, treat the largest-font clusters as heading
candidates, optionally filter for "1.2 …"-style section numbering,
and emit one TOC row per heading. PyMuPDF only — no GPU, no model
weights — so this consumer runs cheaply on the CPU pod alongside
extract / ocr.

Input resolution: the worker prefers the latest ``kind='ocr'``
derivation (so the outline is computed on the post-OCR text layer)
and falls back to ``attachments.storage_key`` when no OCR has run.
The ``parent_storage_key`` column on the new derivation row records
which one was used, so the lineage stays explicit.

A generated outline replaces whatever bookmarks the input has. One that
nobody asked for is therefore never queued for a document with bookmarks
of its own, neither by the extraction worker nor after an OCR run
(``queue_outline_after_ocr``); a run the user asks for always goes ahead.

Output: a new derived PDF written to a fresh storage key (never
overwrites). The previous inventory remains in storage for
side-by-side comparison — important when iterating on either
algorithm. Reader resolution (latest outline > latest ocr > original)
makes the new row the default view automatically.
"""

from __future__ import annotations

import asyncio
import logging
import re
import statistics
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import config
from ..services import queue, storage
from ..services.pdf_quality import count_pypdf_outline
from ._db_client import WorkerDB, get_db, pdf_base_key
from ._files import check_pdf_written, fetch_file, put_file, scratch_dir
from ._text import storable_text

log = logging.getLogger("shelf.worker.outline")

MIN_TITLE_LEN = 4

# Recognises "1", "1.2", "1.2.3", "A", "A.1", "Annex B", "Appendix C",
# "Chapter 4" — the prefixes that distinguish a real heading from a
# stray large-font sentence. Headings without a section prefix are
# fine too (we fall back to the unfiltered list when no candidates
# match), but when prefixes ARE present the prefix-matching subset
# is strictly higher precision.
_SEC_RE = re.compile(
    r"^\s*("
    r"\d+(?:\.\d+)*\.?"
    r"|[A-Z](?:\.\d+)*\.?"
    r"|(?:Annex|APPENDIX|Appendix|Chapter|CHAPTER)\s+[A-Z0-9]+"
    r")\s+(.+?)$"
)


def _engine_label() -> str:
    """Versioned identifier persisted to ``outline_engine`` so the UI
    can show which build handled this run."""
    return f"pymupdf-fontheuristic shelf/{config.settings.image_tag}"


async def queue_outline_after_ocr(aid: uuid.UUID, source: Path) -> bool:
    """Queue an outline job for a finished OCR run, if one is wanted.

    ``source`` is the PDF the OCR started from: the upload or its
    rendering, never a copy with a generated outline, so any bookmarks in
    it are the document's own. Those are kept, unless

    * an outline is already asked for. The job may never have been
      published; one that is running may have read the PDF from before
      this OCR, and drops its result when it finds the newer copy; or
    * there is a generated copy from before. The reader prefers it over
      any OCR copy, so left as it is it would hide the new one.

    Otherwise the row is not touched. Returns whether a job was queued.
    """
    db = get_db()
    if await asyncio.to_thread(_has_bookmarks, source):
        proc = await db.get_processing(aid)
        asked_for = proc is not None and proc.outline_status in (
            "queued",
            "running",
        )
        if not asked_for and await db.latest_derivation(aid, "outline") is None:
            return False
    await db.upsert_processing(aid, {"outline_status": "queued"})
    await queue.publish_outline(aid)
    return True


def _has_bookmarks(path: Path) -> bool:
    """Counted like the extraction worker does; unreadable is "no"."""
    from pypdf import PdfReader

    try:
        # An open file: given a path, pypdf reads all of it into memory.
        with open(path, "rb") as file:
            reader = PdfReader(file, strict=False)
            return count_pypdf_outline(reader.outline) > 0
    except Exception:
        log.exception("outline read failed")
        return False


async def _current_input(db: WorkerDB, aid: uuid.UUID, base_key: str) -> str:
    """The PDF an outline is made from: the newest OCR copy, else
    ``base_key``, the upload or a converted upload's rendering."""
    latest = await db.latest_derivation(aid, "ocr")
    return base_key if latest is None else latest.storage_key


async def _superseded(
    db: WorkerDB, aid: uuid.UUID, parent_key: str, base_key: str
) -> bool:
    """Whether the PDF a run has read is no longer the one to outline:
    there is a newer OCR copy, or the OCR copy it read was deleted by
    restoring the upload.

    The status can't tell: another run may have set it to ``running``
    again. Such a run ends without a result and leaves the status alone.
    The OCR queues an outline of its new copy, and the restore cancels the
    job, unless it is asked for again. A new rendering of a converted
    upload doesn't count, since nothing queues one after it.
    """
    return await _current_input(db, aid, base_key) != parent_key


async def _has_outline_of(
    db: WorkerDB, aid: uuid.UUID, parent_key: str
) -> bool:
    """Whether the newest outlined copy was made from this PDF."""
    latest = await db.latest_derivation(aid, "outline")
    return latest is not None and latest.parent_storage_key == parent_key


async def outline_attachment(attachment_id: str | uuid.UUID) -> None:
    """Build an outline for one attachment and write a new derivation."""
    aid = uuid.UUID(str(attachment_id))
    db = get_db()
    att = await db.get_attachment(aid)
    if att is None:
        log.warning("attachment %s not found; skipping outline", aid)
        return
    if att.uploaded_at is None:
        log.warning("attachment %s not uploaded; skipping outline", aid)
        return
    base_key = await pdf_base_key(db, att)
    if base_key is None:
        log.warning(
            "attachment %s (%s) has no PDF; skipping outline",
            aid,
            att.content_type,
        )
        return

    existing_proc = await db.get_processing(aid)
    if existing_proc and existing_proc.outline_status == "cancelled":
        log.info("outline cancelled before pickup for %s; skipping", aid)
        return

    # Prefer the latest OCR'd version as input — it's the one whose
    # text layer is freshest and whose bookmarks the user will see.
    # Fall back to the original PDF (or a converted upload's rendering)
    # when no OCR derivation exists yet.
    parent_key = await _current_input(db, aid, base_key)

    if (
        existing_proc
        and existing_proc.outline_status == "done"
        and await _has_outline_of(db, aid, parent_key)
    ):
        # Every request sets ``queued`` first, so this is a second message
        # for a job that has been done: extraction publishes a queued
        # outline again in case the first was lost. ``done`` alone isn't
        # enough: a run from before an OCR may have written it over the
        # ``queued`` of the job that follows the OCR.
        log.info("outline already made for %s; skipping", aid)
        return

    await db.upsert_processing(
        aid,
        {"outline_status": "running", "outline_engine": _engine_label()},
        parent_storage_key=parent_key,
    )

    with scratch_dir() as tmp:
        source, target = tmp / "source.pdf", tmp / "outlined.pdf"
        await fetch_file(parent_key, source)
        written, outline_json = await asyncio.to_thread(_build_outline, source, target)
        result = target if written else None

        if await _superseded(db, aid, parent_key, base_key):
            log.info("outline of %s is of a superseded PDF; dropped", aid)
            return

        # Cancel-after-running mirror of the OCR worker: drop the result
        # if the user asked for cancel mid-compute. Outline runs are
        # short, but the same shape keeps the cancel UX consistent.
        # ``done`` without an outline of this PDF comes from a run that read
        # an older one; this result is still wanted.
        check = await db.get_processing(aid)
        if (
            check
            and check.outline_status != "running"
            and not (
                check.outline_status == "done"
                and not await _has_outline_of(db, aid, parent_key)
            )
        ):
            log.info(
                "outline result discarded for %s (status=%s); cancelled mid-run",
                aid,
                check.outline_status,
            )
            return

        if result is None:
            previous = await db.latest_derivation(aid, "outline")
            if previous is not None and previous.parent_storage_key != parent_key:
                # The reader would keep showing the previous outlined copy,
                # made from an older PDF. Supersede it with the current one.
                result = source

        if result is None:
            # No headings detected — don't write an empty derivation, just
            # mark done with outline_json=[] so the SPA shows "no outline".
            # The upstream PDF stays the current view.
            if await _superseded(db, aid, parent_key, base_key):
                log.info("outline of %s is of a superseded PDF; dropped", aid)
                return
            await db.upsert_processing(
                aid,
                {
                    "outline_status": "done",
                    "outline_engine": _engine_label(),
                    "outline_completed_at": datetime.now(UTC),
                    "outline_json": [],
                },
                parent_storage_key=parent_key,
            )
            log.info("outline complete for %s; no headings detected", aid)
            return

        new_key = storage.derived_key(att.storage_key, "outline")
        await put_file(new_key, result)
        # Again, as late as possible: storing a large PDF takes a while.
        try:
            superseded = await _superseded(db, aid, parent_key, base_key)
        except BaseException:
            await storage.discard_objects([new_key])  # no row names it yet
            raise
        if superseded:
            log.info("outline of %s is of a superseded PDF; dropped", aid)
            await storage.delete_objects([new_key])
            return
        stored = await db.insert_derivation(
            aid,
            kind="outline",
            storage_key=new_key,
            parent_storage_key=parent_key,
            engine=_engine_label(),
        )
        if stored is None:
            log.info("outline result discarded for %s; called off while storing", aid)
            return
        if await _superseded(db, aid, parent_key, base_key):
            # Too late to take the row back, but the job the OCR queues makes
            # a newer one, and a restore has deleted it. Leave the status to them.
            log.info("outline of %s is of a superseded PDF; not done yet", aid)
            return

        await db.upsert_processing(
            aid,
            {
                "outline_status": "done",
                "outline_engine": _engine_label(),
                "outline_completed_at": datetime.now(UTC),
                "outline_json": outline_json,
            },
            parent_storage_key=parent_key,
        )
    log.info(
        "outline complete for %s; %d top-level entries, parent=%s",
        aid,
        len(outline_json),
        parent_key,
    )


async def mark_failed_terminal(attachment_id: str | uuid.UUID) -> None:
    """Set ``outline_status='failed'`` after JetStream's redelivery
    cap is reached. Best-effort — failures here just log."""
    aid = uuid.UUID(str(attachment_id))
    try:
        await get_db().upsert_processing(
            aid,
            {
                "outline_status": "failed",
                "outline_engine": _engine_label(),
            },
        )
    except Exception:
        log.exception("outline mark_failed_terminal failed for %s", aid)


# ── Engine: PyMuPDF font heuristic ──────────────────────────────────────────


def _build_outline(
    source: Path, target: Path
) -> tuple[bool, list[dict[str, Any]]]:
    """Compute the outline of the PDF at ``source``.

    Returns ``(written, nested_outline_json)``: whether a copy with the
    bookmarks is at ``target``. There is none when no headings were
    detected — the caller skips writing a fresh derivation in that case
    to avoid an empty re-upload.
    """
    import fitz

    doc = fitz.open(source, filetype="pdf")
    try:
        toc = _generate_toc(doc)
        if not toc:
            return False, []
        toc = _normalize_toc_levels(toc)
        try:
            doc.set_toc(toc)
        except Exception as e:
            # Best-effort: a normalised TOC should always be valid, but
            # if PyMuPDF rejects it for any reason we still return the
            # nested JSON for the SPA. The PDF stays bookmark-less.
            log.warning(
                "set_toc rejected outline (%s: %s); saving without it",
                type(e).__name__,
                e,
            )
            return False, _build_nested(toc)
        doc.save(target, garbage=4, deflate=True)
        check_pdf_written(target)
        return True, _build_nested(toc)
    finally:
        doc.close()


def _extract_spans(doc: Any) -> list[dict[str, Any]]:
    """Pull every text span from every page along with font metadata."""
    import fitz

    out: list[dict[str, Any]] = []
    for idx in range(len(doc)):
        page = doc[idx]
        height = page.rect.height
        blocks = page.get_text(
            "dict", flags=fitz.TEXT_PRESERVE_WHITESPACE
        )["blocks"]
        for block in blocks:
            for line in block.get("lines", []):
                merged = storable_text(
                    "".join(s["text"] for s in line.get("spans", []))
                )
                if not merged.strip():
                    continue
                first = line["spans"][0]
                out.append(
                    {
                        "text": merged.strip(),
                        "size": round(first["size"], 1),
                        "bold": bool(first["flags"] & 16),
                        "page": idx + 1,
                        "y": (
                            line["bbox"][1] / height if height else 0.0
                        ),
                    }
                )
    return out


def _detect_headings(
    spans: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], int]]:
    """Cluster spans by font size; the largest few clusters are the
    heading levels. Returns ``[(span, level), …]`` with level 1 ==
    largest font (h1)."""
    if not spans:
        return []
    sizes = [s["size"] for s in spans]
    median = statistics.median(sizes)
    candidates = [s for s in spans if s["size"] > median + 0.5]
    if not candidates:
        return []
    distinct = sorted({s["size"] for s in candidates}, reverse=True)
    rank = {sz: idx + 1 for idx, sz in enumerate(distinct[:6])}
    return [(s, rank[s["size"]]) for s in candidates if s["size"] in rank]


def _is_valid_section_num(num: str, _m: re.Match[str]) -> bool:
    """Reject false-positive section numbers (units, dates, …)."""
    bad = {"e.g", "i.e", "vs", "etc"}
    if num.lower().rstrip(".") in bad:
        return False
    if num.replace(".", "").isdigit() and len(num) >= 4:
        return False
    return True


def _filter_short_titles(
    headings: list[tuple[dict[str, Any], int]],
) -> list[tuple[dict[str, Any], int]]:
    return [
        (s, lv) for s, lv in headings if len(s["text"]) >= MIN_TITLE_LEN
    ]


def _generate_toc(doc: Any) -> list[list[Any]]:
    """Return a TOC tree in the shape ``doc.set_toc`` expects:
    ``[[level, title, page], …]`` (PyMuPDF flat-list-with-levels)."""
    spans = _extract_spans(doc)
    raw = _detect_headings(spans)
    raw = _filter_short_titles(raw)

    # Section-number filter: prefer entries that look like "1.2 Foo"
    # over plain large-font sentences when the doc has any.
    numbered: list[tuple[dict[str, Any], int]] = []
    plain: list[tuple[dict[str, Any], int]] = []
    for s, lv in raw:
        m = _SEC_RE.match(s["text"])
        if m and _is_valid_section_num(m.group(1), m):
            numbered.append((s, lv))
        else:
            plain.append((s, lv))
    chosen = numbered or plain

    toc: list[list[Any]] = []
    for s, lv in chosen:
        toc.append([lv, s["text"][:200], s["page"]])
    return toc


def _normalize_toc_levels(toc: list[list[Any]]) -> list[list[Any]]:
    """PyMuPDF's set_toc requires the first row to be level 1 and each
    subsequent row's level to be at most prev+1. _detect_headings picks
    its levels from font-size clusters, so a doc whose chosen headings
    happen to fall into clusters {2, 3, 5} (no level-1 headings, gap
    between 3 and 5) would otherwise hit "bad hierarchy level". Compress
    the level column onto a contiguous 1..N range while preserving the
    relative ordering."""
    if not toc:
        return toc
    out: list[list[Any]] = []
    prev = 0
    for lv, title, page in toc:
        new_lv = max(1, min(lv, prev + 1))
        out.append([new_lv, title, page])
        prev = new_lv
    return out


def _build_nested(toc: list[list[Any]]) -> list[dict[str, Any]]:
    """Stack-based tree assembly from PyMuPDF flat-list-with-levels.
    Output shape is what the SPA's OutlinePanel renders:

        [{"title": "...", "page": N, "items": [...]}, ...]
    """
    if not toc:
        return []
    root: list[dict[str, Any]] = []
    stack: list[tuple[int, list[dict[str, Any]]]] = [(0, root)]
    for lv, title, page in toc:
        while stack and stack[-1][0] >= lv:
            stack.pop()
        if not stack:
            stack = [(0, root)]
        node: dict[str, Any] = {
            "title": title,
            "page": page,
            "items": [],
        }
        stack[-1][1].append(node)
        stack.append((lv, node["items"]))
    return root
