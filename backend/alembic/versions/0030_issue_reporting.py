"""issue reporting: settings, failure fingerprints, post log

Revision ID: 0030_issue_reporting
Revises: 0029_attachment_convert
Create Date: 2026-12-18

Failures (unhandled request exceptions, given-up worker jobs) can be
posted to a GitHub or Forgejo tracker, switched on in the admin panel.
``issue_report_settings`` holds what the panel sets (never the token);
``failure_fingerprints`` is one row per root cause and doubles as the
outbound queue; ``issue_report_posts`` records each post's outcome.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030_issue_reporting"
down_revision: str | Sequence[str] | None = "0029_attachment_convert"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "issue_report_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "enabled", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("forge", sa.String(), nullable=False, server_default="github"),
        sa.Column("base_url", sa.String(), nullable=False, server_default=""),
        sa.Column("repository", sa.String(), nullable=False, server_default=""),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "failure_fingerprints",
        sa.Column("fingerprint", sa.String(), primary_key=True),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("context", sa.String(), nullable=False),
        sa.Column("error_type", sa.String(), nullable=False),
        sa.Column("message", sa.Text(), nullable=False, server_default=""),
        sa.Column("stack", sa.Text(), nullable=False, server_default=""),
        sa.Column("version", sa.String(), nullable=False, server_default=""),
        sa.Column("count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("unreported", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "first_seen",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "last_seen",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("issue_number", sa.Integer(), nullable=True),
        sa.Column("issue_url", sa.String(), nullable=True),
        sa.Column("last_posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_failure_fingerprints_pending",
        "failure_fingerprints",
        ["unreported", "next_attempt_at"],
    )
    op.create_table(
        "issue_report_posts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=True),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("ok", sa.Boolean(), nullable=False),
        sa.Column("issue_url", sa.String(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_issue_report_posts_created", "issue_report_posts", ["created_at"]
    )
    op.create_index(
        "ix_issue_report_posts_action_created",
        "issue_report_posts",
        ["action", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_issue_report_posts_action_created", "issue_report_posts")
    op.drop_index("ix_issue_report_posts_created", "issue_report_posts")
    op.drop_table("issue_report_posts")
    op.drop_index("ix_failure_fingerprints_pending", "failure_fingerprints")
    op.drop_table("failure_fingerprints")
    op.drop_table("issue_report_settings")
