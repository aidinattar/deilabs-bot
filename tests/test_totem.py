import json
import subprocess
import sys
from datetime import datetime, timedelta

import pytest

pytest.importorskip("rich")
pytest.importorskip("segno")

from deilabs_bot import totem

NOW = datetime(2027, 1, 7, 9, 14, tzinfo=totem.TIMEZONE)
SIZES = [(120, 38), (67, 68), (80, 24), (40, 12), (20, 6)]


def _status(inside=3, total=5, **extra):
    people = [{"name": f"user{i}", "lab": "LAB-A" if i % 2 else "LAB-B", "since": "08:42"} for i in range(total)]
    payload = {"inside": people[:inside], "outside": people[inside:], "unknown": [],
               "stale": False, "last_check": "09:12"}
    return totem.parse_status({**payload, **extra})


def _text(snapshot, now=NOW, size=(120, 38), bot="some_bot"):
    return "\n".join(line.plain for line in totem.draw(snapshot, now, *size, bot))


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("inside", [0, 3, 60])
@pytest.mark.parametrize("bot", ["", "a_bot_with_a_really_long_user_name"])
def test_drawing_always_fits_the_screen(size, inside, bot):
    for data in (None, _status(inside, max(5, inside))):
        lines = totem.draw(totem.Snapshot(data, NOW if data else None), NOW, *size, bot)
        assert len(lines) == size[1]
        assert max(line.cell_len for line in lines) <= size[0]


@pytest.mark.parametrize("size", [(120, 38), (67, 68)])
@pytest.mark.parametrize("length, people", [(9, 5), (15, 5)])
def test_names_are_large_on_a_full_hd_screen(size, length, people):
    names = [str(i) * length for i in range(people)]
    inside = [{"name": name, "lab": "LAB", "since": "08:42"} for name in names]
    status = totem.parse_status({"inside": inside, "outside": [], "unknown": []})
    text = _text(totem.Snapshot(status, NOW), size=size)
    assert "● 000" not in text
    assert text.count("08:42") == people


def test_list_becomes_compact_when_large_names_do_not_fit():
    assert "● user0" in _text(totem.Snapshot(_status(30, 30), NOW), size=(67, 68))


def test_shows_people_and_only_counts_the_missing(monkeypatch):
    monkeypatch.setattr(totem, "LARGE_NAME_LAYOUTS", ())
    text = _text(totem.Snapshot(_status(), NOW))
    assert "3 of 5" in text
    assert "user0" in text and "user2" in text
    assert "user3" not in text and "user4" not in text
    assert "Live: last check 09:12" in text


def test_long_list_reports_how_many_are_hidden():
    text = _text(totem.Snapshot(_status(60, 60), NOW))
    hidden = int(text.split(" more")[0].split("and ")[-1])
    assert text.count("● user") + hidden == 60


def test_says_when_data_cannot_be_trusted(monkeypatch):
    monkeypatch.setattr(totem, "LARGE_NAME_LAYOUTS", ())
    assert "Waiting for the server" in _text(totem.Snapshot())
    assert "Bot not updating" in _text(totem.Snapshot(_status(stale=True), NOW))
    offline = _text(totem.Snapshot(_status(), NOW - timedelta(minutes=10)))
    assert "Offline: data from 07/01 09:04" in offline
    assert "user0" in offline


def test_yesterdays_people_are_not_shown_as_today(monkeypatch):
    monkeypatch.setattr(totem, "LARGE_NAME_LAYOUTS", ())
    text = _text(totem.Snapshot(_status(), NOW - timedelta(days=1)))
    assert "user0" not in text
    assert "Offline" in text


def test_control_codes_from_the_server_are_dropped():
    person = {"name": "eve\x1b[2J", "lab": "LAB\x9b\n\r", "since": "08:00"}
    status = totem.parse_status({"inside": [person], "outside": [], "unknown": []})
    assert status["labs"] == [("LAB", [("eve[2J", "08:00")])]


@pytest.mark.parametrize("payload", [None, [], {}, {"inside": "x", "outside": [], "unknown": []}])
def test_unexpected_answers_are_rejected(payload):
    with pytest.raises(ValueError):
        totem.parse_status(json.loads(json.dumps(payload)))


def test_opening_hours():
    assert totem.is_open(NOW)
    assert not totem.is_open(NOW.replace(hour=20))
    assert not totem.is_open(NOW.replace(day=9))  # Saturday


def test_runs_without_playwright_telegram_and_flask():
    code = (
        "import sys\n"
        "for name in ('playwright', 'telegram', 'flask'): sys.modules[name] = None\n"
        "import deilabs_bot.totem"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
