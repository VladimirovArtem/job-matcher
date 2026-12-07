"""Check current source coverage and optionally save public vacancy metadata."""

import argparse
import json
import re
import sys
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from html import unescape
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from app.job_text import MAX_REQUIREMENTS_CHARS, description_lines
from app.skills import mentioned_skills

SOURCE = "trudvsem"
ENDPOINT = "https://opendata.trudvsem.ru/api/v1/vacancies"
QUERIES = (
    "аналитик данных",
    "аналитик BI",
    "data analyst",
    "продуктовый аналитик",
    "аналитик SQL",
    "младший аналитик",
    "аналитик метрик",
    "аналитик power bi",
    "аналитик отчетности",
    "аналитик по данным",
    "специалист по анализу данных",
    "аналитика данных",
)
FRESH_DAYS = 30
PAGE_SIZE = 100
MAX_PAGES_PER_QUERY = 12
SNAPSHOT_LIMIT = 50
MOSCOW = ZoneInfo("Europe/Moscow")
ROLE_PATTERNS = {
    "product_analyst": (
        r"\b(?:продуктов(?:ый|ая)\s+аналитик|аналитик\s+продукта|"
        r"product\s+(?:data\s+)?analyst)\b"
    ),
    "bi_analyst": (
        r"\b(?:bi[\s‐‑–-]+аналитик|аналитик[\s‐‑–-]+bi|"
        r"(?:bi|business intelligence)\s+(?:analyst|developer))\b"
    ),
    "data_analyst": (
        r"\b(?:аналитик\s+(?:(?:больших|бизнес)[\s-]+)?данных|"
        r"аналитик\s+по\s+данным|data\s+analyst)\b"
    ),
}
SENIOR = re.compile(
    r"\b(?:senior|lead|staff|principal|head|manager|director|"
    r"руководител\w*|ведущ\w*|главн\w*|старш\w*)\b",
    re.IGNORECASE,
)


def fetch_payload(url: str) -> dict:
    request = Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "JobMatcherCatalog/0.1"},
    )
    with urlopen(request, timeout=25) as response:
        payload = json.load(response)
    if str(payload["status"]) != "200":
        raise ValueError(f"API status {payload['status']}")
    return payload


def fetch_page(
    query: str, modified_from: str, page_number: int
) -> tuple[int, list[dict]]:
    params = urlencode(
        {
            "text": query,
            "limit": PAGE_SIZE,
            "offset": page_number,
            "modifiedFrom": modified_from,
        }
    )
    payload = fetch_payload(f"{ENDPOINT}?{params}")
    total = int(payload["meta"]["total"])
    if total < 0:
        raise ValueError("negative vacancy count")
    if not total:
        return total, []
    return total, [item["vacancy"] for item in payload["results"]["vacancies"]]


def is_available(url: str, external_id: str) -> bool:
    canonical = source_url(url)
    path = urlsplit(canonical).path if canonical else ""
    match = re.fullmatch(r"/vacancy/card/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/?", path)
    if not match or match[2] != external_id:
        raise ValueError("invalid original vacancy URL")

    payload = fetch_payload(f"{ENDPOINT}/vacancy/{match[1]}/{match[2]}")
    total = int(payload["meta"]["total"])
    rows = (payload.get("results") or {}).get("vacancies", [])
    if total == 0 and not rows:
        return False
    if total == 1 and len(rows) == 1 and rows[0]["vacancy"]["id"] == external_id:
        return True
    raise ValueError("unexpected vacancy detail response")


def fetch_query(query: str, modified_from: str) -> tuple[dict, list[dict]]:
    rows = []
    for page_number in range(MAX_PAGES_PER_QUERY):
        total, page = fetch_page(query, modified_from, page_number)
        rows.extend(page)
        if len(rows) >= total or len(page) < PAGE_SIZE:
            break

    unique_rows = len({row["id"] for row in rows})
    return {
        "api_total": total,
        "pages_read": page_number + 1,
        "unique_rows_read": unique_rows,
        "may_be_incomplete": unique_rows != total,
    }, rows


def text(value: object) -> str:
    if isinstance(value, str):
        return " ".join(unescape(re.sub(r"<[^>]+>", " ", value)).split())
    return ""


def source_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    parts = urlsplit(value.strip())
    if parts.hostname not in {"trudvsem.ru", "www.trudvsem.ru"}:
        return None
    if not re.fullmatch(r"/vacancy/card/[\w/-]+", parts.path, re.ASCII):
        return None
    return f"https://trudvsem.ru{parts.path}"


def work_mode(row: dict) -> str | None:
    labels = " ".join(text(row.get(key)) for key in ("employment", "schedule"))
    labels = labels.casefold().replace("ё", "е")
    if "гибрид" in labels:
        return "hybrid"
    if "удален" in labels or "дистанцион" in labels:
        return "remote"
    if "офис" in labels or "на месте работодателя" in labels:
        return "on_site"
    return None


def role_for_title(title: str) -> str | None:
    return next(
        (
            role
            for role, pattern in ROLE_PATTERNS.items()
            if re.search(pattern, title, re.IGNORECASE)
        ),
        None,
    )


def domestic_role(row: dict, title: str) -> str | None:
    role = role_for_title(title)
    if role:
        return role
    duties = text(row.get("duty")).casefold()
    requirements = text(row.get("requirements")).casefold()
    skills = set(mentioned_skills(f"{requirements} {duties}"))
    has_bi = bool(skills & {"power_bi", "tableau", "datalens"})
    if has_bi and re.search(r"\bаналитик\b", title, re.IGNORECASE):
        return "bi_analyst"
    if {"sql", "a_b_testing"} <= skills and re.search(
        r"\bаналитик\b", title, re.IGNORECASE
    ):
        return "product_analyst"
    if (
        {"sql", "python"} <= skills
        and re.search(
            r"\bаналитик\b|\bспециалист по анализу данных\b", title, re.IGNORECASE
        )
        and not re.search(r"\b(?:системный|системная|бизнес)\b", title, re.IGNORECASE)
    ):
        return "data_analyst"
    if (
        has_bi
        and re.search(
            r"\bспециалист по (?:поддержке|формированию|подготовке) "
            r"(?:[\w-]+\s+){0,2}отч[её]тности\b",
            title,
            re.IGNORECASE,
        )
        and re.search(
            r"\b(?:аналитическ\w* обзор\w*|визуализаци\w*|дашборд\w*)\b", duties
        )
    ):
        return "bi_analyst"
    if (
        title.casefold() == "аналитик"
        and {"sql", "excel"} <= skills
        and re.search(r"\bанализ (?:исходных )?данных\b", duties)
        and re.search(r"\bрасч[её]т\w*(?:\s+\w+){0,2}\s+показател\w*\b", duties)
        and not re.search(
            r"\bдля участников (?:сво|специальной военной операции)\b",
            duties + " " + requirements,
        )
    ):
        return "data_analyst"
    return None


def normalized_vacancy(
    row: dict, title: str, role: str, published: date, url: str
) -> dict:
    raw_requirements = row.get("requirements")
    requirement_text = (
        description_lines(raw_requirements) if isinstance(raw_requirements, str) else ""
    )
    skill_values = row.get("skills")
    explicit_skills = ""
    if isinstance(skill_values, list):
        explicit_skills = " ".join(text(value) for value in skill_values)
    skill_text = f"{requirement_text} {text(row.get('duty'))} {explicit_skills}"
    grade = None
    if re.search(r"\b(?:junior|младш\w*|стаж[её]р\w*)\b", title, re.IGNORECASE):
        grade = "junior"
    elif re.search(r"\bmiddle\b", title, re.IGNORECASE):
        grade = "middle"

    region = row.get("region") or {}
    company = row.get("company") or {}
    currency = text(row.get("currency")).strip("«» .").casefold()
    currency_code = {"руб": "RUB", "рубль": "RUB", "rub": "RUB", "₽": "RUB"}.get(
        currency
    )
    return {
        "external_id": row["id"],
        "title": title,
        "role": role,
        "region": text(region.get("name")) or None,
        "published_on": published.isoformat(),
        "url": url,
        "grade": grade,
        "work_mode": work_mode(row),
        "salary_min": row.get("salary_min") or None,
        "salary_max": row.get("salary_max") or None,
        "currency": currency_code,
        "has_requirements_text": bool(requirement_text),
        "mentioned_skills": mentioned_skills(skill_text),
        "employer": text(company.get("name"))[:300] or None,
        "requirements_text": f"Требования\n{requirement_text}"[:MAX_REQUIREMENTS_CHARS]
        if requirement_text
        else None,
    }


def audit(
    as_of: date, window_days: int = FRESH_DAYS, *, check_recent_updates: bool = False
) -> tuple[dict, list[dict]]:
    first_day = as_of - timedelta(days=window_days - 1)
    fresh_since = as_of - timedelta(days=FRESH_DAYS - 1)
    oldest = (
        first_day - timedelta(days=FRESH_DAYS) if check_recent_updates else first_day
    )
    since = datetime.combine(first_day, time.min, MOSCOW).astimezone(UTC)
    modified_from = since.isoformat(timespec="seconds").replace("+00:00", "Z")
    pages = {}
    distinct = {}
    for query in QUERIES:
        pages[query], rows = fetch_query(query, modified_from)
        for row in rows:
            distinct[row["id"]] = row

    included = []
    excluded = Counter()
    for row in distinct.values():
        title = text(row.get("job-name"))
        role = domestic_role(row, title)
        if not role:
            excluded["other_titles"] += 1
            continue
        if SENIOR.search(title):
            excluded["explicit_senior_titles"] += 1
            continue
        try:
            published = date.fromisoformat(row.get("creation-date", "")[:10])
        except (TypeError, ValueError):
            excluded["invalid_publication_date"] += 1
            continue
        if not oldest <= published <= as_of:
            excluded["outside_publication_window"] += 1
            continue
        url = source_url(row.get("vac_url"))
        if not url:
            excluded["missing_source_url"] += 1
            continue
        if published < first_day:
            try:
                updated = date.fromisoformat(row.get("date_modify", "")[:10])
            except (TypeError, ValueError):
                updated = None
            if (
                not updated
                or not fresh_since <= updated <= as_of
                or not role_for_title(title)
            ):
                excluded["outside_publication_window"] += 1
                continue
            if not is_available(url, row["id"]):
                excluded["closed_on_detail_check"] += 1
                continue
        included.append(normalized_vacancy(row, title, role, published, url))

    included.sort(
        key=lambda vacancy: (vacancy["title"].casefold(), vacancy["external_id"])
    )
    included.sort(key=lambda vacancy: vacancy["published_on"], reverse=True)
    return {
        "source": SOURCE,
        "as_of": as_of.isoformat(),
        "first_day_included": oldest.isoformat(),
        "window_days": window_days,
        "queries": pages,
        "distinct_rows_read": len(distinct),
        "eligible": len(included),
        "eligible_in_last_30_days": sum(
            row["published_on"] >= fresh_since.isoformat() for row in included
        ),
        "excluded": dict(excluded),
        "eligible_by_role": dict(Counter(row["role"] for row in included)),
        "eligible_by_grade": dict(
            Counter(row["grade"] or "unknown" for row in included)
        ),
        "eligible_by_work_mode": dict(
            Counter(row["work_mode"] or "unknown" for row in included)
        ),
        "with_requirements_text": sum(row["has_requirements_text"] for row in included),
        "with_mentioned_skills": sum(bool(row["mentioned_skills"]) for row in included),
    }, included


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--as-of", type=date.fromisoformat, default=datetime.now(MOSCOW).date()
    )
    parser.add_argument(
        "--window-days",
        type=int,
        choices=range(30, 181),
        default=FRESH_DAYS,
        metavar="30–180",
    )
    parser.add_argument(
        "--snapshot", type=Path, help="Write up to 50 vacancy metadata records"
    )
    args = parser.parse_args()
    try:
        report, rows = audit(args.as_of, args.window_days)
        if args.snapshot:
            snapshot = {
                "source": SOURCE,
                "source_home": "https://trudvsem.ru/",
                "as_of": report["as_of"],
                "first_day_included": report["first_day_included"],
                "vacancies": rows[:SNAPSHOT_LIMIT],
            }
            args.snapshot.write_text(
                json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n"
            )
            report["snapshot_records"] = len(snapshot["vacancies"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Vacancy audit failed: {error}", file=sys.stderr)
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
