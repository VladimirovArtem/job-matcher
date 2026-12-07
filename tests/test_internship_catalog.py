from datetime import UTC, datetime, timedelta
from os import getenv
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import ValidationError

from app import internship_refresh
from app.catalog import MIGRATIONS, database_url
from app.internship_catalog import (
    INTERNSHIP_OPEN_MAX_AGE,
    Internship,
    load_internship_sources,
    load_internships,
    publish_internships,
    record_internship_failure,
)


def internship(checked_at: datetime, **fields) -> Internship:
    return Internship.model_validate(
        {
            "source": "ozon",
            "brand": "ozon_bank",
            "external_id": "123",
            "title": "Стажёр Data Scientist",
            "track": "ml_ds",
            "kind": "vacancy",
            "status": "open",
            "url": "https://career.ozon.ru/vacancy/123/",
            "application_url": "https://career.ozon.ru/vacancy/123/",
            "checked_at": checked_at,
        }
        | fields
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"brand": "yandex"},
        {"application_url": None},
        {"url": "https://ozon.tech/careers/"},
        {"application_url": "https://ozon.tech.example.org/"},
        {"application_url": "https://user@career.ozon.ru/vacancy/123/"},
        {"application_url": "https://career.ozon.ru:444/vacancy/123/"},
        {"url": "https://career.ozon.ru/vacancy/example-234/"},
    ],
)
def test_open_internship_requires_official_identity_and_application(fields):
    with pytest.raises(ValidationError):
        internship(datetime.now(UTC), **fields)


def test_ozon_tech_slug_and_short_path_have_the_same_identity():
    external_id = "12345678-9abc-4def-8123-a123456789ab"
    now = datetime.now(UTC)
    short = internship(
        now, external_id=external_id, url=f"https://ozon.tech/vacancies/{external_id}"
    )
    long = internship(
        now,
        external_id=external_id,
        url=f"https://ozon.tech/vacancies/{external_id}-stazhier-golang/",
    )
    assert short.external_id == long.external_id


@pytest.fixture
def internship_database(monkeypatch):
    dsn = getenv("JOB_MATCHER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("JOB_MATCHER_TEST_DATABASE_URL is not configured")
    schema = f"test_internships_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            scoped = make_conninfo(dsn, options=f"-csearch_path={schema},public")
            monkeypatch.setenv("JOB_MATCHER_DATABASE_URL", scoped)
            with psycopg.connect(scoped) as connection:
                for file in (
                    "001_vacancies.sql",
                    "003_catalog_refresh.sql",
                    "010_internships.sql",
                ):
                    connection.execute((MIGRATIONS / file).read_text(encoding="utf-8"))
            yield
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


def test_partial_or_failed_checks_preserve_the_last_snapshot(internship_database):
    now = datetime.now(UTC)
    first = now - timedelta(hours=4)
    second = first + timedelta(hours=1)
    third = second + timedelta(hours=1)
    fourth = third + timedelta(hours=1)
    older = internship(first)
    newer = internship(
        second,
        external_id="234",
        url="https://career.ozon.ru/vacancy/example-234/",
        application_url="https://career.ozon.ru/vacancy/234/",
        deadline=now - timedelta(minutes=10),
    )
    with psycopg.connect(database_url(), autocommit=True) as connection:
        assert publish_internships(connection, "ozon", [older], first) == 1
        assert (
            publish_internships(
                connection, "ozon", [newer], second, complete=False, method="manual"
            )
            == 1
        )
        rows = {row.external_id: row for row in load_internships()}
        assert rows["123"].status == "open"
        assert rows["234"].status == "closed"
        source = next(
            item for item in load_internship_sources() if item.source == "ozon"
        )
        assert (source.status, source.method, source.complete) == (
            "success",
            "manual",
            False,
        )
        assert source.last_complete_at == first

        record_internship_failure(connection, "ozon", third, error_code="network")
        rows = {row.external_id: row for row in load_internships()}
        assert rows["123"].status == "unverified"
        assert rows["123"].title == older.title
        assert rows["123"].checked_at == first
        assert rows["234"].status == "closed"
        source = next(
            item for item in load_internship_sources() if item.source == "ozon"
        )
        assert (source.status, source.method, source.error_code) == (
            "failed",
            "automatic",
            "network",
        )

        assert publish_internships(connection, "ozon", [], fourth) == 0
        statuses = dict(
            connection.execute("SELECT external_id, status FROM internships")
        )
        assert statuses == {"123": "unverified", "234": "unverified"}
        with pytest.raises(ValueError, match="predates"):
            publish_internships(connection, "ozon", [older], first, complete=False)
        source = next(
            item for item in load_internship_sources() if item.source == "ozon"
        )
        assert (source.status, source.complete, source.last_complete_at) == (
            "success",
            True,
            fourth,
        )


def test_outdated_open_card_requires_reverification(internship_database):
    observed_at = datetime.now(UTC) - INTERNSHIP_OPEN_MAX_AGE - timedelta(hours=1)
    with psycopg.connect(database_url(), autocommit=True) as connection:
        publish_internships(
            connection,
            "ozon",
            [internship(observed_at)],
            observed_at,
            complete=False,
            method="manual",
        )
        assert load_internships()[0].status == "unverified"
        assert connection.execute("SELECT status FROM internships").fetchone() == (
            "open",
        )


def avito_program(checked_at: datetime, external_id: str, **fields) -> Internship:
    return Internship.model_validate(
        internship_refresh.PROGRAMS[external_id]
        | {
            "source": "avito",
            "brand": "avito",
            "external_id": external_id,
            "kind": "program",
            "status": "closed",
            "checked_at": checked_at,
            "url": (
                "https://start.avito.ru/tech"
                if external_id == "tech-backend"
                else "https://start.avito.ru/datascience-internship"
            ),
        }
        | fields
    )


def test_avito_status_refresh_respects_scope_and_expiry(
    internship_database, monkeypatch
):
    observed_at = datetime.now(UTC) - timedelta(hours=4)
    go = avito_program(
        observed_at,
        "tech-backend",
        deadline=observed_at + timedelta(hours=1),
    )
    ml = avito_program(
        observed_at,
        "datascience-internship",
        weekly_hours=30,
        requirements_text="Требования\nPython",
    )
    manual = Internship(
        source="avito",
        brand="avito",
        external_id="individual-1",
        kind="vacancy",
        track="ml_ds",
        title="Стажировка в команде ML",
        url="https://career.avito.com/publications/vacancies/1111/",
        application_url="https://career.avito.com/publications/vacancies/1111/",
        status="open",
        checked_at=observed_at,
    )
    with psycopg.connect(database_url(), autocommit=True) as connection:
        publish_internships(
            connection,
            "avito",
            [go, ml, manual],
            observed_at,
            method="manual",
            complete=False,
        )

    observations = {"tech-backend": "open", "datascience-internship": "open"}
    monkeypatch.setattr(
        internship_refresh.avito_start, "check_program_statuses", lambda: observations
    )
    report, delay = internship_refresh.refresh_once(
        scheduled=False, interval=900, retry=30
    )
    assert (report["status"], report["imported"], delay) == ("success", 1, 900)
    entries = {row.external_id: row for row in load_internships()}
    assert entries[manual.external_id] == manual
    assert entries["tech-backend"] == go
    assert entries["datascience-internship"].status == "open"
    assert entries["datascience-internship"].weekly_hours is None
    assert entries["datascience-internship"].requirements_text is None
    assert entries["datascience-internship"].application_url == ml.url
    source = next(item for item in load_internship_sources() if item.source == "avito")
    assert (source.status, source.method, source.complete) == (
        "success",
        "automatic",
        False,
    )
    report, delay = internship_refresh.refresh_once(
        scheduled=True, interval=900, retry=30
    )
    assert report == {"status": "waiting"} and 0 < delay <= 900


def test_avito_refresh_respects_manual_check_during_fetch(
    internship_database, monkeypatch
):
    def check_after_manual_verification():
        checked_at = datetime.now(UTC)
        row = avito_program(
            checked_at,
            "tech-backend",
            status="open",
            application_url="https://start.avito.ru/tech",
            requirements_text="Требования\nGo",
        )
        with psycopg.connect(database_url(), autocommit=True) as connection:
            publish_internships(
                connection,
                "avito",
                [row],
                checked_at,
                method="manual",
                complete=False,
            )
        return {"tech-backend": "closed", "datascience-internship": "closed"}

    monkeypatch.setattr(
        internship_refresh.avito_start,
        "check_program_statuses",
        check_after_manual_verification,
    )
    report, _ = internship_refresh.refresh_once(scheduled=False)
    assert (report["status"], report["imported"]) == ("success", 1)
    active = next(
        row for row in load_internships() if row.external_id == "tech-backend"
    )
    assert active.status == "open" and active.requirements_text == "Требования\nGo"

    def failed_check():
        raise OSError("network unavailable")

    monkeypatch.setattr(
        internship_refresh.avito_start, "check_program_statuses", failed_check
    )
    report, delay = internship_refresh.refresh_once(scheduled=False, retry=30)
    assert report == {"status": "failed", "error": "network"} and delay == 30
    assert (
        next(row for row in load_internships() if row.external_id == "tech-backend")
        == active
    )
    source = next(item for item in load_internship_sources() if item.source == "avito")
    assert (source.status, source.method, source.complete) == (
        "failed",
        "automatic",
        False,
    )


def test_avito_refresh_does_not_duplicate_a_running_worker(
    internship_database, monkeypatch
):
    monkeypatch.setattr(
        internship_refresh.avito_start,
        "check_program_statuses",
        lambda: pytest.fail("another Avito worker already holds the scope"),
    )
    with psycopg.connect(database_url(), autocommit=True) as connection:
        connection.execute(
            "SELECT pg_advisory_lock(%s)", (internship_refresh.WATCH_LOCK,)
        )
        report, delay = internship_refresh.refresh_once(scheduled=False, retry=123)
        assert report == {"status": "running"} and delay == 123
