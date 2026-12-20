"""Failure reporting to an issue tracker: its settings, its queue, its log.

Three tables, all written by `services/issue_reporting.py`:

* `issue_report_settings` — one row. What the admin panel configures:
  on/off, which forge, where, which repository. Never the token, which
  comes from the environment only.
* `failure_fingerprints` — one row per root cause. A failure upserts its
  row (bumping the counts); the background poster turns rows with
  unreported occurrences into an issue, a comment or a reopen. It is the
  queue: a pod that dies with posts pending leaves them here for the
  next one.
* `issue_report_posts` — what each attempt to post did, for the panel.
"""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import UUIDPK, Base, utcnow

# The single settings row's primary key. A fixed value rather than "the
# first row" so concurrent first saves upsert one row instead of racing
# to insert two.
SETTINGS_ROW_ID = 1


class IssueReportSettings(Base):
    __tablename__ = "issue_report_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # "github" | "forgejo"
    forge: Mapped[str] = mapped_column(String, nullable=False, default="github")
    # Forgejo only: the instance's origin, e.g. https://git.example.com.
    base_url: Mapped[str] = mapped_column(String, nullable=False, default="")
    # owner/name
    repository: Mapped[str] = mapped_column(String, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )


class FailureFingerprint(Base):
    __tablename__ = "failure_fingerprints"

    fingerprint: Mapped[str] = mapped_column(String, primary_key=True)
    # "request" | "job"
    kind: Mapped[str] = mapped_column(String, nullable=False)
    # Route template (`GET /api/items/{item_id}`) or job kind (`ocr`).
    context: Mapped[str] = mapped_column(String, nullable=False)
    error_type: Mapped[str] = mapped_column(String, nullable=False)
    # Already scrubbed: nothing that reaches these columns may hold a
    # secret or user content, since they go to the tracker as they are.
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    stack: Mapped[str] = mapped_column(Text, nullable=False, default="")
    version: Mapped[str] = mapped_column(String, nullable=False, default="")

    # Occurrences that count as a failure: unhandled request exceptions,
    # and jobs given up after their last retry.
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Every failed attempt, retries that later succeeded included. Only
    # informative: a retried attempt alone never posts anything.
    failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Occurrences since the last successful post. > 0 means "something to
    # send"; the poster zeroes it when the post lands.
    unreported: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    first_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    last_seen: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    issue_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    issue_url: Mapped[str | None] = mapped_column(String, nullable=True)
    last_posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Backoff after a failed post: not retried before this.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (Index("ix_failure_fingerprints_pending", "unreported", "next_attempt_at"),)


class IssueReportPost(UUIDPK, Base):
    __tablename__ = "issue_report_posts"

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    fingerprint: Mapped[str | None] = mapped_column(String, nullable=True)
    # "open" | "comment" | "reopen" | "test"
    action: Mapped[str] = mapped_column(String, nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    issue_url: Mapped[str | None] = mapped_column(String, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_issue_report_posts_created", "created_at"),
        Index("ix_issue_report_posts_action_created", "action", "created_at"),
    )
