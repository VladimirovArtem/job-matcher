from datetime import UTC, datetime, timedelta

import pytest

from app import trudvsem
from app.monitoring import CatalogRun, state_for
from app.refresh import RefreshFailed, collect_snapshot


def test_detail_only_accepts_confirmed_absence(monkeypatch):
    url = "https://trudvsem.ru/vacancy/card/company-1/vacancy-2"

    def fake_payload(request_url):
        assert request_url == f"{trudvsem.ENDPOINT}/vacancy/company-1/vacancy-2"
        return {"status": "200", "meta": {"total": "0"}}

    monkeypatch.setattr(trudvsem, "fetch_payload", fake_payload)
    assert trudvsem.is_available(url, "vacancy-2") is False
    with pytest.raises(ValueError, match="invalid original vacancy URL"):
        trudvsem.is_available(
            "https://another.example/vacancy/card/company-1/vacancy-2", "vacancy-2"
        )

    monkeypatch.setattr(trudvsem, "fetch_payload", lambda _: {"meta": {"total": "1"}})
    with pytest.raises(ValueError, match="unexpected vacancy detail response"):
        trudvsem.is_available(url, "vacancy-2")


def test_snapshot_refuses_partial_pages(monkeypatch):
    report = {"queries": {"аналитик данных": {"may_be_incomplete": True}}}
    monkeypatch.setattr(trudvsem, "audit", lambda *_, **_kwargs: (report, []))

    with pytest.raises(RefreshFailed, match="incomplete"):
        collect_snapshot(datetime(2026, 11, 29, tzinfo=UTC))


def test_status_marks_missed_sync_as_stale():
    now = datetime(2026, 11, 29, tzinfo=UTC)
    latest = CatalogRun(
        started_at=now - timedelta(hours=38),
        finished_at=now - timedelta(hours=37),
        status="success",
        error_code=None,
        scanned=1,
        imported=1,
        checked=0,
        unavailable=0,
    )

    assert state_for(None, now) == "waiting"
    assert state_for(latest, now) == "stale"
    assert state_for(latest, now, interval=172800) == "success"
