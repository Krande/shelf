"""Report stored files that no database row names. Changes nothing.

pixi run storage-report
pixi run storage-report --keys
pixi run storage-report --verify --json

Needs the API's own environment: SHELF_DATABASE_URL and SHELF_S3_*. See
``services/storage_report.py`` for how an object is judged, and
"Storage report" in DEVELOPERS.md for what the groups mean.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import timedelta

from ..db import engine
from ..services import storage_report


def _hours(value: str) -> timedelta:
    try:
        return timedelta(hours=float(value))
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"not a number of hours: {value!r}") from None


async def run(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="shelf-storage-report",
        description="Report stored files that no database row names. Changes nothing.",
    )
    p.add_argument(
        "--min-age-hours",
        type=_hours,
        default=storage_report.DEFAULT_MIN_AGE,
        metavar="HOURS",
        help="Leave out younger objects: a row may still be coming. Default 24, at least 1.",
    )
    p.add_argument(
        "--verify",
        action="store_true",
        help="Where ETags prove nothing about a second copy, download both files to compare.",
    )
    p.add_argument("--keys", action="store_true", help="List the keys no row names, too.")
    p.add_argument("--json", action="store_true", help="Print the report as JSON.")
    args = p.parse_args(argv)
    try:
        report = await storage_report.build_report(min_age=args.min_age_hours, verify=args.verify)
    except storage_report.NoReportError as e:
        sys.stderr.write(f"No report: {e}\n")
        return 1
    finally:
        await engine.dispose()
    show = storage_report.as_json if args.json else storage_report.as_text
    print(show(report, keys=args.keys))
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run()))


if __name__ == "__main__":
    main()
