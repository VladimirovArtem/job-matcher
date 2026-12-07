import re
from datetime import UTC, datetime, timedelta
from json import load
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from app.catalog import CatalogSnapshot, Vacancy
from app.job_text import description_lines
from app.skills import mentioned_skills
from app.trudvsem import MOSCOW, SENIOR, role_for_title

SOURCE = "himalayas"
HOME = "https://himalayas.app/"
ENDPOINT = f"{HOME}jobs/api"
QUERIES = (
    "data analyst",
    "product analyst",
    "business intelligence",
    "bi analyst",
    "analytics analyst",
    "reporting analyst",
    "insights analyst",
    "data analytics",
    "portfolio analyst",
)
MAX_PAGES = 10
GRADE_LEVELS = {
    "entry-level": "junior",
    "junior": "junior",
    "mid-level": "middle",
    "mid": "middle",
}
ALLOWED_COUNTRIES = {"ru", "russia", "russian federation"}
VACANCY_PATH = re.compile(r"/companies/[a-zA-Z0-9_-]+/jobs/[a-zA-Z0-9_-]+")


def fetch_payload(url: str) -> dict:
    request = Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "JobMatcherCatalog/0.1"},
    )
    with urlopen(request, timeout=15) as response:
        return load(response)


def fetch_jobs(query: str) -> list[dict]:
    jobs = {}
    for page in range(1, MAX_PAGES + 1):
        params = urlencode(
            {"q": query, "country": "RU", "sort": "recent", "page": page}
        )
        data = fetch_payload(f"{ENDPOINT}/search?{params}")
        total = data["totalCount"]
        items = data["jobs"]
        if not isinstance(total, int) or total < 0 or not isinstance(items, list):
            raise ValueError("invalid Himalayas search response")
        jobs.update((item["guid"], item) for item in items)
        if len(jobs) == total:
            return list(jobs.values())
        if not items or len(jobs) > total:
            break
    raise ValueError("incomplete Himalayas search")


def listing_path(url: str) -> str | None:
    parts = urlsplit(url)
    if (
        parts.scheme == "https"
        and parts.netloc == "himalayas.app"
        and VACANCY_PATH.fullmatch(parts.path)
    ):
        return parts.path
    return None


def is_available(url: str, external_id: str) -> bool:
    path = listing_path(url)
    if not path or path != external_id:
        raise ValueError("invalid Himalayas vacancy URL")
    try:
        payload = fetch_payload(f"{ENDPOINT}{path}")
    except HTTPError as error:
        if error.code in {404, 410}:
            return False
        raise
    if listing_path(payload["job"]["guid"]) != path:
        raise ValueError("unexpected Himalayas vacancy detail response")
    return True


def monthly_salary(amount: int | None, period: str | None) -> int | None:
    if not amount:
        return None
    if period == "annual":
        return round(amount / 12)
    return amount if period == "monthly" else None


def prepare_listing(row: dict, now: datetime, window_days: int) -> Vacancy | None:
    title = " ".join(row["title"].split())
    timezones = row["timezoneRestrictions"]
    countries = {country.casefold() for country in row["locationRestrictions"]}
    levels = {level.casefold() for level in row["seniority"]}
    grade_levels = levels & GRADE_LEVELS.keys()
    if (
        (countries and not countries & ALLOWED_COUNTRIES)
        or (timezones and 3 not in timezones)
        or (levels and not grade_levels)
        or SENIOR.search(title)
    ):
        return None

    listing = listing_path(row["guid"])
    published = datetime.fromtimestamp(row["pubDate"], MOSCOW).date()
    today = now.astimezone(MOSCOW).date()
    if (
        not listing
        or not today - timedelta(days=window_days - 1) <= published <= today
        or datetime.fromtimestamp(row["expiryDate"], UTC) <= now
    ):
        return None

    description = description_lines(row["description"] or row.get("excerpt") or "")
    skills = mentioned_skills(description)
    role = role_for_title(title)
    if (
        not role
        and re.search(r"\bportfolio analyst\b", title, re.IGNORECASE)
        and {"sql", "python"} <= set(skills)
        and re.search(r"\b(?:credit|loan) portfolio\b", description, re.IGNORECASE)
        and re.search(
            r"\b(?:portfolio metrics|statistical analysis|forecasting)\b",
            description,
            re.IGNORECASE,
        )
    ):
        role = "data_analyst"
    if not role and re.search(
        r"\b(?:reporting|insights|analytics) analyst\b", title, re.IGNORECASE
    ):
        if set(skills) & {"power_bi", "tableau", "datalens"}:
            role = "bi_analyst"
        elif "sql" in skills and "a_b_testing" in skills:
            role = "product_analyst"
        elif "sql" in skills and "python" in skills:
            role = "data_analyst"
    if not role:
        return None

    grades = {GRADE_LEVELS[level] for level in grade_levels}
    grade = next(iter(grades)) if len(grades) == 1 else None
    application = row.get("applicationLink") or ""
    return Vacancy(
        external_id=listing,
        title=title,
        role=role,
        region="Удалёнка из России",
        published_on=published,
        url=f"{HOME.rstrip('/')}{listing}",
        grade=grade,
        work_mode="remote",
        salary_min=monthly_salary(row.get("minSalary"), row.get("salaryPeriod")),
        salary_max=monthly_salary(row.get("maxSalary"), row.get("salaryPeriod")),
        currency=row.get("currency") or None,
        has_requirements_text=bool(description),
        mentioned_skills=skills,
        employer=" ".join(row["companyName"].split())[:300] or None,
        application_url=application if application.startswith("https://") else None,
        requirements_text=description or None,
    )


def collect_snapshot(as_of: datetime, window_days: int) -> tuple[CatalogSnapshot, int]:
    all_rows = {}
    for query in QUERIES:
        all_rows.update((row["guid"], row) for row in fetch_jobs(query))
    today = as_of.astimezone(MOSCOW).date()
    vacancies = [
        vacancy
        for row in all_rows.values()
        if (vacancy := prepare_listing(row, as_of, window_days)) is not None
    ]
    return CatalogSnapshot(
        source=SOURCE,
        source_home=HOME,
        as_of=today,
        first_day_included=today - timedelta(days=window_days - 1),
        vacancies=vacancies,
    ), len(all_rows)
