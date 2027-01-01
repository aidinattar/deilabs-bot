from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("flask")

import deilabs_bot.presence as presence
import deilabs_bot.web as web

NOW = datetime(2026, 12, 14, 11, 0, tzinfo=timezone.utc)
ROWS = [
    ("111222", "alice", "inside", "LAB-A", "2026-12-14T08:12:00+00:00", "2026-12-14 08:12:01"),
    ("222333", "bob", "outside", "", None, "2026-12-14 09:00:02"),
    ("333444", None, "unknown", "", None, "2026-12-14 09:00:03"),
]


def _client(monkeypatch, last_check):
    monkeypatch.setattr(presence, "list_current_status_snapshot", lambda: ROWS)
    monkeypatch.setattr(presence, "get_last_check", lambda: last_check)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(web, "datetime", FixedDatetime)
    return web.create_app().test_client()


def test_index_shows_people_in_local_time_without_ids(monkeypatch):
    client = _client(monkeypatch, (NOW - timedelta(minutes=5)).isoformat())
    html = client.get("/").get_data(as_text=True)

    assert "LAB-A" in html
    assert "since 09:12" in html  # 08:12 UTC in Rome
    assert "Status unknown (1)" in html
    assert "Not in the lab (1)" in html
    assert "Unnamed user" in html
    assert "stopped updating" not in html
    for row in ROWS:
        assert row[0] not in html


@pytest.mark.parametrize("last_check", [None, (NOW - timedelta(hours=2)).isoformat()])
def test_index_warns_when_data_is_old(monkeypatch, last_check):
    html = _client(monkeypatch, last_check).get("/").get_data(as_text=True)
    assert "stopped updating" in html


def test_api_status_payload(monkeypatch):
    client = _client(monkeypatch, NOW.isoformat())
    payload = client.get("/api/status").get_json()

    assert [p["name"] for p in payload["inside"]] == ["alice"]
    assert [p["name"] for p in payload["outside"]] == ["bob"]
    assert len(payload["unknown"]) == 1
    assert payload["stale"] is False
    assert "111222" not in str(payload)


def test_people_from_previous_days_are_not_in_the_lab_today(monkeypatch):
    client = _client(monkeypatch, None)
    old = ("1", "alice", "inside", "LAB-A", "2026-12-13T08:12:00+00:00", "2026-12-13 08:12:01")
    monkeypatch.setattr(presence, "list_current_status_snapshot", lambda: [old])
    payload = client.get("/api/status").get_json()
    assert payload["inside"] == []
    assert [p["name"] for p in payload["outside"]] == ["alice"]
