from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
from json import dumps
from urllib.error import HTTPError
from uuid import UUID

from app import drafts, himalayas
from app.catalog import StoredVacancy, distinct_vacancies
from app.evaluate import DEFAULT_JUDGMENTS, DEFAULT_SNAPSHOT, evaluate, read_benchmark
from app.matching import RANKING_FEATURES
from app.partner import read_feed
from app.ranker import PreferencePair, fit, pair_accuracy, split_by_session
from app.requirements import extract_requirements, match_requirements, profile_evidence


def test_source_closure_checks_only_canonical_listing(monkeypatch):
    now = datetime(2026, 11, 30, tzinfo=UTC)
    path = "/companies/example/jobs/data-analyst"
    row = {
        "guid": "https://himalayas.app" + path,
        "title": "Junior Data Analyst",
        "companyName": "Example",
        "description": "<h2>Requirements</h2><ul><li>Experience with SQL</li></ul>",
        "locationRestrictions": ["Russian Federation"],
        "timezoneRestrictions": [3],
        "seniority": ["Entry-level"],
        "pubDate": (now - timedelta(days=1)).timestamp(),
        "expiryDate": (now + timedelta(days=1)).timestamp(),
        "minSalary": 36_000,
        "salaryPeriod": "annual",
    }
    listing = himalayas.prepare_listing(row, now, 90)
    assert listing is not None and listing.grade == "junior"
    assert listing.salary_min == 3_000
    assert (
        himalayas.prepare_listing(row | {"locationRestrictions": ["Germany"]}, now, 90)
        is None
    )
    assert (
        himalayas.prepare_listing(row | {"expiryDate": now.timestamp()}, now, 90)
        is None
    )
    portfolio = row | {"title": "Portfolio Analyst", "seniority": ["Mid-level"]}
    assert himalayas.prepare_listing(portfolio, now, 90) is None
    listing_portfolio = himalayas.prepare_listing(
        portfolio
        | {
            "description": "Monitor credit portfolio metrics and build forecasting models using SQL and Python."
        },
        now,
        90,
    )
    assert listing_portfolio is not None and listing_portfolio.role == "data_analyst"

    def closed(url):
        assert url == f"{himalayas.ENDPOINT}{path}"
        raise HTTPError(url, 410, "Gone", {}, None)

    monkeypatch.setattr(himalayas, "fetch_payload", closed)
    assert not himalayas.is_available(str(listing.url), listing.external_id)


def test_partner_feed_and_duplicate_links_keep_listings_with_distinct_ids():
    today = datetime(2026, 11, 30, tzinfo=UTC).date()
    csv = (
        "source,external_id,title,role,published_on,url,status,requirements_text\n"
        "example,10,BI аналитик,bi_analyst,2026-11-28,https://jobs.example/list?id=10&utm_source=x,active,SQL\n"
        "example,closed,,,,,closed,\n"
    )
    snapshot, closed = read_feed(
        StringIO(csv), "example", "https://jobs.example/", today
    )
    assert closed == ["closed"] and snapshot.vacancies[0].mentioned_skills == ["sql"]

    first = StoredVacancy.model_validate(
        snapshot.vacancies[0].model_dump()
        | {
            "source": "example",
            "snapshot_on": today,
        }
    )
    copy = StoredVacancy.model_validate(
        first.model_dump()
        | {
            "source": "other",
            "external_id": "duplicate",
            "url": "https://www.jobs.example/list?id=10",
        }
    )
    another = StoredVacancy.model_validate(
        copy.model_dump()
        | {
            "external_id": "another",
            "url": "https://jobs.example/list?id=11",
        }
    )
    assert {row.external_id for row in distinct_vacancies([first, copy, another])} == {
        "10",
        "another",
    }


def test_review_matches_only_approved_facts_and_rejects_fabricated_evidence(
    monkeypatch,
):
    vacancies, _ = read_benchmark(DEFAULT_SNAPSHOT, DEFAULT_JUDGMENTS)
    job = vacancies[0].model_copy(
        update={
            "requirements_text": "Требования\nОпыт с SQL\nБудет плюсом\nВладение Tableau\nWHAT'S IN IT FOR YOU:\nГибкий график",
            "mentioned_skills": ["sql", "tableau", "python"],
        }
    )
    facts = profile_evidence(
        "Подготовил витрину на SQL для учебного проекта.\nPython · name@example.test"
    )
    assert facts == ["Подготовил витрину на SQL для учебного проекта."]
    rows = match_requirements(extract_requirements(job), facts)
    assert [(row.priority, row.evidence_ids) for row in rows] == [
        ("required", [0]),
        ("preferred", []),
        ("unspecified", []),
    ]
    monkeypatch.setenv(drafts.LLM_URL_ENV, "http://localhost/model")

    def response(ids):
        plan = dumps(
            {"opening": "direct", "evidence_ids": ids, "closing": "discussion"}
        )
        return BytesIO(dumps({"choices": [{"message": {"content": plan}}]}).encode())

    monkeypatch.setattr(drafts, "urlopen", lambda *_args, **_kwargs: response([9]))
    fallback = drafts.make_letter(job, rows, facts, "ru")
    assert fallback.method == "template"
    monkeypatch.setattr(drafts, "urlopen", lambda *_args, **_kwargs: response([0]))
    result = drafts.make_letter(job, rows, facts, "ru")
    assert result.method == "local_llm" and result.evidence_ids == [0]
    assert facts[0] in result.body and "Tableau" not in result.body


def test_ranking_benchmark_preserves_hard_filters_and_splits_feedback_by_visitor():
    vacancies, judgments = read_benchmark(DEFAULT_SNAPSHOT, DEFAULT_JUDGMENTS)
    pairs = []
    for session in range(8):
        positive = [0.58, 1.0] + [0.0] * (len(RANKING_FEATURES) - 2)
        negative = [0.60, 0.0] + [0.0] * (len(RANKING_FEATURES) - 2)
        pairs.extend(
            PreferencePair(UUID(int=session), positive, negative, 1) for _ in range(5)
        )
    training, holdout = split_by_session(pairs)
    assert not {pair.session for pair in training} & {pair.session for pair in holdout}
    model = fit(training)
    assert pair_accuracy(holdout, model) > pair_accuracy(holdout)
    report = evaluate(vacancies, judgments, candidate=model)
    assert 0 <= report["scores"]["feedback-v1"] <= 1
    assert report["evaluations"]["feedback-v1"]["failed_empty_cases"] == 0
