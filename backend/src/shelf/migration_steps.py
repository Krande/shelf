"""Change busy tables from a migration without stalling the application.

``ALTER TABLE`` needs a table to itself. While it waits for a transaction
that is using the table, every later query on that table queues behind it;
and a migration that waits for one table while it holds another can
deadlock with a transaction that uses both.

``run_steps`` avoids both. Each statement runs in a transaction of its own,
so a lock is never held while another is waited for, and it waits at most
``LOCK_TIMEOUT_SECONDS`` before it lets the queue behind it go, pauses and
tries again.
"""

import logging
import time
from collections.abc import Sequence

from alembic import op
from sqlalchemy.exc import DBAPIError

log = logging.getLogger("alembic.shelf.steps")

# The longest one attempt makes other queries on the table wait. Must stay
# above Postgres' deadlock_timeout (1 s by default): only after that does a
# waiting statement make autovacuum let go of the table.
LOCK_TIMEOUT_SECONDS = 3.0
# Between attempts, for the queries that queued up to get through.
PAUSE_SECONDS = 2.0
# How long one call goes on trying, over all its steps. The chart runs
# migrations in a hook Job that is started up to four times (backoffLimit
# 3), after pauses of 10, 20 and 40 s: 4 x 45 s + 70 s = 250 s, inside
# Helm's default timeout of 5 minutes.
TOTAL_SECONDS = 45.0

_LOCK_NOT_AVAILABLE = "55P03"


class TableBusyError(RuntimeError):
    """A table stayed in use for as long as the migration may try."""


def run_steps(steps: Sequence[tuple[str, str]]) -> None:
    """Run ``(table, statement)`` steps, each in its own transaction.

    A statement must only lock the table it is listed with, and must cope
    with having been run before (``IF EXISTS``): steps that are done stay
    done when a later one fails, and the next run starts from the first.
    Whatever the migration did before this call is committed by it, so
    make this the only thing a migration does. Raises ``TableBusyError``
    after ``TOTAL_SECONDS``.
    """
    context = op.get_context()
    deadline = time.monotonic() + TOTAL_SECONDS
    with context.autocommit_block():
        op.execute(f"SET lock_timeout = '{int(LOCK_TIMEOUT_SECONDS * 1000)}ms'")
        try:
            for table, statement in steps:
                if context.as_sql:
                    op.execute(statement)
                else:
                    _run_step(table, statement, deadline)
        finally:
            op.execute("RESET lock_timeout")


def _run_step(table: str, statement: str, deadline: float) -> None:
    attempt = 0
    while True:
        attempt += 1
        try:
            op.get_bind().exec_driver_sql(statement)
            return
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
                raise
        if time.monotonic() + PAUSE_SECONDS + LOCK_TIMEOUT_SECONDS > deadline:
            raise TableBusyError(
                f"Table {table!r} was busy: other transactions kept it in use "
                f"through {attempt} attempts of {LOCK_TIMEOUT_SECONDS:g} s. The "
                "migration has let go of everything and the application keeps "
                "working. It is safe to run it again ('alembic upgrade head'), "
                "best when no large document is being processed; pg_stat_activity "
                "shows the transactions that are open"
            )
        log.info(
            "table %s is busy (attempt %d); trying again in %g s",
            table,
            attempt,
            PAUSE_SECONDS,
        )
        time.sleep(PAUSE_SECONDS)
