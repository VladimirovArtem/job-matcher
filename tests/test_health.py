from fastapi.testclient import TestClient

from app.main import app


def test_liveness_without_database(monkeypatch):
    monkeypatch.delenv("JOB_MATCHER_DATABASE_URL", raising=False)
    with TestClient(app) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_requires_database(monkeypatch):
    monkeypatch.delenv("JOB_MATCHER_DATABASE_URL", raising=False)
    with TestClient(app) as client:
        response = client.get("/readyz")

    assert response.status_code == 503
    assert response.json() == {"detail": "Database is not configured"}
