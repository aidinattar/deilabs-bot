import os
import re
import json
import shutil
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timezone, time, timedelta
from functools import partial
from typing import Dict, Optional, Tuple
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ReplyKeyboardMarkup,
)
from telegram.error import Forbidden
from telegram.helpers import escape_markdown

from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

from .config import DeilabsConfig, LAB_IN_OUT_URL
from .client import DeilabsClient, shared_browser
from .logger import Logger
from .labs   import LAB_CHOICES, LABS_PER_PAGE
from .prefs import load_prefs, get_lab_for_user, set_lab_for_user, resolve_lab
from .presence import check_interval_minutes, group_by_lab, load_presence
from .paths import AUTH_DIR as DEFAULT_AUTH_DIR, UPLOADS_DIR as DEFAULT_UPLOADS_DIR
from .db import (
    init_db,
    log_session_upload,
    log_status_event,
    update_current_status,
    list_current_status_users,
    list_current_status_snapshot,
    reset_all_statuses,
    reset_stale_inside,
    add_session_alert,
    clear_session_alert,
    list_session_alerts,
    set_last_check,
)

UPLOADS_DIR = DEFAULT_UPLOADS_DIR
AUTH_DIR = DEFAULT_AUTH_DIR
SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
BOT_TIMEZONE = ZoneInfo(os.getenv("BOT_TIMEZONE", "Europe/Rome"))
ADMIN_USER_IDS = {
    uid.strip() for uid in os.getenv("ADMIN_USER_IDS", "").split(",") if uid.strip()
}
STATUS_FILTERS = {"all", "inside", "outside", "unknown"}
try:
    STATUS_PAGE_SIZE = max(1, int(os.getenv("ADMIN_STATUS_PAGE_SIZE", "10")))
except ValueError:
    STATUS_PAGE_SIZE = 10
STATUS_CHECK_INTERVAL_MINUTES = check_interval_minutes()

AUTO_CHECK_START_MINUTES = 7 * 60 + 30
AUTO_CHECK_END_MINUTES = 20 * 60

init_db()


def get_known_users() -> Dict[str, Optional[str]]:
    """Return mapping of user_id -> last known username."""
    known: Dict[str, Optional[str]] = {}
    for uid, username in list_current_status_users():
        known[uid] = username

    prefs = load_prefs()
    for uid in prefs.keys():
        known.setdefault(uid, None)

    return known


def _is_admin(user_id: str) -> bool:
    return user_id in ADMIN_USER_IDS


def _build_admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Send 10:00 Reminder", callback_data="admin:ping")],
            [InlineKeyboardButton("Run Status Check Now", callback_data="admin:check")],
            [InlineKeyboardButton("Reset All to Outside", callback_data="admin:reset")],
            [InlineKeyboardButton("View Current Status", callback_data="admin:status")],
        ]
    )


def _format_status_table(
    rows: list[tuple[str, Optional[str], str, Optional[str], Optional[str], str]],
    start_index: int = 1,
) -> str:
    if not rows:
        return "No users found in current_status."

    lines = []
    for idx, (uid, username, status, lab_name, entered_at, updated_at) in enumerate(rows, start=start_index):
        lines.append(
            "\n".join(
                [
                    f"{idx}. uid={uid}",
                    f"   user={username or '-'}",
                    f"   state={status or '-'}",
                    f"   lab={lab_name or '-'}",
                    f"   entered={entered_at or '-'}",
                    f"   updated={updated_at or '-'}",
                ]
            )
        )

    return "\n\n".join(lines)


def _slice_status_rows(
    rows: list[tuple[str, Optional[str], str, Optional[str], Optional[str], str]],
    state_filter: str,
    page: int,
) -> tuple[list[tuple[str, Optional[str], str, Optional[str], Optional[str], str]], int, int, int, str]:
    normalized_filter = state_filter if state_filter in STATUS_FILTERS else "all"
    if normalized_filter == "all":
        filtered = rows[:]
    else:
        filtered = [row for row in rows if row[2] == normalized_filter]

    filtered.sort(key=lambda row: (row[5] or "", row[0]), reverse=True)
    total = len(filtered)
    max_page = max(0, (total - 1) // STATUS_PAGE_SIZE)
    page = max(0, min(page, max_page))
    start = page * STATUS_PAGE_SIZE
    end = start + STATUS_PAGE_SIZE
    return filtered[start:end], page, max_page, total, normalized_filter


def _build_status_keyboard(state_filter: str, page: int, max_page: int) -> InlineKeyboardMarkup:
    current_filter = state_filter if state_filter in STATUS_FILTERS else "all"
    buttons = [
        [
            InlineKeyboardButton(
                f"{name.upper()}{'*' if name == current_filter else ''}",
                callback_data=f"adminstatus:{name}:0",
            )
            for name in ("all", "inside", "outside", "unknown")
        ]
    ]
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("Prev", callback_data=f"adminstatus:{current_filter}:{page-1}"))
    if page < max_page:
        nav_row.append(InlineKeyboardButton("Next", callback_data=f"adminstatus:{current_filter}:{page+1}"))
    if nav_row:
        buttons.append(nav_row)
    buttons.append([InlineKeyboardButton("Back", callback_data="admin:menu")])
    return InlineKeyboardMarkup(buttons)


def _timestamp() -> str:
    """UTC timestamp for audit file naming."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _is_weekend_now() -> bool:
    """Return True when current BOT_TIMEZONE day is Saturday or Sunday."""
    return datetime.now(BOT_TIMEZONE).weekday() >= 5


def _is_auto_check_window_now() -> bool:
    """Return True only on weekdays between 07:30 and 20:00 (BOT_TIMEZONE)."""
    if _is_weekend_now():
        return False

    now = datetime.now(BOT_TIMEZONE)
    minute_of_day = now.hour * 60 + now.minute
    return AUTO_CHECK_START_MINUTES <= minute_of_day <= AUTO_CHECK_END_MINUTES


def _seconds_until_next_hour() -> float:
    """Return the delay in seconds before the next top-of-hour boundary."""
    now = datetime.now(BOT_TIMEZONE)
    next_hour = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return max(1.0, (next_hour - now).total_seconds())


def _validate_session_file(path: Path) -> Tuple[bool, str]:
    """Lightweight validation to avoid storing malformed Playwright sessions."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        return False, "The uploaded file is not valid JSON. Run `deilabs login` again and resend it."
    except OSError:
        return False, "Could not read the uploaded file. Please try again."

    if not isinstance(data, dict):
        return False, "The session file must contain a JSON object."

    cookies = data.get("cookies")
    if not isinstance(cookies, list) or not cookies:
        return (
            False,
            "No cookies were found. Run `deilabs login` again and resend the new file.",
        )

    has_dei_cookie = any(
        isinstance(cookie, dict)
        and "domain" in cookie
        and "dei.unipd.it" in str(cookie.get("domain", "")).lower()
        for cookie in cookies
    )

    if not has_dei_cookie:
        return (
            False,
            "The file does not look like a DeiLabs session (cookies missing). Upload the correct file.",
        )

    return True, ""


def _infer_success(status_text: str) -> Optional[bool]:
    """Best-effort inference of successful Telegram commands."""
    lowered = status_text.lower()
    failure_markers = ["session expired", "could not", "error", "uncertain"]
    if any(marker in lowered for marker in failure_markers):
        return False

    success_markers = [
        "presence logged successfully",
        "you are already inside",
        "you are not in any lab",
        "you have exited the lab",
    ]
    if any(marker in lowered for marker in success_markers):
        return True

    return None


def _derive_current_state(
    lab_name: str,
    command: str,
    status_text: str,
) -> Optional[Tuple[str, Optional[str], Optional[str]]]:
    """Map textual responses to a structured user state."""
    lowered = status_text.lower()
    now_iso = datetime.now(timezone.utc).isoformat()

    if "presence logged successfully" in lowered or "you are already inside" in lowered:
        return ("inside", lab_name, now_iso)

    if "you are not in any lab" in lowered or "you have exited the lab" in lowered:
        return ("outside", None, None)

    if "session expired" in lowered or "laboratories are currently closed" in lowered:
        return ("unknown", None, None)

    if any(marker in lowered for marker in ["could not", "error", "invalid"]):
        return ("unknown", None, None)

    return None


def _is_session_expired_text(status_text: str) -> bool:
    return "session expired" in status_text.lower()


def _record_result(
    uid: str,
    username: Optional[str],
    lab: str,
    command: str,
    result: str,
) -> None:
    """Store the outcome of a check or command and the resulting user state."""
    log_status_event(
        user_id=uid,
        username=username,
        lab_name=lab,
        command=command,
        status_text=result,
        success=_infer_success(result),
    )
    derived = _derive_current_state(lab, command, result)
    if derived:
        status_name, derived_lab, entered_at = derived
        update_current_status(
            user_id=uid,
            username=username,
            status=status_name,
            lab_name=(derived_lab or ""),
            last_entered_at=entered_at,
        )
        if status_name in ("inside", "outside"):
            clear_session_alert(uid)


async def _auto_status_update(uid: str, username: Optional[str], browser=None) -> str:
    lab = resolve_lab(uid)
    client = DeilabsClient(DeilabsConfig(user_id=uid, lab_name=lab), browser=browser)
    try:
        result = await client.get_status_async()
    except Exception as exc:
        result = f"Automatic status check failed: {exc}"

    _record_result(uid, username, lab, "auto_status", result)
    return result


@asynccontextmanager
async def _batch_browser():
    """
    Yield one browser for a whole round of checks.

    Yields None if it cannot start: each check then tries on its own and
    reports its own error, so the caller (e.g. the reminder) still completes.
    """
    stack = AsyncExitStack()
    browser = None
    try:
        browser = await stack.enter_async_context(shared_browser())
    except Exception as exc:
        Logger.log("batch_browser_error", f"Could not start shared browser: {exc}", level="ERROR")
    try:
        yield browser
    finally:
        try:
            await stack.aclose()
        except Exception as exc:
            Logger.log("batch_browser_error", f"Could not close shared browser: {exc}", level="ERROR")


async def _notify_session_expired(telegram_bot, uid: str) -> None:
    """Tell the user once; retried at the next round only if sending failed."""
    if uid in list_session_alerts():
        return
    text = (
        "Your DeiLabs session has expired, so /punch will not work until you renew it.\n\n"
        "Create a new session file and send it here as a document:\n"
        f"deilabs login --user-id {uid}\n\n"
        "Automatic checks are paused for you until then."
    )
    try:
        await telegram_bot.send_message(chat_id=int(uid), text=text)
    except (Forbidden, ValueError):
        pass  # bot blocked or not a Telegram id: retrying would not help
    except Exception as exc:
        Logger.log(
            "session_alert_error",
            f"Could not send session alert to {uid}: {exc}",
            level="ERROR",
            user_id=uid,
        )
        return
    add_session_alert(uid)


def build_lab_keyboard(page: int = 0) -> InlineKeyboardMarkup:
    """Build a paginated inline keyboard for selecting a lab."""
    total = len(LAB_CHOICES)
    max_page = (total - 1) // LABS_PER_PAGE

    page = max(0, min(page, max_page))

    start = page * LABS_PER_PAGE
    end = min(start + LABS_PER_PAGE, total)

    buttons = []

    for i in range(start, end):
        lab = LAB_CHOICES[i]
        buttons.append(
            [InlineKeyboardButton(lab, callback_data=f"setlab:{i}")]
        )

    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton("⬅ Prev", callback_data=f"setlab_page:{page-1}"))
    if page < max_page:
        nav_row.append(InlineKeyboardButton("Next ➡", callback_data=f"setlab_page:{page+1}"))

    if nav_row:
        buttons.append(nav_row)

    return InlineKeyboardMarkup(buttons)


# ---------------------------------------------------------------------
# Wrapper sync → async
# ---------------------------------------------------------------------
def run_ensure_presence(user_id: str, lab_name: str) -> str:
    cfg = DeilabsConfig(user_id=user_id, lab_name=lab_name, debug=False)
    client = DeilabsClient(cfg)
    return asyncio.run(client.ensure_presence_async())


def run_status(user_id: str, lab_name: str) -> str:
    cfg = DeilabsConfig(user_id=user_id, lab_name=lab_name, debug=False)
    client = DeilabsClient(cfg)
    return asyncio.run(client.get_status_async())


def run_exit(user_id: str, lab_name: str) -> str:
    cfg = DeilabsConfig(user_id=user_id, lab_name=lab_name, debug=False)
    client = DeilabsClient(cfg)
    return asyncio.run(client.leave_lab_async())


def _transient_client_error_message(uid: str) -> str:
    return (
        "Temporary network error while contacting DeiLabs. "
        "Please retry in a minute.\n"
        f"If this keeps happening, refresh your session with `deilabs login --user-id {uid}` "
        "and upload the new file."
    )


# ---------------------------------------------------------------------
# Bot commands
# ---------------------------------------------------------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = str(user.id)
    lab = get_lab_for_user(uid)

    msg = (
        f"Hi {escape_markdown(user.first_name)}!\n\n"
        f"Your Telegram ID is: `{uid}`.\n\n"
        "Before using this bot, make sure you have already selected your *preferred laboratories* "
        "on the DeiLabs website (Labs in/out → Preferred labs page).\n\n"
        "Then, you must connect your UniPD session once from a machine with a GUI:\n\n"
        f"`deilabs login --user-id {uid}`\n\n"
        f"Once the session file `auth_{uid}.json` is created, just send it here as a *document* "
        "to upload it.\n\n"
        "After that, you can use the buttons or commands:\n"
        "• `/setlab` – set your default lab\n"
        "• `/status` – check your current status\n"
        "• `/punch` – enter the lab if needed\n"
        "• `/exit` – leave the lab\n"
        "• `/who` – see who is in the lab today\n"
    )

    if lab:
        msg += f"\nCurrent default lab: `{lab}`"

    keyboard = ReplyKeyboardMarkup(
        [["/status", "/punch"], ["/exit", "/setlab"], ["/who"]],
        resize_keyboard=True,
    )

    await update.message.reply_markdown(msg, reply_markup=keyboard)


async def login_info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = str(user.id)
    msg = (
        "To connect your UniPD DeiLabs session to this bot, run this command "
        "from a graphical session (or via `ssh -X`) on the machine where the bot runs:\n\n"
        f"`deilabs login --user-id {uid}`\n\n"
        f"After login, grab the generated `auth_{uid}.json` file and send it here as a *document*.\n"
        "Once uploaded, you can use /punch, /status, and /exit normally."
    )
    await update.message.reply_markdown(msg)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        return

    uid = str(user.id)
    if not _is_admin(uid):
        await update.message.reply_text("Not authorized.")
        return

    await update.message.reply_text(
        "Admin actions:",
        reply_markup=_build_admin_keyboard(),
    )


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return

    uid = str(user.id)
    if not _is_admin(uid):
        await update.message.reply_text("Not authorized.")
        return

    payload = " ".join(context.args).strip()
    if not payload:
        await update.message.reply_text("Usage: /broadcast <message>")
        return

    users = get_known_users()
    if not users:
        await update.message.reply_text("No known users found.")
        return

    sent = 0
    failed = 0
    skipped = 0
    text = f"[Admin message]\n{payload}"
    for target_uid in users.keys():
        try:
            chat_id = int(target_uid)
        except ValueError:
            skipped += 1
            continue
        try:
            await context.bot.send_message(chat_id=chat_id, text=text)
            sent += 1
        except Exception as exc:
            failed += 1
            Logger.log(
                "admin_broadcast_error",
                f"Could not send broadcast to {target_uid}: {exc}",
                level="ERROR",
                user_id=target_uid,
            )

    await update.message.reply_text(
        f"Broadcast completed. total={len(users)} sent={sent} failed={failed} skipped={skipped}"
    )


async def _render_admin_status(query, state_filter: str, page: int):
    rows = list_current_status_snapshot()
    page_rows, page, max_page, total, normalized_filter = _slice_status_rows(rows, state_filter, page)
    keyboard = _build_status_keyboard(normalized_filter, page, max_page)
    start_index = page * STATUS_PAGE_SIZE + 1
    table = _format_status_table(page_rows, start_index=start_index)
    await query.edit_message_text(
        f"Current status snapshot\n"
        f"filter={normalized_filter} page={page + 1}/{max_page + 1} total={total} page_size={STATUS_PAGE_SIZE}\n\n"
        f"{table}",
        reply_markup=keyboard,
    )


async def admin_action_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not query or not query.from_user:
        return

    uid = str(query.from_user.id)
    if not _is_admin(uid):
        await query.answer("Not authorized.", show_alert=True)
        return

    data = query.data
    if data == "admin:menu":
        await query.edit_message_text("Admin actions:", reply_markup=_build_admin_keyboard())
        return

    if data.startswith("adminstatus:"):
        _, state_filter, page_str = data.split(":", 2)
        try:
            page = int(page_str)
        except ValueError:
            page = 0
        await _render_admin_status(query, state_filter, page)
        return

    action = data.split(":", 1)[1]
    if action == "ping":
        await query.edit_message_text("Sending reminder to known users...")
        result = await morning_ping_job(context)
        weekend_note = ""
        if result.get("skipped_weekend", 0):
            weekend_note = f" skipped_weekend={result.get('skipped_weekend', 0)}"
        await query.edit_message_text(
            f"Reminder sent. total={result['total']} checked={result.get('checked', 0)} "
            f"sent={result['sent']} failed={result['failed']} "
            f"skipped_invalid={result['skipped']} skipped_inside={result.get('skipped_inside', 0)}"
            f"{weekend_note}"
        )
        return

    if action == "check":
        await query.edit_message_text("Running status check for known users...")
        result = await _run_status_checks_for_known_users(context.bot)
        await query.edit_message_text(
            f"Status check completed. total={result['total']} checked={result['checked']} "
            f"skipped_inside={result.get('skipped_inside', 0)}"
        )
        return

    if action == "reset":
        await query.edit_message_text("Resetting all current statuses to outside...")
        result = await midnight_reset_job(context)
        await query.edit_message_text(
            f"Reset completed. rows_updated={result['updated']}"
        )
        return

    if action == "status":
        await _render_admin_status(query, "all", 0)
        return

    await query.edit_message_text("Unknown admin action.")


async def setlab_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = str(user.id)

    # manual lab name provided
    if context.args:
        lab_name = " ".join(context.args).strip()
        set_lab_for_user(uid, lab_name)
        await update.message.reply_text(
            f"Default lab for your account has been set to:\n{lab_name}"
        )
        return

    # show lab selection keyboard
    markup = build_lab_keyboard(page=0)

    await update.message.reply_text(
        "Select your default lab from the list below:",
        reply_markup=markup,
    )


async def setlab_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    user = query.from_user
    uid = str(user.id)

    data = query.data
    _, idx_str = data.split(":", 1)
    idx = int(idx_str)

    if 0 <= idx < len(LAB_CHOICES):
        lab_name = LAB_CHOICES[idx]
        set_lab_for_user(uid, lab_name)
        await query.edit_message_text(
            f"Default lab for your account has been set to:\n{lab_name}"
        )
    else:
        await query.edit_message_text(
            "Invalid lab selection. Please try /setlab again."
        )


async def setlab_page_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    data = query.data
    _, page_str = data.split(":", 1)
    page = int(page_str)

    markup = build_lab_keyboard(page=page)

    await query.edit_message_reply_markup(reply_markup=markup)


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = str(user.id)
    lab = resolve_lab(uid)

    await update.message.reply_text("Checking your current lab status...")

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None,
            partial(run_status, uid, lab),
        )
    except Exception as exc:
        Logger.log(
            "status_cmd_error",
            f"Status check failed: {exc}",
            level="ERROR",
            user_id=uid,
            url=LAB_IN_OUT_URL,
            success=False,
        )
        result = _transient_client_error_message(uid)
        log_status_event(
            user_id=uid,
            username=user.username,
            lab_name=lab,
            command="status",
            status_text=result,
            success=False,
        )
        await update.message.reply_text(result)
        return

    _record_result(uid, user.username, lab, "status", result)
    if _is_session_expired_text(result):
        add_session_alert(uid)  # the reply below already tells them

    await update.message.reply_text(result)


async def punch_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = str(user.id)
    lab = resolve_lab(uid)

    await update.message.reply_text(f"Ensuring presence in lab:\n{lab}\nPlease wait...")

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None,
            partial(run_ensure_presence, uid, lab),
        )
    except Exception as exc:
        Logger.log(
            "punch_cmd_error",
            f"Presence check failed: {exc}",
            level="ERROR",
            user_id=uid,
            url=LAB_IN_OUT_URL,
            success=False,
        )
        result = _transient_client_error_message(uid)
        log_status_event(
            user_id=uid,
            username=user.username,
            lab_name=lab,
            command="punch",
            status_text=result,
            success=False,
        )
        await update.message.reply_text(result)
        return

    _record_result(uid, user.username, lab, "punch", result)
    if _is_session_expired_text(result):
        add_session_alert(uid)  # the reply below already tells them

    await update.message.reply_text(result)


async def exit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = str(user.id)
    lab = resolve_lab(uid)

    await update.message.reply_text("Trying to leave the lab...")

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            None,
            partial(run_exit, uid, lab),
        )
    except Exception as exc:
        Logger.log(
            "exit_cmd_error",
            f"Exit action failed: {exc}",
            level="ERROR",
            user_id=uid,
            url=LAB_IN_OUT_URL,
            success=False,
        )
        result = _transient_client_error_message(uid)
        log_status_event(
            user_id=uid,
            username=user.username,
            lab_name=lab,
            command="exit",
            status_text=result,
            success=False,
        )
        await update.message.reply_text(result)
        return

    _record_result(uid, user.username, lab, "exit", result)
    if _is_session_expired_text(result):
        add_session_alert(uid)  # the reply below already tells them

    await update.message.reply_text(result)


def _format_who(presence: dict) -> str:
    inside = presence["inside"]
    if inside:
        lines = [f"In the lab today ({len(inside)}):"]
        for lab, people in group_by_lab(inside):
            lines.append(f"\n{lab}")
            for person in people:
                since = f", since {person['since']}" if person["since"] else ""
                lines.append(f"• {person['name']}{since}")
    else:
        lines = ["Nobody has been seen in the lab today."]

    unknown = len(presence["unknown"])
    if unknown:
        lines.append(f"\nStatus unknown for {unknown} user{'s' if unknown > 1 else ''}.")
    if presence["stale"]:
        lines.append(f"\nThis may be out of date: last check {presence['last_check'] or 'never'}.")
    lines.append("\nExits are only tracked when made with /exit.")
    return "\n".join(lines)


async def who_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = str(update.effective_user.id)
    # Anyone can find the bot on Telegram: only connected users see the others.
    if not _is_admin(uid) and not (AUTH_DIR / f"auth_{uid}.json").exists():
        await update.message.reply_text("Connect your DeiLabs session first: see /start.")
        return
    await update.message.reply_text(_format_who(load_presence()))


# ---------------------------------------------------------------------
# Session upload helpers
# ---------------------------------------------------------------------
def _safe_filename(name: str) -> str:
    name = (name or "").strip().replace(" ", "_")
    name = SAFE_NAME_RE.sub("_", name)
    return name[:180] if len(name) > 180 else name

async def upload_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user or not update.message:
        return

    doc = update.message.document
    if doc is None:
        await update.message.reply_text("Send the file as a document.")
        return

    # Optional: limit size (e.g. 10MB)
    if doc.file_size and doc.file_size > 10 * 1024 * 1024:
        await update.message.reply_text("File too large (max 10MB).")
        return

    uid = str(user.id)
    user_dir = UPLOADS_DIR / uid
    user_dir.mkdir(parents=True, exist_ok=True)

    AUTH_DIR.mkdir(parents=True, exist_ok=True)

    original = _safe_filename(doc.file_name or f"file_{doc.file_unique_id}.json")
    audit_name = f"{_timestamp()}__{doc.file_unique_id}__{original}"
    audit_path = user_dir / audit_name

    tg_file = await context.bot.get_file(doc.file_id)
    await tg_file.download_to_drive(custom_path=str(audit_path))

    is_valid, err = _validate_session_file(audit_path)
    if not is_valid:
        try:
            if audit_path.exists():
                audit_path.unlink()
        except OSError:
            pass
        await update.message.reply_text(err)
        return

    final_name = f"auth_{uid}.json"
    final_path = AUTH_DIR / final_name
    backup_path = final_path.with_suffix(".bak")
    if final_path.exists():
        shutil.copyfile(final_path, backup_path)
        backup_path.chmod(0o600)
    shutil.copyfile(audit_path, final_path)
    final_path.chmod(0o600)
    audit_path.unlink(missing_ok=True)  # a session is a credential: keep one copy
    clear_session_alert(uid)
    log_session_upload(
        user_id=uid,
        username=user.username,
        source_path=str(audit_path),
        stored_path=str(final_path),
    )

    await update.message.reply_text(
        "Session updated successfully. You can now run /punch, /status, or /exit.")


async def midnight_reset_job(context: ContextTypes.DEFAULT_TYPE):
    updated = reset_all_statuses()
    Logger.log(
        "scheduler_midnight_reset",
        f"All statuses reset to outside. rows_updated={updated}",
        user_id=None,
    )
    return {"updated": updated}


async def morning_ping_job(context: ContextTypes.DEFAULT_TYPE):
    users = get_known_users()
    if not users:
        return {
            "total": 0,
            "checked": 0,
            "sent": 0,
            "failed": 0,
            "skipped": 0,
            "skipped_inside": 0,
            "skipped_weekend": 0,
        }

    if _is_weekend_now():
        skipped_weekend = len(users)
        Logger.log(
            "scheduler_morning_ping_skip_weekend",
            f"Skipping reminder on weekend. users={skipped_weekend}",
            user_id=None,
        )
        return {
            "total": skipped_weekend,
            "checked": 0,
            "sent": 0,
            "failed": 0,
            "skipped": 0,
            "skipped_inside": 0,
            "skipped_weekend": skipped_weekend,
        }

    check_result = await _run_status_checks_for_known_users(context.bot)
    checked = check_result["checked"]

    snapshot = list_current_status_snapshot()
    status_by_uid = {uid: status for uid, _, status, _, _, _ in snapshot}

    keyboard = ReplyKeyboardMarkup(
        [["/punch", "/status"], ["/login", "/setlab"], ["/who"]],
        resize_keyboard=True,
    )
    text = (
        "Good morning! Are you already in the lab?\n\n"
        "Remember to run /punch when you enter. Need to refresh your session or choose another lab? "
        "Use the buttons below."
    )

    expired = list_session_alerts()
    expired_note = "\n\nYour DeiLabs session has expired: use /login to renew it before /punch."

    sent = 0
    failed = 0
    skipped = 0
    skipped_inside = 0
    for uid in users.keys():
        if status_by_uid.get(uid) == "inside":
            skipped_inside += 1
            continue
        try:
            chat_id = int(uid)
        except ValueError:
            skipped += 1
            continue
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text + (expired_note if uid in expired else ""),
                reply_markup=keyboard,
            )
            sent += 1
        except Exception as exc:
            failed += 1
            Logger.log(
                "scheduler_morning_ping_error",
                f"Could not send reminder to {uid}: {exc}",
                level="ERROR",
                user_id=uid,
            )
    return {
        "total": len(users),
        "checked": checked,
        "sent": sent,
        "failed": failed,
        "skipped": skipped,
        "skipped_inside": skipped_inside,
        "skipped_weekend": 0,
    }


async def _run_status_checks_for_known_users(telegram_bot):
    """Check everyone not already inside, sharing one browser for the round."""
    users = get_known_users()
    status_by_uid = {
        uid: status for uid, _, status, _, _, _ in list_current_status_snapshot()
    }
    expired = list_session_alerts()
    inside = {uid for uid in users if status_by_uid.get(uid) == "inside"}
    to_check = [uid for uid in users if uid not in inside and uid not in expired]

    if to_check:
        async with _batch_browser() as browser:
            for uid in to_check:
                usable = browser if browser is not None and browser.is_connected() else None
                result = await _auto_status_update(uid, users[uid], usable)
                if _is_session_expired_text(result):
                    await _notify_session_expired(telegram_bot, uid)

    return {
        "total": len(users),
        "checked": len(to_check),
        "skipped_inside": len(inside),
    }


def _today_start_utc_iso() -> str:
    midnight = datetime.now(BOT_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).isoformat()


async def midday_status_job(context: ContextTypes.DEFAULT_TYPE):
    set_last_check(datetime.now(timezone.utc).isoformat())
    reset_stale_inside(_today_start_utc_iso())
    if not _is_auto_check_window_now():
        return {"total": len(get_known_users()), "checked": 0}

    return await _run_status_checks_for_known_users(context.bot)


async def weekday_hourly_status_job(context: ContextTypes.DEFAULT_TYPE):
    users_count = len(get_known_users())
    if _is_weekend_now():
        if users_count:
            Logger.log(
                "scheduler_hourly_status_skip_weekend",
                f"Skipping hourly status check on weekend. users={users_count}",
                user_id=None,
            )
        return {
            "total": users_count,
            "checked": 0,
            "skipped_weekend": users_count,
            "skipped_window": 0,
        }

    if not _is_auto_check_window_now():
        return {
            "total": users_count,
            "checked": 0,
            "skipped_weekend": 0,
            "skipped_window": users_count,
        }

    result = await _run_status_checks_for_known_users(context.bot)
    return {**result, "skipped_weekend": 0, "skipped_window": 0}


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    Logger.log(
        "bot_unhandled_exception",
        f"Unhandled exception: {context.error}",
        level="ERROR",
        user_id=None,
    )


def main():
    if not BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN environment variable is not set.")

    application = ApplicationBuilder().token(BOT_TOKEN).build()

    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("login", login_info))
    application.add_handler(CommandHandler("admin", admin_cmd))
    application.add_handler(CommandHandler("broadcast", broadcast_cmd))
    application.add_handler(CommandHandler("setlab", setlab_cmd))
    application.add_handler(CommandHandler("status", status_cmd))
    application.add_handler(CommandHandler("punch", punch_cmd))
    application.add_handler(CommandHandler("exit", exit_cmd))
    application.add_handler(CommandHandler("who", who_cmd))
    application.add_handler(MessageHandler(filters.Document.ALL, upload_document))

    application.add_handler(
        CallbackQueryHandler(
            admin_action_button,
            pattern=r"^(admin:(ping|check|reset|status|menu)|adminstatus:(all|inside|outside|unknown):\d+)$",
        )
    )
    application.add_handler(CallbackQueryHandler(setlab_button, pattern=r"^setlab:\d+$"))
    application.add_handler(CallbackQueryHandler(setlab_page_button, pattern=r"^setlab_page:\d+$"))
    application.add_error_handler(_on_error)

    Logger.log("bot_start", "Telegram bot started.", user_id=None)
    job_queue = application.job_queue
    if job_queue is None:
        Logger.log(
            "job_queue_missing",
            "Job queue not available. Install python-telegram-bot[job-queue] to enable scheduled tasks.",
            level="WARNING",
            user_id=None,
        )
    else:
        job_queue.run_daily(midnight_reset_job, time=time(hour=0, minute=0, tzinfo=BOT_TIMEZONE))
        job_queue.run_daily(morning_ping_job, time=time(hour=10, minute=0, tzinfo=BOT_TIMEZONE))
        job_queue.run_repeating(
            midday_status_job,
            interval=timedelta(minutes=STATUS_CHECK_INTERVAL_MINUTES),
            first=10,
        )
    application.run_polling()


if __name__ == "__main__":
    main()
