from io import StringIO
from json import dumps
from pathlib import Path

import pytest

from app.internship_import import read_snapshots

SAMPLE = Path(__file__).resolve().parents[1] / "data/internships.manual.example.json"


def test_manual_example_inherits_source_and_check_time():
    with SAMPLE.open(encoding="utf-8") as stream:
        (snapshot,) = read_snapshots(stream)
    (internship,) = snapshot.internships
    assert (internship.source, internship.brand) == ("ozon", "ozon_bank")
    assert internship.external_id == "139837712"
    assert internship.checked_at == snapshot.checked_at
    assert internship.status == "unverified"
    assert snapshot.complete is False


def test_manual_empty_complete_audit_is_distinct_from_partial():
    checked_at = "2026-01-01T10:00:00+03:00"
    snapshots = [
        {
            "source": "avito",
            "checked_at": checked_at,
            "complete": True,
            "internships": [],
        },
        {"source": "vk", "checked_at": checked_at, "internships": []},
    ]
    avito, vk = read_snapshots(StringIO(dumps({"snapshots": snapshots})))
    assert avito.complete is True
    assert vk.complete is False


@pytest.mark.parametrize(
    ("updates", "error"),
    [
        ({"checked_at": "2099-01-01T00:00:00Z"}, "future"),
        ({"checked_at": "2026-01-01T10:00:00"}, "timezone"),
        ({"complete": "false"}, "boolean"),
        ({"source": "ozon_bank"}, "unknown internship source"),
    ],
)
def test_manual_snapshot_rejects_ambiguous_checks(updates, error):
    snapshot = {
        "source": "ozon",
        "checked_at": "2026-01-01T00:00:00Z",
        "internships": [],
    } | updates
    with pytest.raises(ValueError, match=error):
        read_snapshots(StringIO(dumps({"snapshots": [snapshot]})))
