"""stop generating the unused tsvector columns

Revision ID: 0031_stop_generating_tsv
Revises: 0030_issue_reporting
Create Date: 2026-12-24

``attachments.tsv``, ``attachment_pages.tsv`` and ``notes.tsv`` are stored
generated columns that no query reads: full-text search is a substring
match on ``attachment_pages.text``, backed by the trigram index from 0020.

They were not harmless. Postgres refuses a tsvector over 1 MB, and a
generated column makes that refusal fail the write of the text itself, so
a document with about 1.1 million characters of distinct words or numbers
could not store its text at all.

This turns them into ordinary columns, which nothing fills any more. They
are NOT dropped here: the previous release names ``tsv`` in the RETURNING
of its inserts, and it still runs while this migration does and until its
pods are replaced. **A later release has to drop them**, once no supported
upgrade starts from a version that names them; DEVELOPERS.md ("Migrations")
keeps the list.

The values already stored stay until then. They are never read; they cost
the disk space they had, and go when the row is deleted or when the column
is dropped and the table rewritten.

The GIN indexes are dropped now. No release queries them, so the previous
one works without, and they are the larger part of the space and cost a
write for every row stored.

Only the catalog changes; no table is rewritten. Every step can be repeated,
so a run that stopped half way is finished by running it again.
"""

from collections.abc import Sequence

from shelf.migration_steps import run_steps

revision: str = "0031_stop_generating_tsv"
down_revision: str | Sequence[str] | None = "0030_issue_reporting"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Table and the text column its tsv is generated from.
_COLUMNS = (
    ("attachments", "text_content"),
    ("attachment_pages", "text"),
    ("notes", "content_text"),
)


def upgrade() -> None:
    steps = []
    for table, _ in _COLUMNS:
        steps += [
            (table, f"DROP INDEX IF EXISTS ix_{table}_tsv"),
            (table, f"ALTER TABLE {table} ALTER COLUMN tsv DROP EXPRESSION IF EXISTS"),
        ]
    run_steps(steps)


def downgrade() -> None:
    """Generate the columns again and rebuild their indexes.

    Going back to the previous release does not need this; it works on the
    upgraded schema. Rewrites all three tables, each locked meanwhile.

    Fails with "string is too long for tsvector" when a stored text is over
    the 1 MB limit. The table with that text is unchanged, those before it
    are done; shorten or remove the text and run it again.
    """
    steps = []
    for table, source in _COLUMNS:
        steps += [
            (
                table,
                f"ALTER TABLE {table} DROP COLUMN IF EXISTS tsv, "
                "ADD COLUMN tsv tsvector GENERATED ALWAYS AS "
                f"(to_tsvector('english', coalesce({source},''))) STORED",
            ),
            (
                table,
                f"CREATE INDEX IF NOT EXISTS ix_{table}_tsv ON {table} USING gin (tsv)",
            ),
        ]
    run_steps(steps)
