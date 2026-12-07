from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import internship_web
from app.internship_catalog import Internship, InternshipSourceStatus
from app.internship_matching import InternshipCriteria, rank_internships
from app.main import app
from app.requirements import MAX_FACTS, profile_evidence

NOW = datetime(2026, 12, 1, 10, tzinfo=UTC)


def internship(track="go_backend", **changes):
    fields = {
        "source": "yandex",
        "brand": "yandex",
        "external_id": track,
        "title": "Стажировка",
        "track": track,
        "kind": "program",
        "status": "open",
        "checked_at": NOW,
        "url": "https://yandex.ru/yaintern/internship",
        "application_url": "https://yandex.ru/yaintern/internship",
        "cities": ["Москва"],
        "work_mode": "hybrid",
        "weekly_hours": 30,
        "requirements_text": (
            "Требования\nGo\nSQL и PostgreSQL\nБудет плюсом\ngRPC"
            if track == "go_backend"
            else "Требования\nPython или C++\nSQL и pandas\nБудет плюсом\nPyTorch"
        ),
    }
    return Internship.model_validate(fields | changes)


@pytest.mark.parametrize(
    "track,one,pair,nice",
    [
        ("go_backend", "go", "postgresql", "grpc"),
        ("ml_ds", "cpp", "pandas", "pytorch"),
    ],
)
@pytest.mark.parametrize(
    "tokens,conditions,expected",
    [
        ("one pair sql", {}, 2),
        ("one pair", {}, 1),
        ("pair sql", {}, 1),
        ("pair nice", {}, 0),
        ("nice", {}, 0),
        ("", {"city": "Москва", "max_weekly_hours": 30}, 0),
        ("one", {"city": "Казань"}, None),
        ("one", {"work_mode": "remote"}, None),
        ("one", {"max_weekly_hours": 20}, None),
        ("one", {"max_weekly_hours": 40, "work_mode": "hybrid"}, 1),
    ],
)
def test_synthetic_profile_fits(track, one, pair, nice, tokens, conditions, expected):
    skills = {"one": one, "pair": pair, "nice": nice, "sql": "sql"}
    criteria = InternshipCriteria(
        track=track, skills=[skills[token] for token in tokens.split()], **conditions
    )
    rows = [internship(), internship("ml_ds")]
    results = rank_internships(rows, criteria, now=NOW)
    if expected is None:
        assert results == []
    else:
        (fit,) = results
        assert fit.internship.track == track
        assert fit.required_covered == expected


def test_ranking_separates_uncertain_closed_and_missing_conditions():
    rows = [
        internship(status="unverified", external_id="uncertain"),
        internship(status="closed", external_id="closed"),
        internship(deadline=NOW - timedelta(seconds=1), external_id="past"),
        internship(work_mode=None, external_id="unknown"),
        internship(external_id="confirmed"),
    ]
    results = rank_internships(
        rows, InternshipCriteria(skills=["go"], work_mode="hybrid"), now=NOW
    )

    assert [row.internship.external_id for row in results] == [
        "confirmed",
        "unknown",
        "uncertain",
    ]
    assert results[1].unconfirmed_conditions == ["формат"]


def test_partial_or_negated_evidence_stays_partial():
    row = internship("ml_ds", requirements_text="Требования\nSQL и Python или C++")
    (fit,) = rank_internships(
        [row],
        InternshipCriteria(
            track="ml_ds",
            skills=["cpp"],
            facts=["Разрабатывал учебный проект на C++", "Нет опыта с C++"],
        ),
        now=NOW,
    )

    assert fit.required_covered == 0
    assert fit.requirements[0].matched_skills == ["C++"]
    assert fit.requirements[0].evidence == ["Разрабатывал учебный проект на C++"]


def test_postgresql_counts_as_evidence_for_relational_databases():
    row = internship(requirements_text="Требования\nSQL и реляционные базы данных")
    fact = "Разработал сервис на Go, настроил PostgreSQL и SQL-запросы"
    (fit,) = rank_internships(
        [row], InternshipCriteria(skills=["sql", "postgresql"], facts=[fact]), now=NOW
    )

    assert fit.required_covered == 1
    assert fit.requirements[0].matched_skills == ["SQL", "PostgreSQL"]
    assert fit.requirements[0].evidence == [fact]


def test_profile_evidence_keeps_project_facts_after_repetitive_intro():
    repeated = [
        f"Опыт в машинном обучении, раздел {index}" for index in range(MAX_FACTS)
    ]
    project = "Обучил рекомендательную модель на PyTorch и проверил ROC-AUC."
    snippets = profile_evidence("\n".join([*repeated, project]), internship=True)

    assert len(snippets) == MAX_FACTS
    assert project in snippets


def test_go_testing_is_rejected_at_import_model():
    with pytest.raises(ValidationError, match="outside the Go backend track"):
        internship(title="Стажёр инженер по автоматизации тестирования (Go)")


def test_internship_search_and_source_status_are_rendered(monkeypatch):
    rows = [
        internship(title="Стажёр Go"),
        internship(
            title="Бэкенд с Go",
            status="unverified",
            external_id="other",
            application_url=None,
        ),
    ]
    source = InternshipSourceStatus(
        source="yandex",
        label="Яндекс",
        home="https://yandex.ru/yaintern/internship",
        brands=["yandex"],
        status="success",
        last_success_at=NOW,
        method="manual",
        complete=False,
    )
    monkeypatch.setattr(internship_web, "load_internships", lambda: rows)
    monkeypatch.setattr(internship_web, "load_internship_sources", lambda: [source])
    with TestClient(app) as client:
        response = client.post(
            "/internships",
            data={
                "track": "go_backend",
                "skills": ["go", "sql"],
                "facts": ["Проект на Go с SQL"],
                "city": "",
                "work_mode": "",
                "max_weekly_hours": "",
            },
        )

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert "<strong>1</strong> из 2" in response.text
    assert "<blockquote>Проект на Go с SQL</blockquote>" in response.text
    assert "проверены отдельные страницы" in response.text
    assert response.text.count("Отклик на сайте компании") == 1
    assert "Статус уточняется" in response.text
