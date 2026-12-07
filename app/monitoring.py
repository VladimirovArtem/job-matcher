from datetime import UTC, datetime, timedelta
from os import getenv
from typing import Literal

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel

from app import himalayas
from app.catalog import StoredVacancy, database_url, distinct_vacancies
from app.refresh import DEFAULT_INTERVAL
from app.trudvsem import FRESH_DAYS, MOSCOW, SOURCE

State = Literal["waiting", "running", "success", "failed", "stale"]
SOURCE_LABELS = {SOURCE: "Работа России", himalayas.SOURCE: "Himalayas"}


class CatalogRun(BaseModel):
    started_at: datetime
    finished_at: datetime | None
    status: Literal["running", "success", "failed"]
    error_code: str | None
    scanned: int
    imported: int
    checked: int
    unavailable: int


class SourceStatus(BaseModel):
    source: str
    label: str
    state: State
    active: int
    last_success: datetime | None
    latest: CatalogRun | None


class CatalogStatus(BaseModel):
    state: State
    active: int
    fresh: int
    last_success: datetime | None
    latest: CatalogRun | None
    searches: int
    empty_searches: int
    searches_with_five: int = 0
    sources: list[SourceStatus]


def state_for(
    latest: CatalogRun | None, now: datetime, interval: int = DEFAULT_INTERVAL
) -> State:
    if latest is None:
        return "waiting"
    if latest.status == "running" and now - latest.started_at > timedelta(minutes=45):
        return "stale"
    if (
        latest.finished_at
        and latest.status == "success"
        and now - latest.finished_at > timedelta(seconds=interval * 1.5)
    ):
        return "stale"
    return latest.status


def read_catalog_status() -> CatalogStatus:
    with psycopg.connect(
        database_url(), connect_timeout=2, row_factory=dict_row
    ) as connection:
        now = datetime.now(UTC)
        today = now.astimezone(MOSCOW).date()
        first_fresh_day = today - timedelta(days=FRESH_DAYS - 1)
        coverage = connection.execute(
            """
            SELECT count(*) AS searches,
                count(*) FILTER (WHERE coalesce(impressions.total, 0) = 0) AS empty_searches,
                count(*) FILTER (WHERE impressions.total >= 5) AS searches_with_five
            FROM search_results AS result
            LEFT JOIN (
                SELECT result_id, count(*) AS total FROM search_impressions GROUP BY result_id
            ) AS impressions USING (result_id)
            """
        ).fetchone()
        rows = connection.execute(
            """
            SELECT DISTINCT ON (source) source, started_at, finished_at, status,
                error_code, scanned, imported, checked, unavailable,
                max(finished_at) FILTER (WHERE status = 'success')
                    OVER (PARTITION BY source) AS last_success
            FROM catalog_sync_runs
            WHERE NOT starts_with(source, 'internship_')
            ORDER BY source, id DESC
            """
        ).fetchall()
        active_rows = connection.execute(
            "SELECT * FROM vacancies WHERE unavailable_at IS NULL"
        ).fetchall()

    active = distinct_vacancies(
        [StoredVacancy.model_validate(row) for row in active_rows]
    )
    by_source = {row["source"]: row for row in rows}
    interval = int(
        getenv("JOB_MATCHER_REFRESH_INTERVAL_SECONDS", str(DEFAULT_INTERVAL))
    )
    sources = []
    for source in dict.fromkeys([*SOURCE_LABELS, *by_source]):
        row = by_source.get(source)
        latest = CatalogRun.model_validate(row) if row else None
        state = (
            state_for(latest, now, interval)
            if source in SOURCE_LABELS
            else (latest.status if latest else "waiting")
        )
        sources.append(
            SourceStatus(
                source=source,
                label=SOURCE_LABELS.get(source, source),
                state=state,
                active=sum(vacancy.source == source for vacancy in active),
                last_success=row["last_success"] if row else None,
                latest=latest,
            )
        )
    primary = sources[0]
    return CatalogStatus(
        state=primary.state,
        latest=primary.latest,
        last_success=primary.last_success,
        active=len(active),
        fresh=sum(first_fresh_day <= row.published_on <= today for row in active),
        sources=sources,
        **coverage,
    )
