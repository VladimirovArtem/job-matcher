import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

import psycopg
from psycopg.rows import dict_row
from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    HttpUrl,
    StringConstraints,
    model_validator,
)

from app.catalog import CatalogUnavailable, WorkMode, database_url

Brand = Literal["yandex", "avito", "vk", "ozon", "ozon_bank"]
Track = Literal["go_backend", "ml_ds"]
Kind = Literal["vacancy", "program"]
InternshipStatus = Literal["open", "closed", "unverified"]
VerificationMethod = Literal["automatic", "manual"]
SourceStatus = Literal["unchecked", "running", "success", "failed"]
City = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)
]

BRAND_LABELS: dict[Brand, str] = {
    "yandex": "Яндекс",
    "avito": "Авито",
    "vk": "VK",
    "ozon": "Ozon",
    "ozon_bank": "Ozon Банк",
}
TRACK_LABELS: dict[Track, str] = {
    "go_backend": "Go backend",
    "ml_ds": "ML / Data Science",
}


@dataclass(frozen=True)
class InternshipSource:
    label: str
    home: str
    brands: tuple[Brand, ...]
    page_hosts: frozenset[str]
    apply_hosts: frozenset[str]
    lock: int


SOURCES = {
    "yandex": InternshipSource(
        "Яндекс",
        "https://yandex.ru/yaintern/internship",
        ("yandex",),
        frozenset({"yandex.ru"}),
        frozenset({"yandex.ru", "forms.yandex.ru"}),
        0x4A4D0010,
    ),
    "ozon": InternshipSource(
        "Ozon и Ozon Банк",
        "https://career.ozon.ru/internships",
        ("ozon", "ozon_bank"),
        frozenset({"career.ozon.ru", "ozon.tech"}),
        frozenset({"career.ozon.ru", "ozon.tech"}),
        0x4A4D0011,
    ),
    "avito": InternshipSource(
        "Авито",
        "https://career.avito.com/publications/",
        ("avito",),
        frozenset({"career.avito.com", "start.avito.ru"}),
        frozenset({"career.avito.com", "start.avito.ru"}),
        0x4A4D0012,
    ),
    "vk": InternshipSource(
        "VK",
        "https://internship.vk.company/",
        ("vk",),
        frozenset({"internship.vk.company", "team.vk.company", "education.vk.company"}),
        frozenset({"internship.vk.company", "team.vk.company", "education.vk.company"}),
        0x4A4D0013,
    ),
}

OZON_VACANCY = {
    "career.ozon.ru": re.compile(r"^/vacancy/(?:[^/]+-)?(?P<id>[0-9]+)/?$"),
    "ozon.tech": re.compile(
        r"^/vacancies/(?P<id>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
        r"(?:-[a-z0-9-]+)?/?$"
    ),
}
TESTING_ROLE = re.compile(
    r"\b(?:qa|sdet|тестировщик\w*|(?:инженер по |автоматизаци\w* )тестировани\w*"
    r"|test(?:ing)? (?:engineer|automation))\b",
    re.IGNORECASE,
)
RUN_PREFIX = "internship_"
INTERNSHIP_OPEN_MAX_AGE = timedelta(days=7)


def is_official(url: HttpUrl, hosts: frozenset[str]) -> bool:
    return (
        url.scheme == "https"
        and url.host in hosts
        and url.port in (None, 443)
        and url.username is None
        and url.password is None
    )


class Internship(BaseModel):
    source: str
    external_id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,199}$")
    brand: Brand
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
    ]
    track: Track
    kind: Kind
    status: InternshipStatus
    url: HttpUrl
    application_url: HttpUrl | None = None
    checked_at: AwareDatetime
    deadline: AwareDatetime | None = None
    cities: list[City] = Field(default_factory=list, max_length=25)
    work_mode: WorkMode | None = None
    weekly_hours: int | None = Field(default=None, ge=1, le=168)
    requirements_text: str | None = Field(default=None, max_length=20_000)
    mentioned_skills: list[str] = Field(default_factory=list, max_length=100)
    eligibility: str | None = Field(default=None, max_length=1_000)

    @model_validator(mode="after")
    def validate_source(self) -> "Internship":
        source = SOURCES.get(self.source)
        if source is None or self.brand not in source.brands:
            raise ValueError("brand does not belong to this internship source")
        if not is_official(self.url, source.page_hosts):
            raise ValueError("internship needs an official publication URL")
        if self.application_url and not is_official(
            self.application_url, source.apply_hosts
        ):
            raise ValueError("internship needs an official application URL")
        if self.status == "open" and self.application_url is None:
            raise ValueError("an open internship needs a verified application link")
        if self.track == "go_backend" and TESTING_ROLE.search(self.title):
            raise ValueError("a testing internship is outside the Go backend track")
        if self.source == "ozon" and self.kind == "vacancy":
            vacancy = OZON_VACANCY[self.url.host].fullmatch(self.url.path or "")
            if vacancy is None or vacancy["id"] != self.external_id:
                raise ValueError("an Ozon vacancy needs the official vacancy ID")
        return self


class InternshipSourceStatus(BaseModel):
    source: str
    label: str
    home: str
    brands: tuple[Brand, ...]
    status: SourceStatus
    method: VerificationMethod | None = None
    complete: bool | None = None
    error_code: str | None = None
    last_success_at: datetime | None = None
    last_complete_at: datetime | None = None


UPSERT = """
    INSERT INTO internships (
        source, external_id, brand, title, track, kind, status, url,
        application_url, checked_at, deadline, cities, work_mode, weekly_hours,
        requirements_text, mentioned_skills, eligibility
    ) VALUES (
        %(source)s, %(external_id)s, %(brand)s, %(title)s, %(track)s, %(kind)s,
        %(status)s, %(url)s, %(application_url)s, %(checked_at)s, %(deadline)s,
        %(cities)s, %(work_mode)s, %(weekly_hours)s, %(requirements_text)s,
        %(mentioned_skills)s, %(eligibility)s
    )
    ON CONFLICT (source, external_id) DO UPDATE SET
        brand = EXCLUDED.brand, title = EXCLUDED.title, track = EXCLUDED.track,
        kind = EXCLUDED.kind, status = EXCLUDED.status, url = EXCLUDED.url,
        application_url = EXCLUDED.application_url, checked_at = EXCLUDED.checked_at,
        deadline = EXCLUDED.deadline, cities = EXCLUDED.cities, work_mode = EXCLUDED.work_mode,
        weekly_hours = EXCLUDED.weekly_hours, requirements_text = EXCLUDED.requirements_text,
        mentioned_skills = EXCLUDED.mentioned_skills, eligibility = EXCLUDED.eligibility
    WHERE internships.checked_at <= EXCLUDED.checked_at
"""

INSERT_CHECK = """
    INSERT INTO catalog_sync_runs (
        source, started_at, finished_at, status, error_code, scanned, imported,
        unavailable, verification_method, verification_complete
    ) VALUES (%s, %s, clock_timestamp(), %s, %s, %s, %s, %s, %s, %s)
"""


def publish_internships(
    connection: psycopg.Connection,
    source: str,
    rows: list[Internship],
    checked_at: datetime,
    *,
    complete: bool = True,
    method: VerificationMethod = "automatic",
) -> int:
    """Publish a verified snapshot and its status in one transaction."""
    meta = SOURCES[source]
    if checked_at.utcoffset() is None:
        raise ValueError("an internship check needs a time zone")
    ids = {row.external_id for row in rows}
    if len(ids) != len(rows):
        raise ValueError("duplicate internship ID in snapshot")
    if any(row.source != source or row.checked_at > checked_at for row in rows):
        raise ValueError("internship outside the source snapshot")

    values = [
        row.model_dump()
        | {
            "url": str(row.url),
            "application_url": str(row.application_url)
            if row.application_url
            else None,
        }
        for row in rows
    ]
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (meta.lock,))
        run_source = f"{RUN_PREFIX}{source}"
        last_complete = connection.execute(
            """
            SELECT max(started_at) FROM catalog_sync_runs
            WHERE source = %s AND status = 'success' AND verification_complete
            """,
            (run_source,),
        ).fetchone()
        if last_complete[0] and (
            checked_at < last_complete[0]
            or any(row.checked_at < last_complete[0] for row in rows)
        ):
            raise ValueError("internship snapshot predates the last full check")

        imported = 0
        if values:
            with connection.cursor() as cursor:
                cursor.executemany(UPSERT, values)
                imported = cursor.rowcount

        unavailable = 0
        if complete:
            unavailable = connection.execute(
                """
                UPDATE internships SET status = 'unverified', checked_at = %s
                WHERE source = %s AND checked_at <= %s AND status = 'open'
                  AND NOT (external_id = ANY(%s::text[]))
                """,
                (checked_at, source, checked_at, sorted(ids)),
            ).rowcount

        connection.execute(
            INSERT_CHECK,
            (
                run_source,
                checked_at,
                "success",
                None,
                len(rows),
                imported,
                unavailable,
                method,
                complete,
            ),
        )
    return imported


def record_internship_failure(
    connection: psycopg.Connection,
    source: str,
    checked_at: datetime,
    *,
    error_code: str,
    method: VerificationMethod = "automatic",
    complete: bool = True,
) -> None:
    """Record a failed check while preserving its last successful snapshot."""
    meta = SOURCES[source]
    if checked_at.utcoffset() is None:
        raise ValueError("an internship check needs a time zone")
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (meta.lock,))
        connection.execute(
            INSERT_CHECK,
            (
                f"{RUN_PREFIX}{source}",
                checked_at,
                "failed",
                error_code,
                0,
                0,
                0,
                method,
                complete,
            ),
        )


def load_internships() -> list[Internship]:
    try:
        with psycopg.connect(
            database_url(), connect_timeout=2, row_factory=dict_row
        ) as connection:
            rows = connection.execute(
                """
                SELECT internships.*, failed_checks.last_failure
                FROM internships
                LEFT JOIN (
                    SELECT source, max(started_at) AS last_failure
                    FROM catalog_sync_runs
                    WHERE status = 'failed' AND verification_complete
                    GROUP BY source
                ) AS failed_checks ON failed_checks.source = %s || internships.source
                """,
                (RUN_PREFIX,),
            ).fetchall()
    except psycopg.Error as error:
        raise CatalogUnavailable("Internship catalog is unavailable") from error

    now = datetime.now(UTC)
    for row in rows:
        if row["deadline"] and row["deadline"] <= now:
            row["status"] = "closed"
        elif row["status"] == "open" and (
            now - row["checked_at"] > INTERNSHIP_OPEN_MAX_AGE
            or (row["last_failure"] and row["last_failure"] > row["checked_at"])
        ):
            row["status"] = "unverified"
    return [Internship.model_validate(row) for row in rows]


def load_internship_sources() -> list[InternshipSourceStatus]:
    try:
        with psycopg.connect(
            database_url(), connect_timeout=2, row_factory=dict_row
        ) as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT ON (source) source, status, error_code,
                    verification_method AS method, verification_complete AS complete,
                    max(started_at) FILTER (WHERE status = 'success')
                        OVER (PARTITION BY source) AS last_success_at,
                    max(started_at) FILTER (WHERE status = 'success' AND verification_complete)
                        OVER (PARTITION BY source) AS last_complete_at
                FROM catalog_sync_runs
                WHERE source = ANY(%s::text[])
                ORDER BY source, started_at DESC, id DESC
                """,
                ([f"{RUN_PREFIX}{source}" for source in SOURCES],),
            ).fetchall()
    except psycopg.Error as error:
        raise CatalogUnavailable("Internship checks are unavailable") from error

    status_by_source = {row.pop("source").removeprefix(RUN_PREFIX): row for row in rows}
    return [
        InternshipSourceStatus(
            source=source,
            label=meta.label,
            home=meta.home,
            brands=meta.brands,
            **status_by_source.get(source, {"status": "unchecked"}),
        )
        for source, meta in SOURCES.items()
    ]
