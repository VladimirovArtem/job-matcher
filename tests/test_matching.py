from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import web
from app.catalog import CatalogSnapshot, StoredVacancy
from app.engagement import SearchView
from app.main import app
from app.matching import SearchCriteria, rank


@pytest.fixture
def vacancies() -> list[StoredVacancy]:
    file = Path(__file__).parent / "fixtures" / "vacancy-conditions.json"
    snapshot = CatalogSnapshot.model_validate_json(file.read_text(encoding="utf-8"))
    return [
        StoredVacancy(
            **vacancy.model_dump(), source=snapshot.source, snapshot_on=snapshot.as_of
        )
        for vacancy in snapshot.vacancies
    ]


def test_search_uses_declared_skills_and_honors_strict_format(vacancies):
    criteria = SearchCriteria(
        role="bi_analyst",
        skills=["SQL", "Power BI"],
        work_mode="remote",
        strict_work_mode=True,
    )
    result = rank(vacancies, criteria)

    assert result.total == 1
    assert result.items[0].vacancy.external_id == "fixture-remote-bi"
    assert result.items[0].score == 90
    assert result.items[0].reasons[1] == "Совпали навыки · SQL, Power BI"


def test_salary_warning_compares_known_upper_bounds_in_same_currency(vacancies):
    result = rank(vacancies, SearchCriteria(min_salary=100_000))
    warnings = {
        item.vacancy.external_id: item.salary_below_expectations
        for item in result.items
    }

    assert warnings == {
        "fixture-office-data": True,
        "fixture-hybrid-product": False,
        "fixture-remote-bi": False,
    }


def test_page_and_api_use_the_same_search(monkeypatch, vacancies):
    monkeypatch.setattr(web, "load_catalog", lambda: vacancies)
    sessions = []

    def record_search(session_id, rows, criteria):
        sessions.append(session_id)
        return SearchView(rank(rows, criteria), set())

    monkeypatch.setattr(web, "record_search", record_search)
    with TestClient(app) as client:
        page = client.post(
            "/", data={"role": "bi_analyst", "skills": ["sql", "power_bi"]}
        )
        response = client.post(
            "/api/v1/matches",
            json={"role": "bi_analyst", "skills": ["sql", "power_bi"]},
        )
        empty = client.post(
            "/", data={"region": "Томская область", "strict_region": "on"}
        )

    assert page.status_code == response.status_code == empty.status_code == 200
    assert (
        page.headers["Cache-Control"] == response.headers["Cache-Control"] == "no-store"
    )
    assert "Совпали навыки · SQL, Power BI" in page.text
    assert response.json()["items"][0]["vacancy"]["external_id"] == "fixture-remote-bi"
    assert "По выбранным условиям ничего не найдено" in empty.text
    assert "Томская область" in empty.text

    assert len(sessions) == 3 and len(set(sessions)) == 1


def test_hybrid_applies_hard_filters_before_semantic_lookup(vacancies):
    criteria = SearchCriteria(
        intent="строить дашборды",
        work_mode="remote",
        strict_work_mode=True,
    )

    def lookup(candidates, intent):
        assert intent == criteria.intent
        assert [row.external_id for row in candidates] == ["fixture-remote-bi"]
        return {("fixture", "fixture-remote-bi"): 0.82}

    result = rank(vacancies, criteria, semantic_lookup=lookup)

    assert result.ranking_version == "hybrid-v2"
    assert result.total == 1
    assert result.items[0].intent_matches == ["дашборды"]


def test_lexical_fallback_keeps_unindexed_vacancies(vacancies):
    criteria = SearchCriteria(intent="интересует работа с дашбордами")
    result = rank(
        vacancies,
        criteria,
        semantic_lookup=lambda *_: {("fixture", "fixture-remote-bi"): 0.9},
    )
    expected = rank(vacancies, criteria)

    assert result.ranking_version == "lexical-v1"
    assert [(m.vacancy.external_id, m.score) for m in result.items] == [
        (m.vacancy.external_id, m.score) for m in expected.items
    ]
    assert result.total == len(vacancies)


def test_semantic_signal_changes_order_with_equal_structured_scores(vacancies):
    vacancy = vacancies[0]
    tied = vacancy.model_copy(update={"external_id": "zzz"})
    criteria = SearchCriteria(role="bi_analyst", intent="визуальные отчёты")
    lexical = rank([vacancy, tied], criteria)
    hybrid = rank(
        [vacancy, tied],
        criteria,
        semantic_lookup=lambda *_: {
            ("fixture", vacancy.external_id): 0.35,
            ("fixture", tied.external_id): 0.9,
        },
    )

    assert lexical.items[0].vacancy.external_id == vacancy.external_id
    assert hybrid.items[0].vacancy.external_id == tied.external_id
    assert hybrid.ranking_version == "hybrid-v2"


def test_direct_skill_evidence_is_preserved_against_noisy_similarity(vacancies):
    experiment = vacancies[2].model_copy(update={"mentioned_skills": ["a_b_testing"]})
    reporting = vacancies[1]
    criteria = SearchCriteria(intent="эксперименты и гипотезы")

    def lookup(_, __):
        return {
            (experiment.source, experiment.external_id): 0.3,
            (reporting.source, reporting.external_id): 0.85,
        }

    result = rank([reporting, experiment], criteria, semantic_lookup=lookup)

    assert result.ranking_version == "hybrid-v2"
    assert result.items[0].vacancy.external_id == experiment.external_id
    assert result.items[0].intent_matches == ["эксперименты", "гипотезы"]
