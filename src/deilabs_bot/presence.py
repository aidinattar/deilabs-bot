"""Shared view of who is in the lab, used by the /who command and the web page."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from .db import get_last_check, list_current_status_snapshot

BOT_TIMEZONE = ZoneInfo(os.getenv("BOT_TIMEZONE", "Europe/Rome"))
UNNAMED_USER = "Unnamed user"
NO_LAB = "Lab not specified"


def check_interval_minutes() -> int:
    """Minutes between two automatic checks."""
    try:
        return max(1, int(os.getenv("STATUS_CHECK_INTERVAL_MINUTES", "5")))
    except ValueError:
        return 5


def parse_utc(value: Optional[str]) -> Optional[datetime]:
    """Parse a DB timestamp (ISO or SQLite format); naive values are UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _same_local_day(first: datetime, second: datetime) -> bool:
    return first.astimezone(BOT_TIMEZONE).date() == second.astimezone(BOT_TIMEZONE).date()


def format_local(value: Optional[datetime], now: datetime) -> str:
    """Format as HH:MM in BOT_TIMEZONE, adding the date when it is not today."""
    if value is None:
        return ""
    local = value.astimezone(BOT_TIMEZONE)
    return local.strftime("%H:%M" if _same_local_day(value, now) else "%d/%m %H:%M")


def load_presence(now: Optional[datetime] = None) -> Dict[str, Any]:
    """Return users split by state, plus how fresh the data is. No user ids."""
    now = now or datetime.now(timezone.utc)
    people: Dict[str, List[Dict[str, Any]]] = {"inside": [], "outside": [], "unknown": []}

    for _uid, username, status, lab_name, entered_at, updated_at in list_current_status_snapshot():
        state = status if status in ("inside", "outside") else "unknown"
        entered = parse_utc(entered_at)
        if state == "inside" and entered and not _same_local_day(entered, now):
            state = "outside"  # the bot was off at midnight and has not reset it yet
        people[state].append(
            {
                "name": username or UNNAMED_USER,
                "lab": (lab_name or "").strip(),
                "since": format_local(entered, now) if state == "inside" else "",
                "updated": format_local(parse_utc(updated_at), now),
            }
        )
    for group in people.values():
        group.sort(key=lambda person: person["name"].lower())

    last_check = parse_utc(get_last_check())
    max_age_seconds = max(15, 3 * check_interval_minutes()) * 60
    stale = last_check is None or (now - last_check).total_seconds() > max_age_seconds

    return {
        **people,
        "last_check": format_local(last_check, now),
        "stale": stale,
    }


def group_by_lab(people: List[Dict[str, Any]]) -> List[tuple[str, List[Dict[str, Any]]]]:
    """Group people by lab, labs in alphabetical order."""
    labs: Dict[str, List[Dict[str, Any]]] = {}
    for person in people:
        labs.setdefault(person["lab"] or NO_LAB, []).append(person)
    return sorted(labs.items())
