from argparse import ArgumentParser
from datetime import UTC, datetime, timedelta
from json import dumps
from os import getenv
from time import sleep

import psycopg
from pydantic import ValidationError

from app import himalayas, trudvsem
from app.catalog import (
    CatalogSnapshot,
    CatalogUnavailable,
    apply_snapshot,
    database_url,
)
from app.semantic import MODEL_CACHE_ENV, build_index

TRUDVSEM_WINDOW_DAYS = 180
HIMALAYAS_WINDOW_DAYS = 90
MAX_DETAIL_CHECKS = 30
REFRESH_LOCK = 0x4A4D0003
SOURCE_LOCKS = {trudvsem.SOURCE: REFRESH_LOCK, himalayas.SOURCE: REFRESH_LOCK + 1}
DETAIL_CHECKS = {
    trudvsem.SOURCE: trudvsem.is_available,
    himalayas.SOURCE: himalayas.is_available,
}
DEFAULT_INTERVAL = 24 * 60 * 60
DEFAULT_RETRY = 60 * 60

ERROR_LABELS = {
    "incomplete": "Источник вернул неполную выдачу",
    "network": "Источник недоступен",
    "invalid_response": "Источник вернул неожиданный ответ",
    "database": "Не удалось записать обновление",
    "interrupted": "Предыдущий запуск был прерван",
}


class RefreshFailed(RuntimeError):
    pass


def collect_snapshot(as_of: datetime) -> tuple[CatalogSnapshot, int]:
    report, vacancies = trudvsem.audit(
        as_of.astimezone(trudvsem.MOSCOW).date(),
        TRUDVSEM_WINDOW_DAYS,
        check_recent_updates=True,
    )
    if any(query["may_be_incomplete"] for query in report["queries"].values()):
        raise RefreshFailed("incomplete")
    snapshot = CatalogSnapshot(
        source=trudvsem.SOURCE,
        source_home="https://trudvsem.ru/",
        as_of=report["as_of"],
        first_day_included=report["first_day_included"],
        vacancies=vacancies,
    )
    return snapshot, report["distinct_rows_read"]


def check_missing(
    connection: psycopg.Connection, snapshot: CatalogSnapshot
) -> tuple[list[str], list[str]]:
    candidates = connection.execute(
        """
        SELECT external_id, url FROM vacancies
        WHERE source = %s AND unavailable_at IS NULL
          AND NOT (external_id = ANY(%s::text[]))
        ORDER BY last_seen_at NULLS FIRST, external_id LIMIT %s
        """,
        (
            snapshot.source,
            [row.external_id for row in snapshot.vacancies],
            MAX_DETAIL_CHECKS,
        ),
    ).fetchall()
    still_listed = []
    missing = []
    for external_id, url in candidates:
        destination = (
            still_listed
            if DETAIL_CHECKS[snapshot.source](url, external_id)
            else missing
        )
        destination.append(external_id)
    return still_listed, missing


def publish(
    connection: psycopg.Connection,
    run_id: int,
    started_at: datetime,
    snapshot: CatalogSnapshot,
    scanned: int,
    still_listed: list[str],
    missing: list[str],
) -> dict:
    verified_at = datetime.now(UTC)
    with connection.transaction():
        imported = apply_snapshot(connection, snapshot, verified_at=verified_at)
        if still_listed:
            connection.execute(
                """
                UPDATE vacancies SET last_seen_at = %s
                WHERE source = %s AND external_id = ANY(%s::text[])
                  AND unavailable_at IS NULL AND snapshot_on <= %s
                  AND (last_seen_at IS NULL OR last_seen_at <= %s)
                """,
                (
                    verified_at,
                    snapshot.source,
                    still_listed,
                    snapshot.as_of,
                    started_at,
                ),
            )
        unavailable = 0
        if missing:
            unavailable = connection.execute(
                """
                UPDATE vacancies SET unavailable_at = %s
                WHERE source = %s AND external_id = ANY(%s::text[])
                  AND unavailable_at IS NULL AND snapshot_on <= %s
                  AND (last_seen_at IS NULL OR last_seen_at <= %s)
                """,
                (verified_at, snapshot.source, missing, snapshot.as_of, started_at),
            ).rowcount
        checked = len(still_listed) + len(missing)
        connection.execute(
            """
            UPDATE catalog_sync_runs SET status = 'success', finished_at = clock_timestamp(),
                scanned = %s, imported = %s, checked = %s, unavailable = %s
            WHERE id = %s
            """,
            (scanned, imported, checked, unavailable, run_id),
        )
    return {
        "source": snapshot.source,
        "status": "success",
        "run_id": run_id,
        "scanned": scanned,
        "imported": imported,
        "checked": checked,
        "unavailable": unavailable,
    }


def refresh_once(
    *, source: str = trudvsem.SOURCE, scheduled: bool, interval: int, retry: int
) -> tuple[dict, float]:
    with psycopg.connect(
        database_url(), autocommit=True, connect_timeout=5
    ) as connection:
        locked = connection.execute(
            "SELECT pg_try_advisory_lock(%s)", (SOURCE_LOCKS[source],)
        ).fetchone()[0]
        if not locked:
            return {"status": "running"}, min(retry, 300)

        connection.execute(
            """
            UPDATE catalog_sync_runs SET status = 'failed', error_code = 'interrupted',
                finished_at = clock_timestamp()
            WHERE source = %s AND status = 'running'
            """,
            (source,),
        )
        if scheduled:
            last = connection.execute(
                """
                SELECT status, finished_at FROM catalog_sync_runs
                WHERE source = %s ORDER BY id DESC LIMIT 1
                """,
                (source,),
            ).fetchone()
            if last:
                seconds = interval if last[0] == "success" else retry
                due = last[1] + timedelta(seconds=seconds)
                delay = (due - datetime.now(UTC)).total_seconds()
                if delay > 0:
                    return {"status": "waiting"}, delay

        run_id, started_at = connection.execute(
            """
            INSERT INTO catalog_sync_runs (source, status) VALUES (%s, 'running')
            RETURNING id, started_at
            """,
            (source,),
        ).fetchone()
        try:
            if source == trudvsem.SOURCE:
                snapshot, scanned = collect_snapshot(started_at)
            else:
                snapshot, scanned = himalayas.collect_snapshot(
                    started_at, HIMALAYAS_WINDOW_DAYS
                )
            still_listed, missing = check_missing(connection, snapshot)
            outcome = publish(
                connection, run_id, started_at, snapshot, scanned, still_listed, missing
            )
        except RefreshFailed as error:
            code = str(error)
        except OSError:
            code = "network"
        except (ValidationError, ValueError, KeyError, TypeError, AttributeError):
            code = "invalid_response"
        except psycopg.Error:
            code = "database"
        else:
            return outcome, interval

        connection.execute(
            """
            UPDATE catalog_sync_runs SET status = 'failed', error_code = %s,
                finished_at = clock_timestamp()
            WHERE id = %s
            """,
            (code, run_id),
        )
        return {
            "source": source,
            "status": "failed",
            "run_id": run_id,
            "error": code,
        }, retry


def main() -> int:
    parser = ArgumentParser(
        description="Refresh vacancies from the configured public APIs."
    )
    parser.add_argument(
        "--watch", action="store_true", help="Run at the configured interval"
    )
    parser.add_argument(
        "--source", choices=SOURCE_LOCKS, help="Only refresh this source"
    )
    args = parser.parse_args()
    try:
        interval = int(
            getenv("JOB_MATCHER_REFRESH_INTERVAL_SECONDS", str(DEFAULT_INTERVAL))
        )
        retry = int(getenv("JOB_MATCHER_REFRESH_RETRY_SECONDS", str(DEFAULT_RETRY)))
        if min(interval, retry) < 1:
            raise ValueError
    except ValueError:
        parser.error("refresh interval and retry must be integers greater than zero")

    model_cache = getenv(MODEL_CACHE_ENV) if args.watch else None
    index_pending = bool(model_cache)
    sources = (args.source,) if args.source else tuple(SOURCE_LOCKS)
    while True:
        outcomes = []
        delays = []
        for source in sources:
            try:
                outcome, delay = refresh_once(
                    source=source, scheduled=args.watch, interval=interval, retry=retry
                )
            except (CatalogUnavailable, psycopg.Error):
                outcome, delay = {"status": "failed", "error": "database"}, retry
            outcomes.append(outcome["status"])
            delays.append(delay)
            if outcome["status"] != "waiting":
                print(
                    dumps({"source": source} | outcome, ensure_ascii=False), flush=True
                )
        delay = min(delays)
        if not args.watch:
            return int("failed" in outcomes)
        if model_cache and (index_pending or "success" in outcomes):
            try:
                count = build_index(model_cache)
            except (
                psycopg.Error,
                OSError,
                RuntimeError,
                ValueError,
                ImportError,
            ) as error:
                print(
                    dumps(
                        {
                            "event": "semantic_index_failed",
                            "error": type(error).__name__,
                        }
                    ),
                    flush=True,
                )
                index_pending = True
                delay = min(delay, retry)
            else:
                print(
                    dumps({"event": "semantic_index_updated", "indexed": count}),
                    flush=True,
                )
                index_pending = False
        sleep(delay)


if __name__ == "__main__":
    raise SystemExit(main())
