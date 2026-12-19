"""Failures posted to an issue tracker: fingerprint, scrub, dedup, switch, cap.

The forge is a fake behind httpx.MockTransport that speaks enough of
GitHub's and Forgejo's issue API for the client: it checks the token on
every call and keeps issues, labels and comments in memory, so a test
can assert exactly what would have reached the tracker.
"""

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import select

from shelf.config import settings
from shelf.db import session_factory
from shelf.main import app
from shelf.models import (
    Attachment,
    AttachmentPage,
    FailureFingerprint,
    IssueReportPost,
    Item,
)
from shelf.services import issue_reporting
from shelf.services.failure_report import build_report, issue_body
from shelf.services.forge_client import ForgeClient
from shelf.worker import __main__ as worker_main
from shelf.worker import _db_client

from .helpers import login
from .test_worker_api import _mint_worker_token

ADMIN = "admin@example.com"
TOKEN = "ghp_" + "T0kenValue" * 4  # the shape a real GitHub token has
REPO = "owner/repo"


class FakeForge:
    """Just enough of /repos/{owner}/{name}/... for ForgeClient."""

    def __init__(self, forge: str = "github") -> None:
        self.forge = forge
        self.prefix = "/api/v1/repos/" + REPO if forge == "forgejo" else "/repos/" + REPO
        self.issues: dict[int, dict[str, Any]] = {}
        self.labels: dict[str, int] = {}
        self.comments: list[tuple[int, str]] = []
        self.calls: list[tuple[str, str]] = []
        self.fail_with: int | None = None
        self.can_write = True

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [c for c in self.calls if c[0] != "GET"]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def _issue_json(self, n: int) -> dict[str, Any]:
        i = self.issues[n]
        return {
            "number": n,
            "html_url": f"https://forge.test/{REPO}/issues/{n}",
            "state": i["state"],
            "labels": [{"name": name} for name in i["labels"]],
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        assert request.headers["authorization"] == f"token {TOKEN}"
        assert TOKEN not in str(request.url)
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"message": "forge is down"})
        assert path.startswith(self.prefix), path
        rest = path[len(self.prefix) :]
        body = json.loads(request.content) if request.content else {}

        if rest == "" and method == "GET":
            return httpx.Response(200, json={"full_name": REPO, "has_issues": True})

        if rest == "/labels":
            if method == "GET":
                return httpx.Response(
                    200, json=[{"id": i, "name": n} for n, i in self.labels.items()]
                )
            if not self.can_write:
                return httpx.Response(403, json={"message": "forbidden"})
            if not body.get("name"):
                return httpx.Response(422, json={"message": "Validation Failed"})
            if body["name"] in self.labels:
                return httpx.Response(422, json={"message": "already_exists"})
            self.labels[body["name"]] = len(self.labels) + 100
            return httpx.Response(201, json={"id": self.labels[body["name"]], "name": body["name"]})

        if rest == "/issues":
            if method == "GET":
                wanted = request.url.params.get("labels")
                found = [
                    self._issue_json(n)
                    for n, i in self.issues.items()
                    if wanted is None or wanted in i["labels"]
                ]
                return httpx.Response(200, json=found)
            if not self.can_write:
                return httpx.Response(403, json={"message": "forbidden"})
            if not body.get("title"):
                return httpx.Response(422, json={"message": "Missing title"})
            names: list[str] = []
            for lab in body.get("labels", []):
                if self.forge == "forgejo":
                    assert isinstance(lab, int), "Forgejo takes label ids"
                    names.append(next(n for n, i in self.labels.items() if i == lab))
                else:
                    assert isinstance(lab, str)
                    names.append(lab)
            n = len(self.issues) + 1
            self.issues[n] = {
                "title": body["title"],
                "body": body["body"],
                "labels": names,
                "state": "open",
            }
            return httpx.Response(201, json=self._issue_json(n))

        m = re.fullmatch(r"/issues/(\d+)(/comments)?", rest)
        if m:
            n = int(m.group(1))
            if n not in self.issues:
                return httpx.Response(404, json={"message": "Not Found"})
            if m.group(2):
                self.comments.append((n, body["body"]))
                return httpx.Response(201, json={"id": len(self.comments)})
            if method == "PATCH":
                self.issues[n]["state"] = body["state"]
            return httpx.Response(200, json=self._issue_json(n))

        return httpx.Response(404, json={"message": f"unexpected {method} {path}"})


@pytest.fixture(autouse=True)
def reporting_settings(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings, "issue_report_token", SecretStr(TOKEN))
    monkeypatch.setattr(settings, "issue_report_allowed_hosts", ["forge.example.org"])
    monkeypatch.setattr(settings, "issue_report_max_new_per_hour", 5)
    monkeypatch.setattr(settings, "issue_report_comment_interval_seconds", 3600)
    monkeypatch.delenv("SHELF_WORKER_BACKEND", raising=False)
    issue_reporting.invalidate_cache()
    _db_client.reset_db()
    yield
    issue_reporting.invalidate_cache()
    issue_reporting.transport_override = None
    _db_client.reset_db()


@pytest.fixture
async def admin(client: AsyncClient, monkeypatch: pytest.MonkeyPatch) -> AsyncClient:
    monkeypatch.setattr(settings, "admin_emails", [ADMIN])
    await login(client, ADMIN)
    return client


async def _configure(client: AsyncClient, **overrides: Any) -> dict[str, Any]:
    body = {"enabled": True, "forge": "github", "base_url": "", "repository": REPO}
    body.update(overrides)
    r = await client.put("/api/admin/issue-reporting", json=body)
    assert r.status_code == 200, r.text
    data: dict[str, Any] = r.json()
    return data


def _raise(message: str, exc_type: type[Exception] = ValueError) -> Exception:
    """An exception with a real traceback, raised from one fixed place so
    two calls differ only in their message."""
    try:
        raise exc_type(message)
    except Exception as exc:
        return exc


async def _fail(message: str, *, context: str = "GET /api/items/{item_id}") -> None:
    issue_reporting.capture(_raise(message), kind="request", context=context)
    await issue_reporting.drain()


async def _fingerprints() -> list[FailureFingerprint]:
    async with session_factory() as db:
        return list((await db.execute(select(FailureFingerprint))).scalars().all())


async def _posts() -> list[IssueReportPost]:
    async with session_factory() as db:
        rows = await db.execute(select(IssueReportPost).order_by(IssueReportPost.created_at))
        return list(rows.scalars().all())


# ── Fingerprint ──────────────────────────────────────────────────────────────


def test_fingerprint_ignores_ids_numbers_paths_and_times() -> None:
    a, _ = build_report(
        _raise(
            f"attachment {uuid.uuid4()} page 3 at 2026-01-02T03:04:05Z "
            "in /srv/data/a1b2c3d4e5f6/x.pdf: offset 0xdeadbeef"
        ),
        kind="job",
        context="ocr",
    )
    b, _ = build_report(
        _raise(
            f"attachment {uuid.uuid4()} page 117 at 2026-11-12T13:14:15Z "
            "in /home/someone/elsewhere/other.pdf: offset 0x1f2e"
        ),
        kind="job",
        context="ocr",
    )
    assert a.fingerprint == b.fingerprint

    other_type, _ = build_report(
        _raise(f"attachment {uuid.uuid4()} page 3", KeyError), kind="job", context="ocr"
    )
    other_job, _ = build_report(
        _raise(f"attachment {uuid.uuid4()} page 3"), kind="job", context="extract"
    )
    other_cause, _ = build_report(_raise("cannot decode stream"), kind="job", context="ocr")
    assert len({a.fingerprint, other_type.fingerprint, other_job.fingerprint}) == 3
    assert other_cause.fingerprint != a.fingerprint


# ── Scrubbing ────────────────────────────────────────────────────────────────


def test_scrub_keeps_token_email_and_file_name_out_of_the_body() -> None:
    # Values arrive at runtime, as they would — not as literals in the
    # raising line, which is source code and shown as such.
    email = "jane.doe@example.com"
    file_name = "Quarterly Merger Plan.pdf"
    title = "Merger plan for Acme"
    parts = {
        "token": TOKEN,
        "file": file_name,
        "email": email,
        "title": title,
        "db": "postgresql://shelf:hunter2pw@db:5432/shelf",
        "cookie": "shelf_session=abc.def.ghi",
    }

    def handler(p: dict[str, str]) -> None:
        raise RuntimeError(
            "upload failed: Authorization: Bearer {token} for {email} on "
            "{file} ({title}) via {db}; Cookie: {cookie}".format(**p)
        )

    try:
        try:
            handler(parts)
        except RuntimeError as inner:
            raise OSError(f"could not open '/tmp/uploads/{file_name}'") from inner
    except OSError as exc:
        report, scrub = build_report(
            exc,
            kind="job",
            context="convert",
            secrets=[TOKEN, "hunter2pw"],
            sensitive=[file_name, title],
        )

    body = issue_body(
        fingerprint=report.fingerprint,
        kind=report.kind,
        context=report.context,
        error_type=report.error_type,
        message=report.message,
        stack=report.stack,
        version="test",
        first_seen="now",
        last_seen="now",
        count=1,
    )
    for leaked in (TOKEN, email, file_name, "Quarterly", title, "hunter2pw", "abc.def.ghi"):
        assert leaked not in body, leaked
    # The trace is still there, and what was struck is findable by hash.
    assert "RuntimeError" in body and "OSError" in body
    assert "/tmp/uploads" not in report.message
    assert email in scrub.redactions.values()
    assert any(file_name in v for v in scrub.redactions.values())
    assert TOKEN not in scrub.redactions.values()  # secrets are not logged


def test_scrub_strips_sql_parameters_and_key_details() -> None:
    exc = _raise(
        "(psycopg.errors.UniqueViolation) duplicate key value\n"
        "DETAIL:  Key (email)=(someone@example.com) already exists.\n"
        "[SQL: INSERT INTO users (email) VALUES (%(email)s)]\n"
        "[parameters: {'email': 'someone@example.com', 'name': 'Someone Private'}]\n"
        "(Background on this error at: https://sqlalche.me/e/20/gkpj)"
    )
    report, _ = build_report(exc, kind="request", context="POST /api/admin/users")
    assert "someone@example.com" not in report.message
    assert "Someone Private" not in report.message
    assert "[SQL: INSERT INTO users" in report.message


def test_short_secrets_are_not_struck_literally() -> None:
    from shelf.services.failure_report import Scrubber

    # The dev database password is "shelf": struck literally, every
    # path in a trace would go with it.
    assert Scrubber(secrets=["shelf"]).secrets_only("shelf/api/items.py") == ("shelf/api/items.py")
    assert TOKEN not in Scrubber(secrets=[TOKEN]).secrets_only(f"x {TOKEN} y")


def test_scrub_strips_pydantic_input_values() -> None:
    from pydantic import BaseModel

    class Meta(BaseModel):
        year: int

    try:
        Meta.model_validate({"year": "Private Diary of Someone"})
    except Exception as exc:
        report, _ = build_report(exc, kind="request", context="POST /api/items")
    assert "Private Diary" not in report.message
    assert "input_value=<redacted>" in report.message


def test_scrub_strikes_runs_of_the_documents_text() -> None:
    from shelf.services.failure_report import Scrubber

    scrub = Scrubber(corpus=PAGE_TEXT)
    out = scrub.message("bad glyph in revenue projections remain strictly confidential, page 4")
    assert "projections remain strictly" not in out
    assert "<text:" in out and out.startswith("bad glyph in")
    # Ordinary words the document happens to share are left alone.
    assert scrub.message("the board") == "the board"


def test_indented_message_lines_are_scrubbed_in_a_worker_stack() -> None:
    """Exception messages carry indented lines (subprocess stderr,
    pydantic's error list): only frame lines and their source line are
    code; the rest is message, indented or not."""
    from shelf.services.failure_report import FailureReport, rescrub

    stack = (
        "Traceback (most recent call last):\n"
        '  File "shelf/worker/ocr.py", line 120, in ocr_attachment\n'
        "    await run_ocrmypdf(path)\n"
        "RuntimeError: ocrmypdf failed:\n"
        "  input file Quarterly-Report-ACME.pdf could not be read\n"
        "  /home/alice/uploads/secret-plans.pdf"
    )
    report = FailureReport(
        fingerprint="0123456789ab",
        kind="job",
        context="ocr",
        error_type="RuntimeError",
        message=stack.split("RuntimeError: ", 1)[1],
        stack=stack,
    )
    out, _ = rescrub(report, sensitive=["Quarterly-Report-ACME.pdf"])
    for leaked in ("Quarterly-Report-ACME", "/home/alice", "secret-plans"):
        assert leaked not in out.stack, leaked
        assert leaked not in out.message, leaked
    # The code stays readable.
    assert '  File "shelf/worker/ocr.py", line 120, in ocr_attachment' in out.stack
    assert "    await run_ocrmypdf(path)" in out.stack

    # The same failure built in-process: the message is scrubbed whole.
    exc = _raise(
        "ocrmypdf failed:\n  input file "
        + "Quarterly-Report-ACME.pdf"
        + " could not be read\n  /home/alice/uploads/secret-plans.pdf",
        RuntimeError,
    )
    built, _ = build_report(exc, kind="job", context="ocr")
    for leaked in ("Quarterly-Report-ACME", "/home/alice", "secret-plans"):
        assert leaked not in built.stack and leaked not in built.message, leaked


def test_large_corpus_scrubs_quickly() -> None:
    """A big document must not stall the event loop's thread pool either:
    shingles are built once (capped), each window is a set lookup."""
    import random
    import time

    from shelf.services.failure_report import FailureReport, rescrub

    rng = random.Random(7)
    vocab = [
        "".join(rng.choice("abcdefghij") for _ in range(rng.randint(3, 9))) for _ in range(5000)
    ]
    pages = [" ".join(rng.choice(vocab) for _ in range(500)) for _ in range(6000)]
    assert sum(map(len, pages)) > 18_000_000
    secret_run = " ".join(pages[0].split()[100:108])
    words = [rng.choice(vocab) for _ in range(6000)]
    # Near the start: the stored message is capped after scrubbing, and
    # the run must be inside what is kept for the check to mean anything.
    message = " ".join(words[:50]) + " " + secret_run + " " + " ".join(words[50:])
    report = FailureReport("0123456789ab", "job", "ocr", "RuntimeError", message, "")

    start = time.perf_counter()
    out, _ = rescrub(report, corpus=pages)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.5, elapsed
    assert secret_run not in out.message
    assert "<text:" in out.message


def test_body_is_capped() -> None:
    def deep(n: int) -> None:
        if n == 0:
            raise ValueError("x" * 10_000)
        deep(n - 1)

    try:
        deep(300)
    except ValueError as exc:
        report, _ = build_report(exc, kind="job", context="ocr")
    body = issue_body(
        fingerprint=report.fingerprint,
        kind="job",
        context="ocr",
        error_type=report.error_type,
        message=report.message,
        stack=report.stack * 5,
        version="v",
        first_seen="a",
        last_seen="b",
        count=1,
    )
    assert len(body) <= 60_000
    assert len(report.message) < 2_100


# ── Off switch ───────────────────────────────────────────────────────────────


async def test_off_by_default_nothing_recorded_or_posted(admin: AsyncClient) -> None:
    forge = FakeForge()
    status = (await admin.get("/api/admin/issue-reporting")).json()
    assert status["enabled"] is False

    await _fail("boom")
    assert await _fingerprints() == []
    await issue_reporting.post_pending(transport=forge.transport())
    assert forge.calls == []


async def test_switching_off_stops_posting_what_is_queued(admin: AsyncClient) -> None:
    forge = FakeForge()
    await _configure(admin)
    await _fail("boom")
    assert len(await _fingerprints()) == 1

    await _configure(admin, enabled=False)
    await issue_reporting.post_pending(transport=forge.transport())
    assert forge.calls == []


# ── Dedup ────────────────────────────────────────────────────────────────────


async def test_new_then_repeat_comment_then_reopen(admin: AsyncClient) -> None:
    forge = FakeForge()
    t = forge.transport()
    await _configure(admin)
    now = datetime.now(UTC)

    await _fail(f"item {uuid.uuid4()} not loadable")
    await issue_reporting.post_pending(transport=t, now=now)
    assert len(forge.issues) == 1
    issue = forge.issues[1]
    (fp,) = await _fingerprints()
    assert issue["labels"] == [f"failure-fp:{fp.fingerprint}"]
    assert "GET /api/items/{item_id}" in issue["body"]

    # Same cause, other ids: counted against the same fingerprint, and
    # held until the comment interval has passed.
    await _fail(f"item {uuid.uuid4()} not loadable")
    await _fail(f"item {uuid.uuid4()} not loadable")
    await issue_reporting.post_pending(transport=t, now=now + timedelta(minutes=10))
    assert forge.comments == []
    (fp,) = await _fingerprints()
    assert (fp.count, fp.unreported) == (3, 2)

    await issue_reporting.post_pending(transport=t, now=now + timedelta(minutes=61))
    assert len(forge.issues) == 1
    assert len(forge.comments) == 1
    assert "**2** more times" in forge.comments[0][1]
    assert "**3** in all" in forge.comments[0][1]

    # Closed on the tracker, then seen again: reopened and commented.
    forge.issues[1]["state"] = "closed"
    await _fail(f"item {uuid.uuid4()} not loadable")
    await issue_reporting.post_pending(transport=t, now=now + timedelta(minutes=125))
    assert forge.issues[1]["state"] == "open"
    assert len(forge.comments) == 2
    assert [p.action for p in await _posts() if p.ok] == ["open", "comment", "reopen", "comment"]


async def test_adopts_an_issue_already_on_the_tracker(admin: AsyncClient) -> None:
    forge = FakeForge()
    await _configure(admin)
    await _fail("same thing")
    (fp,) = await _fingerprints()
    forge.issues[7] = {
        "title": "old",
        "body": "",
        "labels": [f"failure-fp:{fp.fingerprint}"],
        "state": "closed",
    }
    await issue_reporting.post_pending(transport=forge.transport())
    assert set(forge.issues) == {7}
    assert forge.issues[7]["state"] == "open"
    assert forge.comments and forge.comments[0][0] == 7


async def test_forgejo_labels_by_id(admin: AsyncClient) -> None:
    forge = FakeForge("forgejo")
    await _configure(admin, forge="forgejo", base_url="https://forge.example.org")
    await _fail("broken")
    await issue_reporting.post_pending(transport=forge.transport())
    (fp,) = await _fingerprints()
    assert forge.issues[1]["labels"] == [f"failure-fp:{fp.fingerprint}"]
    assert f"failure-fp:{fp.fingerprint}" in forge.labels


# ── Rate limit, backoff ──────────────────────────────────────────────────────


async def test_new_issues_capped_per_hour(
    admin: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "issue_report_max_new_per_hour", 2)
    forge = FakeForge()
    t = forge.transport()
    await _configure(admin)
    for job in ("a", "b", "c", "d"):
        await _fail("crash", context=f"GET /api/{job}")
    now = datetime.now(UTC)

    await issue_reporting.post_pending(transport=t, now=now)
    assert len(forge.issues) == 2
    await issue_reporting.post_pending(transport=t, now=now + timedelta(minutes=5))
    assert len(forge.issues) == 2
    assert len([f for f in await _fingerprints() if f.unreported]) == 2

    # The window is counted from the posts' own timestamps (real time),
    # so step past it from there.
    later = datetime.now(UTC) + timedelta(minutes=61)
    await issue_reporting.post_pending(transport=t, now=later)
    assert len(forge.issues) == 4


async def test_spent_budget_does_not_starve_repeats(
    admin: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no new issues left this hour, held-back new fingerprints must
    not fill the batch ahead of an existing issue's repeat."""
    monkeypatch.setattr(settings, "issue_report_max_new_per_hour", 1)
    forge = FakeForge()
    t = forge.transport()
    await _configure(admin)
    await _fail("the old one", context="GET /api/old")
    await issue_reporting.post_pending(transport=t)
    assert len(forge.issues) == 1  # budget now spent

    # 25 new causes, all older in the queue than the repeat below.
    for n in range(25):
        await _fail("new cause", context=f"GET /api/new{chr(97 + n)}")
    await _fail("the old one", context="GET /api/old")

    later = datetime.now(UTC) + timedelta(minutes=61)
    async with session_factory() as db:
        await db.execute(
            # Keep the budget spent at `later`: the open happened "now".
            IssueReportPost.__table__.update().values(created_at=later - timedelta(minutes=5))
        )
        # And make the existing issue's fingerprint the newest in the
        # queue, so oldest-first alone would leave it outside the batch.
        await db.execute(
            FailureFingerprint.__table__.update()
            .where(FailureFingerprint.issue_number.is_not(None))
            .values(first_seen=later)
        )
        await db.commit()
    await issue_reporting.post_pending(transport=t, now=later)
    assert len(forge.issues) == 1
    assert len(forge.comments) == 1 and forge.comments[0][0] == 1


async def test_capture_is_bounded_and_skips_when_known_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    release = asyncio.Event()

    async def slow() -> None:
        await release.wait()

    monkeypatch.setattr(issue_reporting, "MAX_IN_FLIGHT", 3)
    monkeypatch.setattr(issue_reporting, "dropped", 0)
    for _ in range(10):
        issue_reporting.spawn(slow())
    assert len(issue_reporting._pending) == 3
    assert issue_reporting.dropped == 7
    release.set()
    await issue_reporting.drain()

    # Off, per a fresh cache: nothing is even scheduled.
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(
        issue_reporting, "_cache", (loop.time(), issue_reporting.ReportingConfig(enabled=False))
    )
    issue_reporting.capture(_raise("boom"), kind="request", context="GET /x")
    assert len(issue_reporting._pending) == 0


async def test_failed_post_backs_off_and_is_logged(admin: AsyncClient) -> None:
    forge = FakeForge()
    forge.fail_with = 502
    t = forge.transport()
    await _configure(admin)
    await _fail("boom")
    now = datetime.now(UTC)

    await issue_reporting.post_pending(transport=t, now=now)
    (fp,) = await _fingerprints()
    assert fp.attempts == 1 and fp.next_attempt_at is not None
    assert "HTTP 502" in (fp.last_error or "")
    calls = len(forge.calls)

    await issue_reporting.post_pending(transport=t, now=now + timedelta(seconds=30))
    assert len(forge.calls) == calls  # still backing off

    forge.fail_with = None
    await issue_reporting.post_pending(transport=t, now=now + timedelta(minutes=2))
    assert len(forge.issues) == 1
    assert [(p.action, p.ok) for p in await _posts()] == [("open", False), ("open", True)]

    status = (await admin.get("/api/admin/issue-reporting")).json()
    assert [p["ok"] for p in status["posts"]] == [True, False]
    assert status["pending"] == 0


# ── Capture points ───────────────────────────────────────────────────────────


async def test_unhandled_request_exception_is_captured(admin: AsyncClient) -> None:
    await _configure(admin)

    async def explode(thing_id: str) -> None:
        raise LookupError(f"no {thing_id} for {ADMIN}")

    app.add_api_route("/api/test-explode/{thing_id}", explode, methods=["GET"])
    route = app.router.routes[-1]
    try:
        with pytest.raises(LookupError):
            await admin.get("/api/test-explode/secret-name")
        await issue_reporting.drain()
    finally:
        app.router.routes.remove(route)

    (fp,) = await _fingerprints()
    assert fp.context == "GET /api/test-explode/{thing_id}"
    assert fp.error_type == "LookupError"
    assert ADMIN not in fp.message and ADMIN not in fp.stack


PAGE_TEXT = (
    "Minutes. The quarterly revenue projections remain strictly confidential "
    "until the board has met again in spring."
)


async def _document(client: AsyncClient) -> uuid.UUID:
    """An item, an attachment and a page of text, as a job would see them."""
    me = (await client.get("/api/me")).json()
    slug = f"u-{me['id'].replace('-', '')[:8]}"
    r = await client.post(
        f"/api/spaces/{slug}/items",
        json={"item_type": "document", "data": {"title": "Confidential Board Minutes"}},
    )
    assert r.status_code == 201, r.text
    aid = uuid.uuid4()
    async with session_factory() as db:
        db.add(
            Attachment(
                id=aid,
                item_id=uuid.UUID(r.json()["id"]),
                storage_key=f"k/{aid}",
                filename="minutes final v2.pdf",
                content_type="application/pdf",
            )
        )
        await db.flush()
        db.add(AttachmentPage(attachment_id=aid, page_number=1, text=PAGE_TEXT))
        await db.commit()
    return aid


async def _run_job(aid: uuid.UUID, delivered: int) -> None:
    """One delivery of a `convert` job that fails, through the runner."""

    class Msg:
        data = json.dumps({"attachment_id": str(aid)}).encode()
        metadata = type("M", (), {"num_delivered": delivered})()

        async def ack(self) -> None: ...

        async def nak(self, delay: int = 0) -> None: ...

    async def handler(attachment_id: str) -> None:
        # Unquoted, with spaces: no pattern would catch any of these; only
        # the lookup of the job's own document does.
        async with session_factory() as db:
            a = await db.get(Attachment, uuid.UUID(attachment_id))
            assert a is not None
            item = await db.get(Item, a.item_id)
            page = await db.get(AttachmentPage, (a.id, 1))
            assert item is not None and page is not None
            snippet = page.text[9:75]
            raise RuntimeError(
                f"could not render {a.filename} of {item.data['title']} near {snippet}"
            )

    async def terminal(_: str) -> None: ...

    await worker_main._process("convert", Msg(), handler, terminal)
    await issue_reporting.drain()


def _assert_document_scrubbed(fp: FailureFingerprint) -> None:
    assert (fp.kind, fp.context) == ("job", "convert")
    for leaked in (
        "minutes final",
        "Confidential Board Minutes",
        "revenue projections",
        "strictly confidential",
    ):
        assert leaked not in fp.message and leaked not in fp.stack, leaked
    assert fp.message.startswith("could not render <user:")
    assert "<text:" in fp.message


async def test_job_attempts_are_counted_and_the_given_up_one_queued(
    admin: AsyncClient,
) -> None:
    """SQL backend: the worker writes the queue row itself."""
    await _configure(admin)
    aid = await _document(admin)
    forge = FakeForge()

    await _run_job(aid, delivered=1)
    (fp,) = await _fingerprints()
    assert (fp.failed_attempts, fp.count, fp.unreported) == (1, 0, 0)
    await issue_reporting.post_pending(transport=forge.transport())
    assert forge.calls == []  # a retried attempt alone posts nothing

    await _run_job(aid, delivered=2)
    await _run_job(aid, delivered=worker_main.MAX_DELIVERIES)
    (fp,) = await _fingerprints()
    assert (fp.failed_attempts, fp.count, fp.unreported) == (3, 1, 1)
    _assert_document_scrubbed(fp)

    await issue_reporting.post_pending(transport=forge.transport())
    body = forge.issues[1]["body"]
    assert "failed attempts, retries included: 3" in body
    for leaked in ("minutes final", "Confidential Board", "revenue projections"):
        assert leaked not in body


async def test_http_backend_worker_reports_through_the_api(
    admin: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP backend: no database on the worker; the API queues the row and
    scrubs it against the document it can see."""
    await _configure(admin)
    aid = await _document(admin)
    token = await _mint_worker_token()

    monkeypatch.setenv("SHELF_WORKER_BACKEND", "api")
    monkeypatch.setenv("SHELF_API_BASE_URL", "http://test")
    monkeypatch.setenv("SHELF_WORKER_API_TOKEN", token)
    _db_client.reset_db()
    real_client = httpx.AsyncClient

    def to_app(*_: Any, **kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.ASGITransport(app=app), base_url="http://test")

    monkeypatch.setattr(httpx, "AsyncClient", to_app)
    # The worker must not reach the database itself on this backend.
    monkeypatch.setattr(
        issue_reporting, "record_report", _forbidden_in_worker(issue_reporting.record_report)
    )

    await _run_job(aid, delivered=worker_main.MAX_DELIVERIES)
    (fp,) = await _fingerprints()
    assert (fp.failed_attempts, fp.count, fp.unreported) == (1, 1, 1)
    _assert_document_scrubbed(fp)


def _forbidden_in_worker(real: Any) -> Any:
    """Let record_report run only when called by the API's endpoint."""
    import inspect

    async def guarded(*args: Any, **kwargs: Any) -> Any:
        callers = {f.function for f in inspect.stack()}
        assert "report_failure" in callers, "worker wrote to the DB directly"
        return await real(*args, **kwargs)

    return guarded


async def test_worker_failure_endpoint_needs_a_worker_token(admin: AsyncClient) -> None:
    await _configure(admin)
    body = {
        "fingerprint": "0123456789ab",
        "context": "ocr",
        "error_type": "RuntimeError",
        "message": "x",
        "stack": "",
    }
    # An admin's session is not a worker token.
    r = await admin.post("/api/v1/worker/failures", json=body)
    assert r.status_code in (401, 403)

    token = await _mint_worker_token()
    auth = {"Authorization": f"Bearer {token}"}
    for bad in (
        {**body, "kind": "request"},  # a worker cannot file a request failure
        {**body, "context": "GET /api/items"},
        {**body, "fingerprint": "not-hex"},
        {**body, "message": "x" * 10_000},
    ):
        r = await admin.post("/api/v1/worker/failures", json=bad, headers=auth)
        assert r.status_code == 422, bad
    r = await admin.post("/api/v1/worker/failures", json=body, headers=auth)
    assert r.status_code == 202 and r.json() == {"recorded": True}

    await _configure(admin, enabled=False)
    r = await admin.post(
        "/api/v1/worker/failures", json={**body, "fingerprint": "ffffffffffff"}, headers=auth
    )
    assert r.json() == {"recorded": False}
    assert [f.fingerprint for f in await _fingerprints()] == ["0123456789ab"]


# ── Admin API ────────────────────────────────────────────────────────────────


async def test_admin_status_never_returns_the_token(admin: AsyncClient) -> None:
    r = await admin.get("/api/admin/issue-reporting")
    assert r.status_code == 200
    assert TOKEN not in r.text
    assert r.json()["token_configured"] is True


async def test_forgejo_host_must_be_allowed(admin: AsyncClient) -> None:
    body = {
        "enabled": True,
        "forge": "forgejo",
        "base_url": "https://attacker.example.net",
        "repository": REPO,
    }
    r = await admin.put("/api/admin/issue-reporting", json=body)
    assert r.status_code == 400
    assert "ALLOWED_HOSTS" in r.json()["detail"]
    r = await admin.put(
        "/api/admin/issue-reporting", json={**body, "base_url": "http://forge.example.org"}
    )
    assert r.status_code == 400
    # The test button is held to the same list, so it can't be used to
    # send the token where saving couldn't.
    sent: list[httpx.Request] = []
    issue_reporting.transport_override = httpx.MockTransport(
        lambda req: sent.append(req) or httpx.Response(200, json={})
    )
    r = await admin.post("/api/admin/issue-reporting/test", json=body)
    assert r.status_code == 200
    assert r.json()["ok"] is False
    assert sent == []


async def test_test_button_checks_access_and_posts_nothing(admin: AsyncClient) -> None:
    forge = FakeForge()
    issue_reporting.transport_override = forge.transport()
    body = {"enabled": False, "forge": "github", "base_url": "", "repository": REPO}
    r = await admin.post("/api/admin/issue-reporting/test", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True, r.json()
    assert forge.issues == {} and forge.labels == {} and forge.comments == []
    assert TOKEN not in r.text

    forge.can_write = False
    r = await admin.post("/api/admin/issue-reporting/test", json=body)
    data = r.json()
    assert data["ok"] is False
    assert {c["name"]: c["ok"] for c in data["checks"]} == {
        "read repository": True,
        "write issues": False,
        "manage labels": False,
    }
    status = (await admin.get("/api/admin/issue-reporting")).json()
    assert [p["action"] for p in status["posts"]] == ["test", "test"]


async def test_settings_change_is_admin_only_and_audited(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "someone@example.com")
    r = await client.put(
        "/api/admin/issue-reporting",
        json={"enabled": True, "forge": "github", "repository": REPO},
    )
    assert r.status_code == 403

    monkeypatch.setattr(settings, "admin_emails", [ADMIN])
    await login(client, ADMIN)
    await _configure(client)
    events = (await client.get("/api/admin/audit?action=settings.issue_reporting")).json()
    (event,) = events["events"]
    assert event["details"]["enabled"] == [False, True]


async def test_client_never_puts_token_in_errors() -> None:
    def echo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": f"bad credentials {TOKEN}"})

    async with ForgeClient(
        forge="github", repository=REPO, token=TOKEN, transport=httpx.MockTransport(echo)
    ) as c:
        checks = await c.check()
    assert all(TOKEN not in ch.detail for ch in checks)
