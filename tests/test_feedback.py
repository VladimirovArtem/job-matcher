from uuid import uuid4

from fastapi.testclient import TestClient

from app import web
from app.engagement import FeedbackConflict, UnknownImpression
from app.main import app


def event(action: str = "save", **fields) -> dict:
    return {
        "result_id": str(uuid4()),
        "action_id": str(uuid4()),
        "source": "fixture",
        "external_id": "fixture-remote-bi",
        "action": action,
        **fields,
    }


def test_feedback_requires_valid_reason_and_browser_session(monkeypatch):
    def must_not_record(*_):
        raise AssertionError("Invalid or unowned input reached storage")

    monkeypatch.setattr(web, "record_feedback", must_not_record)
    with TestClient(app) as client:
        assert client.post("/api/v1/feedback", json=event("dismiss")).status_code == 422
        assert (
            client.post("/api/v1/feedback", json=event(reason="salary")).status_code
            == 422
        )
        assert client.post("/api/v1/feedback", json=event()).status_code == 404


def test_feedback_maps_storage_results_to_http_status(monkeypatch):
    def record(session_id, feedback):
        assert str(session_id) == session
        if feedback.action == "dismiss":
            raise UnknownImpression
        if feedback.action == "restore":
            raise FeedbackConflict

    session = str(uuid4())
    monkeypatch.setattr(web, "record_feedback", record)
    with TestClient(app) as client:
        client.cookies.set(web.SESSION_COOKIE, session)
        assert client.post("/api/v1/feedback", json=event()).status_code == 204
        assert (
            client.post(
                "/api/v1/feedback", json=event("dismiss", reason="salary")
            ).status_code
            == 404
        )
        assert client.post("/api/v1/feedback", json=event("restore")).status_code == 409
