from argparse import ArgumentParser
from datetime import UTC, date, datetime, time
from os import getenv
from pathlib import Path
from sys import stdin
from typing import Annotated, Literal
from unicodedata import normalize
from urllib.parse import parse_qsl, urlencode, urlsplit

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, Field, HttpUrl, ValidationError, model_validator

DATABASE_URL_ENV = "JOB_MATCHER_DATABASE_URL"
Role = Literal["data_analyst", "bi_analyst", "product_analyst"]
Grade = Literal["junior", "middle"]
WorkMode = Literal["remote", "hybrid", "on_site"]
Amount = Annotated[int, Field(ge=0, le=2_147_483_647)]

MIGRATIONS = Path(__file__).parent / "migrations"
UPSERT = """
    INSERT INTO vacancies (
        source, external_id, title, role, region, published_on, url, grade,
        work_mode, salary_min, salary_max, currency, has_requirements_text,
        mentioned_skills, snapshot_on, last_seen_at,
        employer, requirements_text, application_url, source_home
    ) VALUES (
        %(source)s, %(external_id)s, %(title)s, %(role)s, %(region)s,
        %(published_on)s, %(url)s, %(grade)s, %(work_mode)s, %(salary_min)s,
        %(salary_max)s, %(currency)s, %(has_requirements_text)s,
        %(mentioned_skills)s, %(snapshot_on)s, %(last_seen_at)s,
        %(employer)s, %(requirements_text)s, %(application_url)s, %(source_home)s
    )
    ON CONFLICT (source, external_id) DO UPDATE SET
        title = EXCLUDED.title, role = EXCLUDED.role, region = EXCLUDED.region,
        published_on = EXCLUDED.published_on, url = EXCLUDED.url,
        grade = EXCLUDED.grade, work_mode = EXCLUDED.work_mode,
        salary_min = EXCLUDED.salary_min, salary_max = EXCLUDED.salary_max,
        currency = EXCLUDED.currency, has_requirements_text = EXCLUDED.has_requirements_text,
        mentioned_skills = EXCLUDED.mentioned_skills, snapshot_on = EXCLUDED.snapshot_on,
        employer = EXCLUDED.employer, requirements_text = EXCLUDED.requirements_text,
        application_url = EXCLUDED.application_url, source_home = EXCLUDED.source_home,
        last_seen_at = EXCLUDED.last_seen_at,
        unavailable_at = CASE
            WHEN %(verified)s AND vacancies.unavailable_at <= EXCLUDED.last_seen_at THEN NULL
            ELSE vacancies.unavailable_at
        END
    WHERE vacancies.snapshot_on <= EXCLUDED.snapshot_on
      AND (vacancies.last_seen_at IS NULL OR vacancies.last_seen_at <= EXCLUDED.last_seen_at)
"""


class CatalogUnavailable(RuntimeError):
    pass


class Vacancy(BaseModel):
    external_id: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1)
    role: Role
    region: str | None
    published_on: date
    url: HttpUrl
    grade: Grade | None
    work_mode: WorkMode | None
    salary_min: Amount | None
    salary_max: Amount | None
    currency: str | None
    has_requirements_text: bool
    mentioned_skills: list[str]
    employer: str | None = Field(default=None, max_length=300)
    requirements_text: str | None = Field(default=None, max_length=20_000, exclude=True)
    application_url: HttpUrl | None = Field(default=None, exclude=True)


class StoredVacancy(Vacancy):
    source: str
    snapshot_on: date
    unavailable_at: datetime | None = None
    source_home: HttpUrl | None = None


class CatalogSnapshot(BaseModel):
    source: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,59}$")
    source_home: HttpUrl
    as_of: date
    first_day_included: date
    vacancies: list[Vacancy]

    @model_validator(mode="after")
    def verify_snapshot(self) -> "CatalogSnapshot":
        if self.first_day_included > self.as_of or any(
            not self.first_day_included <= vacancy.published_on <= self.as_of
            for vacancy in self.vacancies
        ):
            raise ValueError("vacancy publication date outside the snapshot window")
        if len({vacancy.external_id for vacancy in self.vacancies}) != len(
            self.vacancies
        ):
            raise ValueError("duplicate vacancy ID in snapshot")
        return self


def database_url() -> str:
    value = getenv(DATABASE_URL_ENV)
    if not value:
        raise CatalogUnavailable("Database is not configured")
    return value


def migrate(connection: psycopg.Connection) -> None:
    connection.execute("SELECT pg_advisory_xact_lock(%s)", (0x4A4D0001,))
    for file in sorted(MIGRATIONS.glob("*.sql")):
        connection.execute(file.read_text(encoding="utf-8"))


def initialize_database() -> None:
    with psycopg.connect(database_url(), connect_timeout=3) as connection:
        migrate(connection)


def apply_snapshot(
    connection: psycopg.Connection,
    snapshot: CatalogSnapshot,
    *,
    verified_at: datetime | None = None,
) -> int:
    seen_at = verified_at or datetime.combine(snapshot.as_of, time.min, UTC)
    rows = [
        vacancy.model_dump()
        | {
            "source": snapshot.source,
            "snapshot_on": snapshot.as_of,
            "url": str(vacancy.url),
            "requirements_text": vacancy.requirements_text,
            "application_url": (
                str(vacancy.application_url) if vacancy.application_url else None
            ),
            "source_home": str(snapshot.source_home),
            "last_seen_at": seen_at,
            "verified": verified_at is not None,
        }
        for vacancy in snapshot.vacancies
    ]
    with connection.cursor() as cursor:
        cursor.executemany(UPSERT, rows)
        return cursor.rowcount


def import_snapshot(snapshot: CatalogSnapshot, *, only_if_empty: bool = False) -> int:
    with psycopg.connect(database_url(), connect_timeout=3) as connection:
        migrate(connection)
        if (
            only_if_empty
            and connection.execute("SELECT 1 FROM vacancies LIMIT 1").fetchone()
        ):
            return 0
        return apply_snapshot(connection, snapshot)


def canonical_link(url: HttpUrl) -> tuple[str, str, str, str]:
    parts = urlsplit(str(url))
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.casefold().startswith("utm_")
        and key.casefold() not in {"fbclid", "gclid"}
    ]
    return (
        parts.netloc.lower().removeprefix("www."),
        parts.path.rstrip("/"),
        urlencode(sorted(query)),
        parts.fragment,
    )


def distinct_vacancies(vacancies: list[StoredVacancy]) -> list[StoredVacancy]:
    """Hide repeated listings while retaining every source record in storage."""
    ordered = sorted(
        vacancies,
        key=lambda row: (
            row.source != "trudvsem",
            -row.published_on.toordinal(),
            row.source,
            row.external_id,
        ),
    )
    urls = set()
    employers = {}
    unique = []
    for row in ordered:
        links = {canonical_link(row.url)}
        if row.application_url:
            links.add(canonical_link(row.application_url))
        employer = " ".join(normalize("NFKC", row.employer or "").casefold().split())
        title = " ".join(normalize("NFKC", row.title).casefold().split())
        identity = (employer, title, row.region, row.work_mode, row.published_on)
        cross_post = employer and employers.get(identity, row.source) != row.source
        if not links & urls and not cross_post:
            unique.append(row)
        urls.update(links)
        if employer:
            employers.setdefault(identity, row.source)
    return unique


def load_catalog() -> list[StoredVacancy]:
    try:
        with psycopg.connect(
            database_url(), connect_timeout=2, row_factory=dict_row
        ) as conn:
            rows = conn.execute(
                "SELECT * FROM vacancies WHERE unavailable_at IS NULL"
            ).fetchall()
    except psycopg.errors.UndefinedTable:
        return []
    except psycopg.Error as error:
        raise CatalogUnavailable("Database is unavailable") from error
    return distinct_vacancies([StoredVacancy.model_validate(row) for row in rows])


def load_vacancy(source: str, external_id: str) -> StoredVacancy | None:
    with psycopg.connect(
        database_url(), connect_timeout=2, row_factory=dict_row
    ) as connection:
        row = connection.execute(
            "SELECT * FROM vacancies WHERE source = %s AND external_id = %s",
            (source, external_id),
        ).fetchone()
    return StoredVacancy.model_validate(row) if row else None


def main() -> None:
    parser = ArgumentParser(description="Import a vacancy snapshot into PostgreSQL.")
    parser.add_argument("file", help="JSON file or '-' for standard input")
    args = parser.parse_args()
    try:
        content = (
            stdin.read()
            if args.file == "-"
            else Path(args.file).read_text(encoding="utf-8")
        )
        count = import_snapshot(CatalogSnapshot.model_validate_json(content))
    except (ValidationError, OSError, CatalogUnavailable, psycopg.Error) as error:
        parser.exit(1, f"Catalog import failed: {error}\n")
    print(f"Vacancies imported: {count}")


if __name__ == "__main__":
    main()
