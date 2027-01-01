import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from deilabs_bot import bot, db


class FakeBrowser:
    def is_connected(self):
        return True


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Fresh database and no real Firefox for every test."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "deilabs.sqlite3")
    db.init_db(force=True)
    launches = []

    @asynccontextmanager
    async def fake_shared_browser():
        launches.append(True)
        yield FakeBrowser()

    monkeypatch.setattr(bot, "shared_browser", fake_shared_browser)
    return launches


class FakeMessage:
    def __init__(self):
        self.texts = []

    async def reply_text(self, text, reply_markup=None):
        self.texts.append(text)

    async def reply_markdown(self, text, reply_markup=None):
        self.texts.append(text)


class FakeUser:
    def __init__(self, user_id=123, username="aidin", first_name="Aidin"):
        self.id = user_id
        self.username = username
        self.first_name = first_name


class FakeTGFile:
    def __init__(self, payload):
        self.payload = payload

    async def download_to_drive(self, custom_path):
        with open(custom_path, "w", encoding="utf-8") as f:
            json.dump(self.payload, f)


class FakeBot:
    def __init__(self, payload):
        self.payload = payload
        self.sent_messages = []

    async def get_file(self, file_id):
        return FakeTGFile(self.payload)

    async def send_message(self, chat_id, text, reply_markup=None):
        self.sent_messages.append((chat_id, text))


class FakeQuery:
    def __init__(self, user_id, data):
        self.from_user = FakeUser(user_id=user_id)
        self.data = data
        self.edits = []
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text, parse_mode=None, reply_markup=None):
        self.edits.append(text)


class ImmediateLoop:
    async def run_in_executor(self, executor, func):
        return func()


def _build_update_and_context(payload=None, user_id=123):
    msg = FakeMessage()
    user = FakeUser(user_id=user_id)
    doc = None
    if payload is not None:
        doc = SimpleNamespace(
            file_size=1024,
            file_name=f"auth_{user_id}.json",
            file_unique_id="ABC123",
            file_id="FILEID",
        )
    update = SimpleNamespace(
        effective_user=user,
        message=SimpleNamespace(
            reply_text=msg.reply_text,
            reply_markdown=msg.reply_markdown,
            document=doc,
        ),
    )
    update.message._collector = msg
    context = SimpleNamespace(bot=FakeBot(payload or {}), args=[])
    return update, context, msg


def _build_callback_update(user_id, data):
    query = FakeQuery(user_id=user_id, data=data)
    update = SimpleNamespace(callback_query=query, effective_user=query.from_user)
    context = SimpleNamespace(bot=FakeBot(payload={}), args=[])
    return update, context, query


def test_status_cmd_logs_and_updates(monkeypatch):
    update, context, msg = _build_update_and_context()
    calls = {"events": [], "current": []}

    monkeypatch.setattr(bot, "resolve_lab", lambda uid: "LAB-TEST")
    monkeypatch.setattr(bot, "run_status", lambda uid, lab: "You are already inside the lab.")
    monkeypatch.setattr(bot.asyncio, "get_running_loop", lambda: ImmediateLoop())
    monkeypatch.setattr(bot, "log_status_event", lambda **kwargs: calls["events"].append(kwargs))
    monkeypatch.setattr(bot, "update_current_status", lambda **kwargs: calls["current"].append(kwargs))

    asyncio.run(bot.status_cmd(update, context))

    assert msg.texts[0] == "Checking your current lab status..."
    assert "already inside" in msg.texts[1]
    assert calls["events"][0]["command"] == "status"
    assert calls["current"][0]["status"] == "inside"


def test_status_cmd_handles_runtime_error(monkeypatch):
    update, context, msg = _build_update_and_context(user_id=174325172)
    calls = {"events": []}

    monkeypatch.setattr(bot, "resolve_lab", lambda uid: "LAB-TEST")

    def _raise(_uid, _lab):
        raise RuntimeError("Page.goto: NS_ERROR_NET_INTERRUPT")

    monkeypatch.setattr(bot, "run_status", _raise)
    monkeypatch.setattr(bot.asyncio, "get_running_loop", lambda: ImmediateLoop())
    monkeypatch.setattr(bot, "log_status_event", lambda **kwargs: calls["events"].append(kwargs))

    asyncio.run(bot.status_cmd(update, context))

    assert "Temporary network error" in msg.texts[1]
    assert calls["events"][0]["command"] == "status"
    assert calls["events"][0]["success"] is False


def test_punch_cmd_logs_and_updates(monkeypatch):
    update, context, msg = _build_update_and_context()
    calls = {"events": [], "current": []}

    monkeypatch.setattr(bot, "resolve_lab", lambda uid: "LAB-PUNCH")
    monkeypatch.setattr(
        bot,
        "run_ensure_presence",
        lambda uid, lab: f"Presence logged successfully for lab: {lab}",
    )
    monkeypatch.setattr(bot.asyncio, "get_running_loop", lambda: ImmediateLoop())
    monkeypatch.setattr(bot, "log_status_event", lambda **kwargs: calls["events"].append(kwargs))
    monkeypatch.setattr(bot, "update_current_status", lambda **kwargs: calls["current"].append(kwargs))

    asyncio.run(bot.punch_cmd(update, context))

    assert "Ensuring presence in lab" in msg.texts[0]
    assert "Presence logged successfully" in msg.texts[1]
    assert calls["events"][0]["command"] == "punch"
    assert calls["events"][0]["success"] is True
    assert calls["current"][0]["status"] == "inside"
    assert calls["current"][0]["lab_name"] == "LAB-PUNCH"


def test_exit_cmd_logs_and_updates(monkeypatch):
    update, context, msg = _build_update_and_context()
    calls = {"events": [], "current": []}

    monkeypatch.setattr(bot, "resolve_lab", lambda uid: "LAB-EXIT")
    monkeypatch.setattr(bot, "run_exit", lambda uid, lab: "You have exited the lab.")
    monkeypatch.setattr(bot.asyncio, "get_running_loop", lambda: ImmediateLoop())
    monkeypatch.setattr(bot, "log_status_event", lambda **kwargs: calls["events"].append(kwargs))
    monkeypatch.setattr(bot, "update_current_status", lambda **kwargs: calls["current"].append(kwargs))

    asyncio.run(bot.exit_cmd(update, context))

    assert msg.texts[0] == "Trying to leave the lab..."
    assert msg.texts[1] == "You have exited the lab."
    assert calls["events"][0]["command"] == "exit"
    assert calls["events"][0]["success"] is True
    assert calls["current"][0]["status"] == "outside"
    assert calls["current"][0]["lab_name"] == ""


def test_upload_document_valid_session(monkeypatch, tmp_path):
    payload = {"cookies": [{"domain": ".dei.unipd.it"}]}
    update, context, msg = _build_update_and_context(payload=payload, user_id=999)

    monkeypatch.setattr(bot, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(bot, "AUTH_DIR", tmp_path / "auth")
    upload_calls = []
    monkeypatch.setattr(bot, "log_session_upload", lambda **kwargs: upload_calls.append(kwargs))

    asyncio.run(bot.upload_document(update, context))

    auth_file = tmp_path / "auth" / "auth_999.json"
    assert auth_file.exists()
    assert "Session updated successfully" in msg.texts[-1]
    assert len(upload_calls) == 1
    assert auth_file.stat().st_mode & 0o777 == 0o600
    assert list((tmp_path / "uploads" / "999").iterdir()) == []


def test_upload_document_rejects_invalid_session(monkeypatch, tmp_path):
    payload = {"cookies": [{"domain": ".example.com"}]}
    update, context, msg = _build_update_and_context(payload=payload, user_id=1001)

    monkeypatch.setattr(bot, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(bot, "AUTH_DIR", tmp_path / "auth")
    upload_calls = []
    monkeypatch.setattr(bot, "log_session_upload", lambda **kwargs: upload_calls.append(kwargs))

    asyncio.run(bot.upload_document(update, context))

    auth_file = tmp_path / "auth" / "auth_1001.json"
    assert not auth_file.exists()
    assert "does not look like a DeiLabs session" in msg.texts[-1]
    assert upload_calls == []


def test_morning_ping_job_sends_only_to_users_not_inside(monkeypatch):
    fake_bot = FakeBot(payload={})
    context = SimpleNamespace(bot=fake_bot)
    monkeypatch.setattr(bot, "get_known_users", lambda: {"10": "u10", "11": None})
    monkeypatch.setattr(bot, "_is_weekend_now", lambda: False)
    calls = []

    async def fake_auto(uid, username, browser=None):
        calls.append((uid, username))
        return "You are not in any lab."

    monkeypatch.setattr(bot, "_auto_status_update", fake_auto)
    monkeypatch.setattr(
        bot,
        "list_current_status_snapshot",
        lambda: [
            ("10", "u10", "inside", "LAB-I", "2026-02-07T09:00:00", "2026-02-07 09:00:01"),
            ("11", None, "outside", "", None, "2026-02-07 09:00:02"),
        ],
    )

    result = asyncio.run(bot.morning_ping_job(context))

    assert calls == [("11", None)]
    assert len(fake_bot.sent_messages) == 1
    assert fake_bot.sent_messages[0][0] == 11
    assert result["checked"] == 1
    assert result["skipped_inside"] == 1


def test_morning_ping_job_skips_everyone_on_weekend(monkeypatch):
    fake_bot = FakeBot(payload={})
    context = SimpleNamespace(bot=fake_bot)
    monkeypatch.setattr(bot, "get_known_users", lambda: {"10": "u10", "11": None})
    monkeypatch.setattr(bot, "_is_weekend_now", lambda: True)

    result = asyncio.run(bot.morning_ping_job(context))

    assert len(fake_bot.sent_messages) == 0
    assert result["checked"] == 0
    assert result["skipped_weekend"] == 2


def test_midday_status_job_calls_auto_update(monkeypatch):
    context = SimpleNamespace(bot=FakeBot(payload={}))
    monkeypatch.setattr(bot, "_is_auto_check_window_now", lambda: True)
    monkeypatch.setattr(bot, "get_known_users", lambda: {"20": "u20", "21": None})
    monkeypatch.setattr(
        bot,
        "list_current_status_snapshot",
        lambda: [("20", "u20", "inside", "LAB-I", "2026-02-07T09:00:00", "2026-02-07 09:00:01")],
    )
    calls = []

    async def fake_auto(uid, username, browser=None):
        calls.append((uid, username))
        return "You are not in any lab."

    monkeypatch.setattr(bot, "_auto_status_update", fake_auto)
    result = asyncio.run(bot.midday_status_job(context))

    assert calls == [("21", None)]
    assert result["checked"] == 1
    assert result["skipped_inside"] == 1


def test_midday_status_job_skips_outside_window(monkeypatch):
    context = SimpleNamespace(bot=FakeBot(payload={}))
    monkeypatch.setattr(bot, "_is_auto_check_window_now", lambda: False)
    monkeypatch.setattr(bot, "get_known_users", lambda: {"20": "u20", "21": None})
    calls = []

    async def fake_auto(uid, username, browser=None):
        calls.append((uid, username))
        return "You are not in any lab."

    monkeypatch.setattr(bot, "_auto_status_update", fake_auto)
    result = asyncio.run(bot.midday_status_job(context))

    assert result["total"] == 2
    assert result["checked"] == 0
    assert calls == []


def test_weekday_hourly_status_job_runs_on_weekday(monkeypatch):
    context = SimpleNamespace(bot=FakeBot(payload={}))
    monkeypatch.setattr(bot, "_is_weekend_now", lambda: False)
    monkeypatch.setattr(bot, "_is_auto_check_window_now", lambda: True)

    async def fake_runner(_telegram_bot):
        return {"total": 2, "checked": 2}

    monkeypatch.setattr(bot, "_run_status_checks_for_known_users", fake_runner)
    result = asyncio.run(bot.weekday_hourly_status_job(context))

    assert result["total"] == 2
    assert result["checked"] == 2
    assert result["skipped_weekend"] == 0
    assert result["skipped_window"] == 0


def test_weekday_hourly_status_job_skips_on_weekend(monkeypatch):
    context = SimpleNamespace(bot=FakeBot(payload={}))
    monkeypatch.setattr(bot, "_is_weekend_now", lambda: True)
    monkeypatch.setattr(bot, "get_known_users", lambda: {"20": "u20", "21": None})
    run_calls = []
    log_calls = []

    async def fake_runner(_telegram_bot):
        run_calls.append(True)
        return {"total": 2, "checked": 2}

    monkeypatch.setattr(bot, "_run_status_checks_for_known_users", fake_runner)
    monkeypatch.setattr(bot.Logger, "log", lambda *args, **kwargs: log_calls.append((args, kwargs)))
    result = asyncio.run(bot.weekday_hourly_status_job(context))

    assert result["total"] == 2
    assert result["checked"] == 0
    assert result["skipped_weekend"] == 2
    assert result["skipped_window"] == 0
    assert run_calls == []
    assert log_calls


def test_weekday_hourly_status_job_skips_outside_window(monkeypatch):
    context = SimpleNamespace(bot=FakeBot(payload={}))
    monkeypatch.setattr(bot, "_is_weekend_now", lambda: False)
    monkeypatch.setattr(bot, "_is_auto_check_window_now", lambda: False)
    monkeypatch.setattr(bot, "get_known_users", lambda: {"20": "u20"})
    run_calls = []

    async def fake_runner(_telegram_bot):
        run_calls.append(True)
        return {"total": 1, "checked": 1}

    monkeypatch.setattr(bot, "_run_status_checks_for_known_users", fake_runner)
    result = asyncio.run(bot.weekday_hourly_status_job(context))

    assert result["total"] == 1
    assert result["checked"] == 0
    assert result["skipped_weekend"] == 0
    assert result["skipped_window"] == 1
    assert run_calls == []


def test_admin_cmd_requires_authorization(monkeypatch):
    update, context, msg = _build_update_and_context(user_id=50)
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {"1"})

    asyncio.run(bot.admin_cmd(update, context))

    assert msg.texts[-1] == "Not authorized."


def test_broadcast_cmd_requires_authorization(monkeypatch):
    update, context, msg = _build_update_and_context(user_id=50)
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {"1"})

    asyncio.run(bot.broadcast_cmd(update, context))

    assert msg.texts[-1] == "Not authorized."


def test_broadcast_cmd_requires_message(monkeypatch):
    update, context, msg = _build_update_and_context(user_id=1)
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {"1"})
    context.args = []

    asyncio.run(bot.broadcast_cmd(update, context))

    assert msg.texts[-1] == "Usage: /broadcast <message>"


def test_broadcast_cmd_sends_to_known_users(monkeypatch):
    update, context, msg = _build_update_and_context(user_id=1)
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {"1"})
    monkeypatch.setattr(bot, "get_known_users", lambda: {"10": "u10", "11": None, "x": "bad"})
    context.args = ["Maintenance", "at", "13:30"]

    asyncio.run(bot.broadcast_cmd(update, context))

    assert len(context.bot.sent_messages) == 2
    assert context.bot.sent_messages[0][0] == 10
    assert context.bot.sent_messages[1][0] == 11
    assert context.bot.sent_messages[0][1].startswith("[Admin message]\nMaintenance at 13:30")
    assert "Broadcast completed." in msg.texts[-1]
    assert "sent=2" in msg.texts[-1]
    assert "skipped=1" in msg.texts[-1]


def test_admin_action_ping(monkeypatch):
    update, context, query = _build_callback_update(user_id=1, data="admin:ping")
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {"1"})

    async def fake_ping(_context):
        return {"total": 3, "sent": 3, "failed": 0, "skipped": 0}

    monkeypatch.setattr(bot, "morning_ping_job", fake_ping)
    asyncio.run(bot.admin_action_button(update, context))

    assert "Reminder sent." in query.edits[-1]


def test_admin_action_status_table(monkeypatch):
    update, context, query = _build_callback_update(user_id=1, data="admin:status")
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {"1"})
    monkeypatch.setattr(
        bot,
        "list_current_status_snapshot",
        lambda: [("10", "u10", "inside", "LAB-A", "2026-02-07T09:00:00", "2026-02-07 09:00:01")],
    )

    asyncio.run(bot.admin_action_button(update, context))

    assert "Current status snapshot" in query.edits[-1]
    assert "LAB-A" in query.edits[-1]
    assert "filter=all" in query.edits[-1]


def test_admin_action_status_filter_and_pagination(monkeypatch):
    update, context, query = _build_callback_update(user_id=1, data="adminstatus:inside:0")
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", {"1"})
    monkeypatch.setattr(bot, "STATUS_PAGE_SIZE", 1)
    monkeypatch.setattr(
        bot,
        "list_current_status_snapshot",
        lambda: [
            ("10", "u10", "inside", "LAB-I", "2026-02-07T09:00:00", "2026-02-07 09:00:01"),
            ("20", "u20", "outside", "LAB-O", None, "2026-02-07 09:00:02"),
        ],
    )

    asyncio.run(bot.admin_action_button(update, context))

    assert "filter=inside" in query.edits[-1]
    assert "total=1" in query.edits[-1]
    assert "LAB-I" in query.edits[-1]
    assert "LAB-O" not in query.edits[-1]


def _fake_status(monkeypatch, results):
    """Make automatic checks return results[uid]; return the list of checked uids."""
    checked = []

    class FakeClient:
        def __init__(self, config, browser=None):
            self.uid = config.user_id

        async def get_status_async(self):
            checked.append(self.uid)
            result = results[self.uid]
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(bot, "DeilabsClient", FakeClient)
    monkeypatch.setattr(bot, "get_known_users", lambda: {uid: f"u{uid}" for uid in results})
    monkeypatch.setattr(bot, "_is_auto_check_window_now", lambda: True)
    monkeypatch.setattr(bot, "_is_weekend_now", lambda: False)
    return checked


def test_round_uses_one_browser(monkeypatch, isolated):
    checked = _fake_status(monkeypatch, {str(i): "You are not in any lab." for i in range(1, 6)})
    asyncio.run(bot.midday_status_job(SimpleNamespace(bot=FakeBot({}))))
    assert len(checked) == 5
    assert len(isolated) == 1


def test_round_starts_no_browser_when_everyone_is_inside(monkeypatch, isolated):
    checked = _fake_status(monkeypatch, {"1": "You are already inside the lab."})
    context = SimpleNamespace(bot=FakeBot({}))
    asyncio.run(bot.midday_status_job(context))
    asyncio.run(bot.midday_status_job(context))
    assert checked == ["1"]
    assert len(isolated) == 1


def test_expired_session_is_notified_once_and_checks_pause(monkeypatch):
    checked = _fake_status(
        monkeypatch, {"1": "Session expired: please login again", "2": "You are not in any lab."}
    )
    context = SimpleNamespace(bot=FakeBot({}))
    for _ in range(3):
        asyncio.run(bot.midday_status_job(context))

    assert [chat for chat, _ in context.bot.sent_messages] == [1]
    assert "session has expired" in context.bot.sent_messages[0][1]
    assert checked == ["1", "2", "2", "2"]

    bot.reset_all_statuses()
    states = {row[0]: row[2] for row in db.list_current_status_snapshot()}
    assert states == {"1": "unknown", "2": "outside"}


def test_expired_session_resumes_after_upload(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(bot, "AUTH_DIR", tmp_path / "auth")
    db.add_session_alert("999")
    update, context, _ = _build_update_and_context({"cookies": [{"domain": "dei.unipd.it"}]}, 999)
    asyncio.run(bot.upload_document(update, context))
    assert db.list_session_alerts() == set()


def test_expired_alert_is_retried_when_telegram_fails(monkeypatch):
    _fake_status(monkeypatch, {"1": "Session expired: please login again"})
    context = SimpleNamespace(bot=FakeBot({}))
    working_send = context.bot.send_message

    async def broken_send(**_kwargs):
        raise RuntimeError("telegram down")

    context.bot.send_message = broken_send
    asyncio.run(bot.midday_status_job(context))
    context.bot.send_message = working_send
    asyncio.run(bot.midday_status_job(context))
    assert len(context.bot.sent_messages) == 1


def test_network_errors_do_not_look_like_an_expired_session(monkeypatch):
    checked = _fake_status(monkeypatch, {"1": RuntimeError("Page.goto: Timeout 8000ms exceeded")})
    context = SimpleNamespace(bot=FakeBot({}))
    asyncio.run(bot.midday_status_job(context))
    asyncio.run(bot.midday_status_job(context))
    assert checked == ["1", "1"]
    assert context.bot.sent_messages == []


def test_reminder_is_sent_even_if_the_browser_cannot_start(monkeypatch):
    _fake_status(monkeypatch, {"1": RuntimeError("no browser")})

    @asynccontextmanager
    async def broken_browser():
        raise RuntimeError("cannot launch")
        yield

    monkeypatch.setattr(bot, "shared_browser", broken_browser)
    context = SimpleNamespace(bot=FakeBot({}))
    result = asyncio.run(bot.morning_ping_job(context))
    assert result["sent"] == 1


def test_who_lists_people_by_lab(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "AUTH_DIR", tmp_path)
    (tmp_path / "auth_123.json").write_text("{}")
    now = bot.datetime.now(bot.timezone.utc).isoformat()
    db.set_last_check(now)
    db.update_current_status("1", "alice", "inside", "LAB-B", now)
    db.update_current_status("2", "bob", "inside", "LAB-A", now)
    db.update_current_status("3", "carol", "outside", "", None)
    update, context, msg = _build_update_and_context()

    asyncio.run(bot.who_cmd(update, context))

    text = msg.texts[-1]
    assert "In the lab today (2)" in text
    assert text.index("LAB-A") < text.index("bob") < text.index("LAB-B") < text.index("alice")
    assert "carol" not in text
    assert "out of date" not in text


def test_who_is_refused_to_strangers(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "AUTH_DIR", tmp_path)
    monkeypatch.setattr(bot, "ADMIN_USER_IDS", set())
    db.update_current_status("1", "alice", "inside", "LAB-B", None)
    update, context, msg = _build_update_and_context(user_id=666)
    asyncio.run(bot.who_cmd(update, context))
    assert "alice" not in msg.texts[-1]


def test_start_and_login_show_the_real_file_name():
    update, context, msg = _build_update_and_context(user_id=42)
    update.effective_user.first_name = "Test_name"
    asyncio.run(bot.start(update, context))
    asyncio.run(bot.login_info(update, context))
    for text in msg.texts:
        assert "auth_42.json" in text
        assert "{uid}" not in text
    assert "Test\\_name" in msg.texts[0]
