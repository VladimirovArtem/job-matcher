import re
from datetime import datetime
from os import getenv
from uuid import UUID, uuid4
from xml.etree.ElementTree import fromstring

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app import evaluate, ranker
from app.catalog import CatalogSnapshot, database_url, initialize_database, load_catalog
from app.main import app
from app.matching import RANKING_FEATURES
from app.metrics import report_metrics
from app.partner import publish_feed
from app.pilot import issue_invites, revoke_invite
from app.trudvsem import MOSCOW
from app.web import SESSION_COOKIE


@pytest.fixture
def isolated_postgres(monkeypatch):
    dsn = getenv("JOB_MATCHER_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("JOB_MATCHER_TEST_DATABASE_URL is not configured")
    schema = f"test_pilot_{uuid4().hex}"
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            scoped = make_conninfo(dsn, options=f"-csearch_path={schema},public")
            monkeypatch.setenv("JOB_MATCHER_DATABASE_URL", scoped)
            monkeypatch.setenv("JOB_MATCHER_PILOT_ENABLED", "1")
            monkeypatch.delenv("JOB_MATCHER_SEED_FILE", raising=False)
            monkeypatch.delenv("JOB_MATCHER_LLM_URL", raising=False)
            yield
        finally:
            admin.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema))
            )


def test_closed_pilot_feedback_application_subscription_and_retirement(
    isolated_postgres,
):
    today = datetime.now(MOSCOW).date()
    snapshot = CatalogSnapshot.model_validate(
        {
            "source": "partner-test",
            "source_home": "https://example.test",
            "as_of": today,
            "first_day_included": today,
            "vacancies": [
                {
                    "external_id": "xyz",
                    "title": "Тестовая BI вакансия",
                    "role": "bi_analyst",
                    "region": "Город Москва",
                    "published_on": today,
                    "url": "https://example.test/job/xyz",
                    "grade": "middle",
                    "work_mode": "remote",
                    "salary_min": None,
                    "salary_max": None,
                    "currency": None,
                    "has_requirements_text": True,
                    "mentioned_skills": ["sql"],
                    "requirements_text": "Требования\nОпыт с SQL\nБудет плюсом\nЗнание Tableau",
                }
            ],
        }
    )
    criteria = {
        "role": "bi_analyst",
        "skills": ["sql"],
        "work_mode": "remote",
        "strict_work_mode": True,
    }
    key = {"source": snapshot.source, "external_id": "xyz"}
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/", follow_redirects=False).headers["location"] == "/pilot"
        assert client.post("/api/v1/matches", json=criteria).status_code == 403
        code, another_code = issue_invites(2, 14)
        joined = client.post("/pilot", data={"code": code}, follow_redirects=False)
        assert joined.status_code == 303 and "Secure" in joined.headers["set-cookie"]
        browser_session = client.cookies[SESSION_COOKIE]
        assert publish_feed(snapshot, [], complete=True)["imported"] == 1
        body = client.post("/api/v1/matches", json=criteria).json()
        assert body["items"][0]["vacancy"]["external_id"] == "xyz"
        assert "requirements_text" not in body["items"][0]["vacancy"]
        saved = client.post(
            "/api/v1/feedback",
            json={
                **key,
                "result_id": body["result_id"],
                "action_id": str(uuid4()),
                "action": "save",
            },
        )
        assert saved.status_code == 204
        change = key | {"stage": "applied"}
        assert (
            client.post("/api/v1/applications/status", json=change).status_code == 204
        )
        assert (
            client.post("/api/v1/applications/status", json=change).status_code == 204
        )
        assert 'value="applied" selected' in client.get("/saved").text

        with TestClient(app, base_url="https://testserver") as another:
            assert another.post("/pilot", data={"code": code}).status_code == 403
            assert (
                another.post(
                    "/pilot", data={"code": another_code}, follow_redirects=False
                ).status_code
                == 303
            )
            assert (
                another.post("/api/v1/applications/status", json=change).status_code
                == 404
            )
        assert client.cookies[SESSION_COOKIE] == browser_session

        response = client.post(
            "/api/v1/vacancies/review",
            json={
                "source": snapshot.source,
                "vacancy_id": "xyz",
                "generate": True,
                "facts": ["Создал отчёт с использованием SQL."],
            },
        )
        assert response.status_code == 200
        assert response.json()["requirements"][0]["evidence_ids"] == [0]
        assert (
            response.json()["draft"]["body"].count("Создал отчёт с использованием SQL.")
            == 1
        )
        assert client.post("/api/v1/subscription", json=criteria).status_code == 204
        digest = client.get("/digest").text
        rss_url = re.search(r"https://testserver/digest/rss/[\da-f-]+\.xml", digest)[0]
        rss = fromstring(client.get(rss_url).content)
        assert rss.findtext("./channel/item/title") == "Тестовая BI вакансия"
        assert (
            client.post(
                "/pilot/access", headers={"origin": "https://outside.test"}
            ).status_code
            == 403
        )
        recovery_page = client.post(
            "/pilot/access", headers={"origin": "https://testserver"}
        )
        assert recovery_page.headers["cache-control"] == "no-store"
        recovery = re.search(r'value="(r-[\w-]{32})"', recovery_page.text)[1]
        with TestClient(app, base_url="https://new-pilot.test") as moved:
            assert moved.get("/saved", follow_redirects=False).status_code == 303
            assert moved.post("/pilot", data={"code": code}).status_code == 403
            sign_in = moved.post(
                "/pilot", data={"code": recovery}, follow_redirects=False
            )
            assert sign_in.status_code == 303
            assert moved.cookies[SESSION_COOKIE] == browser_session
            assert 'value="applied" selected' in moved.get("/saved").text
            moved_rss = re.search(
                r"https://new-pilot.test/digest/rss/[\da-f-]+\.xml",
                moved.get("/digest").text,
            )[0]
            assert moved_rss.split("/rss/")[1] == rss_url.split("/rss/")[1]
            replacement_page = moved.post("/pilot/access")
            replacement = re.search(r'value="(r-[\w-]{32})"', replacement_page.text)[1]
            assert replacement != recovery
            assert moved.post("/pilot", data={"code": recovery}).status_code == 403
            assert (
                moved.post(
                    "/pilot", data={"code": replacement}, follow_redirects=False
                ).status_code
                == 303
            )
        assert client.delete("/api/v1/subscription").status_code == 204
        assert client.get(rss_url).status_code == 404
        assert client.post("/api/v1/subscription", json=criteria).status_code == 204
        rss_url = re.search(
            r"https://testserver/digest/rss/[\da-f-]+\.xml", client.get("/digest").text
        )[0]
        assert (
            publish_feed(
                snapshot.model_copy(update={"vacancies": []}), ["xyz"], complete=False
            )["unavailable"]
            == 1
        )
        assert not load_catalog()
        assert "Снята с публикации" in client.get("/saved").text
        report = report_metrics(only_pilot=True)
        assert report["pilot_participants"] == 2
        assert (
            report["sessions_with_application"]
            == report["self_reported_applications"]
            == 1
        )
        assert report["d7_return_rate"] is None
        with psycopg.connect(database_url()) as connection:
            connection.execute(
                "UPDATE search_results SET created_at = now() - interval '10 days' WHERE session_id = %s",
                (browser_session,),
            )
            connection.execute(
                """
                INSERT INTO search_results (result_id, session_id, ranking_version, created_at)
                VALUES (%s, %s, 'rules-v1', now() - interval '3 days')
                """,
                (uuid4(), browser_session),
            )
        assert report_metrics(only_pilot=True)["d7_return_rate"] == 1
        with TestClient(app, base_url="http://testserver") as unencrypted:
            assert unencrypted.get("/pilot", follow_redirects=False).status_code == 308
            assert unencrypted.post("/pilot", data={"code": code}).status_code == 400
        assert revoke_invite(code)
        assert client.post("/pilot", data={"code": replacement}).status_code == 403
        assert client.get(rss_url).status_code == 404
        assert client.get("/saved", follow_redirects=False).status_code == 303


def test_ranker_persists_candidate_and_activates_only_after_both_gates(
    isolated_postgres, monkeypatch
):
    initialize_database()
    positive = [0.58, 1.0] + [0.0] * (len(RANKING_FEATURES) - 2)
    negative = [0.60, 0.0] + [0.0] * (len(RANKING_FEATURES) - 2)
    pairs = [
        ranker.PreferencePair(UUID(int=session), positive, negative, 1)
        for session in range(8)
        for _ in range(5)
    ]
    monkeypatch.setattr(ranker, "load_pairs", lambda _: pairs)
    benchmark = {
        "semantic": True,
        "scores": {"feedback-v1": 0.80, "hybrid-v2": 0.85},
        "evaluations": {"feedback-v1": {"failed_empty_cases": 0}},
    }
    monkeypatch.setattr(evaluate, "evaluate_default", lambda _: benchmark)
    with psycopg.connect(database_url()) as connection:
        held = ranker.train(connection, activate=True)
        assert held["status"] == "trained" and not held["accepted"]
        assert ranker.active_ranker(connection) is None
        benchmark["scores"]["feedback-v1"] = 0.88
        deployed = ranker.train(connection, activate=True)
        assert deployed["status"] == "activated" and deployed["accepted"]
        assert ranker.active_ranker(connection).version == deployed["version"]
