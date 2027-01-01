import sqlite3

from deilabs_bot import db


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {row[0] for row in rows}


def test_init_db_creates_expected_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deilabs.sqlite3")
    monkeypatch.setattr(db, "_INITIALIZED", False)

    db.init_db(force=True)

    with sqlite3.connect(db.DB_PATH) as conn:
        tables = _tables(conn)

    assert "session_uploads" in tables
    assert "status_events" in tables
    assert "current_status" in tables


def test_log_session_upload_persists_row(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deilabs.sqlite3")
    monkeypatch.setattr(db, "_INITIALIZED", False)
    db.init_db(force=True)

    db.log_session_upload("123", "aidin", "/tmp/a.json", "auth/auth_123.json")

    with sqlite3.connect(db.DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id, username, source_path, stored_path FROM session_uploads"
        ).fetchone()

    assert row == ("123", "aidin", "/tmp/a.json", "auth/auth_123.json")


def test_update_current_status_upsert_and_reset(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deilabs.sqlite3")
    monkeypatch.setattr(db, "_INITIALIZED", False)
    db.init_db(force=True)

    db.update_current_status(
        user_id="1",
        username="alice",
        status="inside",
        lab_name="LAB-A",
        last_entered_at="2026-02-07T09:00:00+00:00",
    )
    db.update_current_status(
        user_id="1",
        username="alice_2",
        status="outside",
        lab_name="",
        last_entered_at=None,
    )

    with sqlite3.connect(db.DB_PATH) as conn:
        row = conn.execute(
            "SELECT user_id, username, status, lab_name, last_entered_at FROM current_status"
        ).fetchone()
    assert row == ("1", "alice_2", "outside", "", None)

    db.reset_all_statuses()
    with sqlite3.connect(db.DB_PATH) as conn:
        row_after = conn.execute(
            "SELECT status, lab_name, last_entered_at FROM current_status WHERE user_id = '1'"
        ).fetchone()
    assert row_after == ("outside", None, None)


def test_update_current_status_preserves_entered_until_state_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deilabs.sqlite3")
    monkeypatch.setattr(db, "_INITIALIZED", False)
    db.init_db(force=True)

    first_entered = "2026-02-07T09:00:00+00:00"
    second_entered = "2026-02-07T10:00:00+00:00"
    third_entered = "2026-02-07T11:00:00+00:00"

    db.update_current_status("1", "alice", "inside", "LAB-A", first_entered)
    db.update_current_status("1", "alice", "inside", "LAB-A", second_entered)

    with sqlite3.connect(db.DB_PATH) as conn:
        row_inside = conn.execute(
            "SELECT status, last_entered_at FROM current_status WHERE user_id = '1'"
        ).fetchone()
    assert row_inside == ("inside", first_entered)

    db.update_current_status("1", "alice", "unknown", "", None)
    with sqlite3.connect(db.DB_PATH) as conn:
        row_unknown = conn.execute(
            "SELECT status, last_entered_at FROM current_status WHERE user_id = '1'"
        ).fetchone()
    assert row_unknown == ("unknown", first_entered)

    db.update_current_status("1", "alice", "inside", "LAB-A", third_entered)
    with sqlite3.connect(db.DB_PATH) as conn:
        row_reentered = conn.execute(
            "SELECT status, last_entered_at FROM current_status WHERE user_id = '1'"
        ).fetchone()
    assert row_reentered == ("inside", third_entered)

    db.update_current_status("1", "alice", "outside", "", None)
    with sqlite3.connect(db.DB_PATH) as conn:
        row_outside = conn.execute(
            "SELECT status, last_entered_at FROM current_status WHERE user_id = '1'"
        ).fetchone()
    assert row_outside == ("outside", None)


def test_list_current_status_users(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deilabs.sqlite3")
    monkeypatch.setattr(db, "_INITIALIZED", False)
    db.init_db(force=True)

    db.update_current_status("10", "user10", "outside", None, None)
    db.update_current_status("20", None, "unknown", None, None)

    users = set(db.list_current_status_users())
    assert ("10", "user10") in users
    assert ("20", None) in users


def test_reset_stale_inside_only_touches_previous_days(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deilabs.sqlite3")
    db.init_db(force=True)
    db.update_current_status("1", "old", "inside", "LAB", "2026-12-22T09:00:00.5+00:00")
    db.update_current_status("2", "new", "inside", "LAB", "2026-12-23T08:00:00.5+00:00")

    assert db.reset_stale_inside("2026-12-22T23:00:00+00:00") == 1
    assert {row[1]: row[2] for row in db.list_current_status_snapshot()} == {
        "old": "outside",
        "new": "inside",
    }
