from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from email.utils import format_datetime
from uuid import UUID, uuid4
from xml.etree.ElementTree import Element, SubElement, tostring

import psycopg
from psycopg.types.json import Jsonb

from app.catalog import StoredVacancy, database_url, load_catalog
from app.matching import SearchCriteria, rank
from app.monitoring import SOURCE_LABELS
from app.trudvsem import MOSCOW

DIGEST_DAYS = 14


@dataclass(frozen=True)
class Subscription:
    session_id: UUID
    rss_token: UUID
    criteria: SearchCriteria


def subscribe(session_id: UUID, criteria: SearchCriteria) -> None:
    filters = criteria.model_dump(mode="json", exclude={"intent"})
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        connection.execute(
            """
            INSERT INTO subscriptions (session_id, rss_token, criteria)
            VALUES (%s, %s, %s)
            ON CONFLICT (session_id) DO UPDATE SET criteria = EXCLUDED.criteria,
                updated_at = clock_timestamp()
            """,
            (session_id, uuid4(), Jsonb(filters)),
        )


def unsubscribe(session_id: UUID) -> None:
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        connection.execute(
            "DELETE FROM subscriptions WHERE session_id = %s", (session_id,)
        )


def load_subscription(
    *, session_id: UUID | None = None, token: UUID | None = None
) -> Subscription | None:
    if session_id is None and token is None:
        return None
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        row = connection.execute(
            """
            SELECT session_id, rss_token, criteria FROM subscriptions
            WHERE session_id = %s OR rss_token = %s
            """,
            (session_id, token),
        ).fetchone()
    return (
        Subscription(row[0], row[1], SearchCriteria.model_validate(row[2]))
        if row
        else None
    )


def recent_matches(subscription: Subscription) -> list[StoredVacancy]:
    criteria = subscription.criteria
    today = datetime.now(MOSCOW).date()
    start = today - timedelta(days=DIGEST_DAYS - 1)
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        dismissed = set(
            connection.execute(
                """
            SELECT source, external_id FROM vacancy_preferences
            WHERE session_id = %s AND state = 'dismissed'
            """,
                (subscription.session_id,),
            ).fetchall()
        )
    candidates = [
        row
        for row in load_catalog()
        if (row.source, row.external_id) not in dismissed
        and start <= row.published_on <= today
        and row.role == criteria.role
        and (
            not criteria.skills
            or set(criteria.skills).intersection(row.mentioned_skills)
        )
        and not (
            criteria.min_salary is not None
            and row.currency == criteria.currency
            and row.salary_max is not None
            and row.salary_max < criteria.min_salary
        )
    ]
    matches = rank(candidates, criteria)
    return [match.vacancy for match in matches.items[:5]]


def digest_xml(vacancies: list[StoredVacancy], site_url: str) -> bytes:
    rss = Element("rss", {"version": "2.0"})
    channel = SubElement(rss, "channel")
    SubElement(channel, "title").text = "Подбор вакансий"
    SubElement(channel, "link").text = site_url
    SubElement(channel, "description").text = "Свежие совпадения по выбранным фильтрам"
    SubElement(channel, "language").text = "ru"
    for vacancy in vacancies:
        item = SubElement(channel, "item")
        title = (
            f"{vacancy.title} · {vacancy.employer}"
            if vacancy.employer
            else vacancy.title
        )
        SubElement(item, "title").text = title
        SubElement(item, "link").text = str(vacancy.url)
        SubElement(item, "guid", {"isPermaLink": "true"}).text = str(vacancy.url)
        SubElement(item, "pubDate").text = format_datetime(
            datetime.combine(vacancy.published_on, time.min, UTC), usegmt=True
        )
        if vacancy.source_home:
            label = SOURCE_LABELS.get(vacancy.source, vacancy.source)
            SubElement(item, "source", {"url": str(vacancy.source_home)}).text = label
    return tostring(rss, encoding="utf-8", xml_declaration=True)
