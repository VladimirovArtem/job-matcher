from argparse import ArgumentParser
from csv import DictReader
from datetime import UTC, date, datetime
from json import dumps
from pathlib import Path
from sys import stdin
from typing import TextIO

import psycopg
from pydantic import ValidationError

from app.catalog import (
    CatalogSnapshot,
    CatalogUnavailable,
    Vacancy,
    apply_snapshot,
    database_url,
)
from app.job_text import description_lines
from app.refresh import SOURCE_LOCKS
from app.skills import SKILL_LABELS, mentioned_skills
from app.trudvsem import MOSCOW

REQUIRED_COLUMNS = {
    "source",
    "external_id",
    "title",
    "role",
    "published_on",
    "url",
    "status",
}


def read_feed(
    stream: TextIO, source: str, source_home: str, as_of: date
) -> tuple[CatalogSnapshot, list[str]]:
    if source in SOURCE_LOCKS:
        raise ValueError("public feeds use their own updater")
    reader = DictReader(stream)
    columns = reader.fieldnames or []
    if not REQUIRED_COLUMNS <= set(columns) or len(columns) != len(set(columns)):
        raise ValueError("invalid partner CSV header")
    entries = []
    closed = []
    seen = set()
    for row in reader:
        if None in row or row["source"] != source:
            raise ValueError(
                f"CSV row {reader.line_num} has an unexpected source or column"
            )
        key = (row["external_id"] or "").strip()
        if not key or len(key) > 200 or key in seen:
            raise ValueError(
                f"CSV row {reader.line_num} has an invalid or duplicate ID"
            )
        seen.add(key)
        if row["status"] == "closed":
            closed.append(key)
            continue
        if row["status"] != "active":
            raise ValueError(f"CSV row {reader.line_num} must be active or closed")
        requirements = description_lines(row.get("requirements_text") or "")
        if requirements:
            requirements = description_lines(f"Требования\n{requirements}")
        skills = {
            value.strip() for value in (row.get("mentioned_skills") or "").split("|")
        }
        skills.discard("")
        if skills - SKILL_LABELS.keys():
            raise ValueError(f"CSV row {reader.line_num} has an unknown skill ID")
        entries.append(
            Vacancy(
                external_id=key,
                title=row["title"],
                employer=row.get("employer") or None,
                role=row["role"],
                region=row.get("region") or None,
                published_on=row["published_on"],
                url=row["url"],
                grade=row.get("grade") or None,
                work_mode=row.get("work_mode") or None,
                salary_min=row.get("salary_min") or None,
                salary_max=row.get("salary_max") or None,
                currency=row.get("currency") or None,
                has_requirements_text=bool(requirements),
                requirements_text=requirements or None,
                mentioned_skills=sorted(skills | set(mentioned_skills(requirements))),
            )
        )
    return CatalogSnapshot(
        source=source,
        source_home=source_home,
        as_of=as_of,
        first_day_included=min((row.published_on for row in entries), default=as_of),
        vacancies=entries,
    ), closed


def publish_feed(
    snapshot: CatalogSnapshot, closed: list[str], *, complete: bool
) -> dict:
    with psycopg.connect(database_url(), connect_timeout=3) as connection:
        connection.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            (0x4A4D0005, snapshot.source),
        )
        started = datetime.now(UTC)
        imported = apply_snapshot(connection, snapshot, verified_at=started)
        retired = connection.execute(
            """
            UPDATE vacancies SET unavailable_at = %s, snapshot_on = %s
            WHERE source = %s AND unavailable_at IS NULL AND snapshot_on <= %s
              AND (external_id = ANY(%s::text[])
                   OR (%s AND NOT external_id = ANY(%s::text[])))
            """,
            (
                started,
                snapshot.as_of,
                snapshot.source,
                snapshot.as_of,
                closed,
                complete,
                [row.external_id for row in snapshot.vacancies],
            ),
        ).rowcount
        scanned = len(snapshot.vacancies) + len(closed)
        connection.execute(
            """
            INSERT INTO catalog_sync_runs
                (source, status, started_at, finished_at, scanned, imported, unavailable)
            VALUES (%s, 'success', %s, clock_timestamp(), %s, %s, %s)
            """,
            (snapshot.source, started, scanned, imported, retired),
        )
    return {
        "source": snapshot.source,
        "scanned": scanned,
        "imported": imported,
        "unavailable": retired,
    }


def main() -> None:
    parser = ArgumentParser(
        description="Import vacancies from an authorized publisher's CSV."
    )
    parser.add_argument("file", help="CSV file or '-' for standard input")
    parser.add_argument("--source", required=True, help="Publisher's unique source ID")
    parser.add_argument("--source-home", required=True)
    parser.add_argument(
        "--as-of", type=date.fromisoformat, default=datetime.now(MOSCOW).date()
    )
    parser.add_argument(
        "--complete",
        action="store_true",
        help="Unlist active IDs absent from this full feed",
    )
    args = parser.parse_args()
    try:
        if args.file == "-":
            snapshot, closed = read_feed(
                stdin, args.source, args.source_home, args.as_of
            )
        else:
            with Path(args.file).open(encoding="utf-8-sig", newline="") as stream:
                snapshot, closed = read_feed(
                    stream, args.source, args.source_home, args.as_of
                )
        report = publish_feed(snapshot, closed, complete=args.complete)
    except ValidationError as error:
        parser.exit(1, f"Partner feed rejected: {error.error_count()} invalid fields\n")
    except (ValueError, OSError, CatalogUnavailable, psycopg.Error) as error:
        parser.exit(1, f"Partner feed failed: {error}\n")
    print(dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
