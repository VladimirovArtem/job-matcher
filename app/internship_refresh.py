from argparse import ArgumentParser
from datetime import UTC, datetime, timedelta
from json import dumps
from os import getenv
from time import sleep

import psycopg
from psycopg.rows import dict_row

from app import avito_start
from app.catalog import CatalogUnavailable, database_url
from app.internship_catalog import (
    INTERNSHIP_OPEN_MAX_AGE,
    RUN_PREFIX,
    SOURCES,
    Internship,
    InternshipStatus,
    publish_internships,
    record_internship_failure,
)
from app.refresh import DEFAULT_INTERVAL, DEFAULT_RETRY

SOURCE = "avito"
RUN_SOURCE = f"{RUN_PREFIX}{SOURCE}"
WATCH_LOCK = 0x4A4D0014
PROGRAMS = {
    "tech-backend": {
        "title": "Стажировка для разработчиков · бэкенд с Go",
        "track": "go_backend",
    },
    "datascience-internship": {
        "title": "Стажировка Data Science",
        "track": "ml_ds",
    },
}


def publish_program_statuses(
    connection: psycopg.Connection,
    observations: dict[str, InternshipStatus],
    checked_at: datetime,
) -> int | None:
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (SOURCES[SOURCE].lock,))
        later_complete_check = connection.execute(
            """
            SELECT 1 FROM catalog_sync_runs
            WHERE source = %s AND status = 'success' AND verification_complete
              AND started_at > %s
            LIMIT 1
            """,
            (RUN_SOURCE, checked_at),
        ).fetchone()
        if later_complete_check:
            return None

        with connection.cursor(row_factory=dict_row) as cursor:
            stored = cursor.execute(
                "SELECT * FROM internships WHERE source = %s", (SOURCE,)
            ).fetchall()
        previous = {
            row["external_id"]: Internship.model_validate(row) for row in stored
        }
        source_paths = {
            (row.url.host, (row.url.path or "").rstrip("/")): row.external_id
            for row in previous.values()
        }
        updates = []
        latest = datetime.now(UTC)
        for program_id, status in observations.items():
            url = f"{avito_start.ORIGIN}{avito_start.PROGRAMS[program_id]}"
            row = Internship(
                **PROGRAMS[program_id],
                source=SOURCE,
                external_id=program_id,
                brand=SOURCE,
                kind="program",
                status=status,
                url=url,
                application_url=url if status == "open" else None,
                checked_at=checked_at,
            )
            path = row.url.host, (row.url.path or "").rstrip("/")
            if source_paths.get(path, program_id) != program_id:
                continue
            old = previous.get(program_id)
            if old:
                if (
                    old.checked_at >= checked_at
                    or old.kind != row.kind
                    or old.track != row.track
                    or old.url.host != path[0]
                    or (old.url.path or "").rstrip("/") != path[1]
                ):
                    continue
                if old.deadline and old.deadline <= latest and status == "open":
                    continue
                same_open_cohort = (
                    old.status == "open"
                    and checked_at - old.checked_at <= INTERNSHIP_OPEN_MAX_AGE
                )
                if status != "open" or same_open_cohort:
                    row = old.model_copy(
                        update={
                            "checked_at": checked_at,
                            "status": status,
                            "application_url": row.application_url,
                        }
                    )
            updates.append(row)
        return publish_internships(
            connection,
            SOURCE,
            updates,
            checked_at,
            complete=False,
            method="automatic",
        )


def refresh_once(
    *, scheduled: bool, interval: int = DEFAULT_INTERVAL, retry: int = DEFAULT_RETRY
) -> tuple[dict, float]:
    with psycopg.connect(
        database_url(), autocommit=True, connect_timeout=5
    ) as connection:
        locked = connection.execute(
            "SELECT pg_try_advisory_lock(%s)", (WATCH_LOCK,)
        ).fetchone()[0]
        if not locked:
            return {"status": "running"}, min(retry, 300)
        if scheduled:
            last = connection.execute(
                """
                SELECT status, finished_at FROM catalog_sync_runs
                WHERE source = %s AND verification_method = 'automatic'
                  AND NOT verification_complete
                ORDER BY id DESC LIMIT 1
                """,
                (RUN_SOURCE,),
            ).fetchone()
            if last:
                seconds = interval if last[0] == "success" else retry
                due = last[1] + timedelta(seconds=seconds)
                delay = (due - datetime.now(UTC)).total_seconds()
                if delay > 0:
                    return {"status": "waiting"}, delay

        checked_at = datetime.now(UTC)
        try:
            observations = avito_start.check_program_statuses()
            if set(observations) != set(PROGRAMS) or any(
                status not in {"open", "closed", "unverified"}
                for status in observations.values()
            ):
                raise ValueError("unexpected Avito Start observations")
        except OSError:
            code = "network"
        except (ValueError, KeyError, TypeError):
            code = "invalid_response"
        else:
            imported = publish_program_statuses(connection, observations, checked_at)
            if imported is None:
                return {"status": "superseded"}, interval
            return {
                "status": "success",
                "observations": observations,
                "imported": imported,
            }, interval

        record_internship_failure(
            connection, SOURCE, checked_at, error_code=code, complete=False
        )
        return {"status": "failed", "error": code}, retry


def main() -> int:
    parser = ArgumentParser(
        description="Проверить два публичных трека стажировок Авито Старта."
    )
    parser.add_argument("--watch", action="store_true", help="Повторять проверку.")
    args = parser.parse_args()
    try:
        interval = int(
            getenv("JOB_MATCHER_REFRESH_INTERVAL_SECONDS", str(DEFAULT_INTERVAL))
        )
        retry = int(getenv("JOB_MATCHER_REFRESH_RETRY_SECONDS", str(DEFAULT_RETRY)))
        if min(interval, retry) < 1:
            raise ValueError
    except ValueError:
        parser.error("Интервалы проверки должны быть целыми положительными числами.")

    while True:
        try:
            outcome, delay = refresh_once(
                scheduled=args.watch, interval=interval, retry=retry
            )
        except (CatalogUnavailable, psycopg.Error):
            outcome, delay = {"status": "failed", "error": "database"}, retry
        if outcome["status"] != "waiting":
            print(dumps({"source": SOURCE} | outcome, ensure_ascii=False), flush=True)
        if not args.watch:
            return int(outcome["status"] == "failed")
        sleep(delay)


if __name__ == "__main__":
    raise SystemExit(main())
