"""
Full-screen terminal display of who is in the lab, for a small always-on screen.

It reads /api/status from the dashboard and needs only `rich` and `segno`, so it
runs on a Raspberry Pi without a desktop, a browser or the rest of the bot.

Drawing is limited to what the Linux console can show: 8 colours, no bold or
dim, and the glyphs of the Uni2-VGA28x16 font (among the large console fonts,
the one with the half blocks the QR code needs).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time as time_module
import urllib.request
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

import segno
from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

from .bigfont import FONT_4X6, FONT_5X8, Font

TIMEZONE = ZoneInfo(os.getenv("BOT_TIMEZONE", "Europe/Rome"))
POLL_SECONDS = 30
TIMEOUT_SECONDS = 10
OFFLINE_AFTER = timedelta(minutes=3)
MAX_RESPONSE_BYTES = 1_000_000
OPENING_HOURS = (time(7, 0), time(20, 0))
MARGIN = 3
LARGE_NAME_LAYOUTS = ((FONT_5X8, True), (FONT_4X6, True), (FONT_4X6, False))  # best first
QR_QUIET_ZONE = 4  # light border required by the QR standard

DIGITS = {
    "0": ("###", "# #", "# #", "# #", "###"),
    "1": ("## ", " # ", " # ", " # ", "###"),
    "2": ("###", "  #", "###", "#  ", "###"),
    "3": ("###", "  #", "###", "  #", "###"),
    "4": ("# #", "# #", "###", "  #", "  #"),
    "5": ("###", "#  ", "###", "  #", "###"),
    "6": ("###", "#  ", "###", "# #", "###"),
    "7": ("###", "  #", "  #", "  #", "  #"),
    "8": ("###", "# #", "###", "# #", "###"),
    "9": ("###", "# #", "###", "  #", "###"),
    ":": (" ", "#", " ", "#", " "),
}


@dataclass(frozen=True)
class Snapshot:
    """Last answer received from the dashboard."""

    data: Optional[Dict[str, Any]] = None
    received_at: Optional[datetime] = None


# ---------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------
def _clean(value: Any) -> str:
    """Lab names are free text typed by users: drop terminal control codes."""
    return "".join(ch for ch in str(value or "") if ch.isprintable()).strip()


def parse_status(payload: Any) -> Dict[str, Any]:
    """Validate an /api/status answer and keep only what is displayed."""
    if not isinstance(payload, dict):
        raise ValueError("unexpected answer")
    groups = [payload.get(name) for name in ("inside", "outside", "unknown")]
    if not all(isinstance(group, list) for group in groups):
        raise ValueError("unexpected answer")

    labs: Dict[str, List[tuple[str, str]]] = {}
    for person in groups[0]:
        lab = _clean(person.get("lab")) or "Lab not specified"
        labs.setdefault(lab, []).append((_clean(person.get("name")), _clean(person.get("since"))))
    return {
        "labs": sorted(labs.items()),
        "inside": len(groups[0]),
        "total": sum(len(group) for group in groups),
        "stale": bool(payload.get("stale")),
        "last_check": _clean(payload.get("last_check")),
    }


def fetch_status(url: str) -> Dict[str, Any]:
    with urllib.request.urlopen(url, timeout=TIMEOUT_SECONDS) as response:
        return parse_status(json.loads(response.read(MAX_RESPONSE_BYTES)))


class Poller(threading.Thread):
    """Keep the latest snapshot; a failed poll leaves the previous one."""

    def __init__(self, url: str):
        super().__init__(daemon=True)
        self.url = url
        self.snapshot = Snapshot()

    def run(self) -> None:
        while True:
            try:
                self.snapshot = Snapshot(fetch_status(self.url), datetime.now(TIMEZONE))
            except Exception:  # the age of the snapshot shows the problem on screen
                pass
            time_module.sleep(POLL_SECONDS)


def demo_status() -> Dict[str, Any]:
    def person(name, lab="", since=""):
        return {"name": name, "lab": lab, "since": since}

    return parse_status(
        {
            "inside": [
                person("alice_neri", "DEI/A | 230 DEI/A", "08:42"),
                person("bruno_rossi99", "DEI/A | 230 DEI/A", "08:57"),
                person("chiara_bianchi1", "DEI/A | 230 DEI/A", "09:10"),
            ],
            "outside": [person("davide_gi")],
            "unknown": [person("elena_blue")],
            "stale": False,
            "last_check": datetime.now(TIMEZONE).strftime("%H:%M"),
        }
    )


# ---------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------
def half_blocks(pixels: Sequence[Sequence[bool]]) -> List[str]:
    """Draw a bitmap with two rows of pixels per line of text."""
    rows = [list(row) for row in pixels]
    if len(rows) % 2:
        rows.append([False] * len(rows[0]))
    glyphs = {(True, True): "█", (True, False): "▀", (False, True): "▄", (False, False): " "}
    return [
        "".join(glyphs[bool(top), bool(bottom)] for top, bottom in zip(rows[i], rows[i + 1]))
        for i in range(0, len(rows), 2)
    ]


def clock_lines(text: str, scale: int) -> List[str]:
    pixels = []
    for row in range(5):
        line = " ".join(DIGITS[char][row] for char in text)
        scaled = [char == "#" for char in line for _ in range(scale)]
        pixels.extend([scaled] * scale)
    return half_blocks(pixels)


def qr_lines(content: str) -> List[str]:
    """QR code for a dark screen: the light modules are the ones drawn."""
    matrix = segno.make(content, error="m", micro=False).matrix_iter(border=QR_QUIET_ZONE)
    return half_blocks([[not dark for dark in row] for row in matrix])


def _fit(text: str, width: int) -> str:
    if len(text) <= width:
        return text
    return text[: max(0, width - 3)] + "..." if width > 3 else text[: max(0, width)]


def _rule(title: str, width: int, right: str = "") -> Text:
    right = f" {right} ━━" if right else ""
    left = _fit(f"━━ {title} ", width - len(right))
    return Text(left + "━" * (width - len(left) - len(right)) + right, style="cyan")


def _large_people_lines(
    status: Dict[str, Any], width: int, height: int, font: Font, time_beside: bool
) -> Optional[List[Text]]:
    """Names in large letters, or None if they do not all fit."""
    name_width = width - 1 - (7 if time_beside else 0)
    lines = []
    for lab, people in status["labs"]:
        lines += [Text(""), Text(_fit(f" {lab}", width), style="white")]
        for name, since in people:
            name = name or "Unnamed user"
            if not font.can_draw(name) or len(name) * font.width > name_width:
                return None
            rows = [Text(" " + row, style="green") for row in half_blocks(font.bitmap(name))]
            # One line between names either way, or their letters would touch.
            if time_beside:
                rows[-2].append(since.rjust(width - rows[-2].cell_len), style="white")
                lines += [Text("")] + rows
            else:
                lines += rows + [Text(since.rjust(width), style="white")]
    return lines if len(lines) <= height else None


def _people_lines(status: Dict[str, Any], width: int, height: int) -> List[Text]:
    if not status["labs"]:
        return [Text(""), Text("  Nobody yet: be the first!", style="white")][:height]

    for font, time_beside in LARGE_NAME_LAYOUTS:
        large = _large_people_lines(status, width, height, font, time_beside)
        if large is not None:
            return large

    lines = []
    shown = 0
    for lab, people in status["labs"]:
        # A lab needs its blank line, its name and at least one person.
        if len(lines) + 3 > height:
            break
        lines += [Text(""), Text(_fit(f"  {lab}", width), style="white")]
        for name, since in people:
            if len(lines) >= height:
                break
            left = _fit(f"    ● {name or 'Unnamed user'}", width - len(since) - 1)
            line = Text(left, style="green")
            line.append(since.rjust(width - len(left)), style="white")
            lines.append(line)
            shown += 1
    hidden = status["inside"] - shown
    if hidden and lines:
        if len(lines) >= height:
            lines.pop()
            hidden += 1
        lines.append(Text(f"    and {hidden} more", style="white"))
    return lines


def _invite_lines(status: Optional[Dict[str, Any]], bot: str, width: int) -> List[Text]:
    """QR code and instructions, centred."""
    missing = status["total"] - status["inside"] if status else None
    title = "Everyone has checked in!" if missing == 0 else "Not checked in yet?"
    qr = qr_lines(f"https://t.me/{bot}")
    if len(qr[0]) > width:
        hint = _fit(f"Send /punch to @{bot}", width)
        return [Text(_fit(title, width).center(width), style="yellow"), Text(hint.center(width), style="white")]
    lines = [Text(title.center(width), style="yellow"), Text("")]
    lines += [Text(line.center(width), style="white") for line in qr]
    lines += [Text(""), Text("Scan, then send /punch".center(width), style="white")]
    return lines


def _footer(snapshot: Snapshot, now: datetime, width: int) -> Text:
    if snapshot.data is None:
        message, style = "Waiting for the server...", "yellow"
    elif now - snapshot.received_at > OFFLINE_AFTER:
        message, style = f"● Offline: data from {snapshot.received_at:%d/%m %H:%M}", "red"
    elif snapshot.data["stale"]:
        message, style = f"● Bot not updating: last check {snapshot.data['last_check'] or 'never'}", "yellow"
    else:
        message, style = f"● Live: last check {snapshot.data['last_check']}", "green"
    return Text(_fit(message, width), style=style)


def _indent(lines: List[Text]) -> List[Text]:
    return [Text(" " * MARGIN).append_text(line) for line in lines]


def _beside(left: List[Text], right: List[Text], left_width: int) -> List[Text]:
    joined = []
    for i in range(max(len(left), len(right))):
        line = left[i].copy() if i < len(left) else Text("")
        if i < len(right):
            line.append(" " * (left_width - line.cell_len))
            line.append_text(right[i])
        joined.append(line)
    return joined


def draw(snapshot: Snapshot, now: datetime, width: int, height: int, bot: str = "") -> List[Text]:
    """Return exactly `height` lines, none wider than `width`."""
    # Yesterday's list is not "today": drop it if the server is gone overnight.
    fresh_day = snapshot.received_at is not None and snapshot.received_at.date() == now.date()
    status = snapshot.data if fresh_day else None
    inner = max(1, width - 2 * MARGIN)

    scale = 1
    while 17 * (scale + 1) <= inner and 5 * (scale + 1) <= height // 2:
        scale += 1
    clock = [Text(line, style="white") for line in clock_lines(f"{now:%H:%M}", min(scale, 4))]
    date = Text(_fit(f"{now:%A} {now.day} {now:%B}", inner), style="yellow")
    if clock[0].cell_len + 4 + date.cell_len <= inner:
        padding = [Text("")] * (len(clock) - 1)
        header = _beside(clock, padding + [date], clock[0].cell_len + 4)
    else:
        header = clock + [Text(""), date]

    body_height = height - len(header) - 5  # blanks around the header, and the footer
    invite: List[Text] = []
    wide = inner >= 90
    list_width = inner
    if bot and wide:
        # Longer bot names need a larger QR code.
        invite_width = max(36, len(qr_lines(f"https://t.me/{bot}")[0]))
        invite = _invite_lines(status, bot, invite_width)
        list_width = inner - invite_width - 4
    elif bot:
        invite = _invite_lines(status, bot, inner)

    def people(rows: int) -> List[Text]:
        if status is None:
            return [_rule("IN THE LAB TODAY", list_width)]
        count = f"{status['inside']} of {status['total']}"
        return [_rule("IN THE LAB TODAY", list_width, count)] + _people_lines(status, list_width, rows - 1)

    if invite and wide and len(invite) <= body_height:
        body = _beside(people(body_height), invite, list_width + 4)
    elif invite and not wide and len(invite) + 8 <= body_height:
        top = people(body_height - len(invite) - 1)
        body = top + [Text("")] * (body_height - len(top) - len(invite)) + invite
    else:
        list_width = inner
        body = people(body_height)

    lines = [Text("")] + _indent(header) + [Text("")] + _indent(body[: max(0, body_height)])
    lines = lines[: height - 2]
    lines += [Text("")] * (height - 2 - len(lines))
    lines += _indent([_footer(snapshot, now, inner)]) + [Text("")]
    return lines[-height:]


def is_open(now: datetime) -> bool:
    return now.weekday() < 5 and OPENING_HOURS[0] <= now.time() < OPENING_HOURS[1]


# ---------------------------------------------------------------------
# Program
# ---------------------------------------------------------------------
def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Show who is in the lab on a full-screen terminal.")
    parser.add_argument(
        "--url",
        default=os.getenv("DEILABS_TOTEM_URL", "http://127.0.0.1:8080"),
        help="Dashboard address (default: %(default)s).",
    )
    parser.add_argument(
        "--bot",
        default=os.getenv("DEILABS_BOT_USERNAME", ""),
        help="Telegram username of the bot, for the QR code (no QR code if empty).",
    )
    parser.add_argument("--demo", action="store_true", help="Show made-up people, without a server.")
    parser.add_argument("--always-on", action="store_true", help="Do not go black at night and on weekends.")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> None:
    args = parse_args(argv)
    bot = args.bot.strip().lstrip("@")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # let Live restore the terminal

    poller = Poller(args.url.rstrip("/") + "/api/status")
    if not args.demo:
        poller.start()

    console = Console(highlight=False)
    shown = None
    with Live(console=console, screen=True, auto_refresh=False) as live:
        while True:
            now = datetime.now(TIMEZONE)
            width, height = console.size
            snapshot = Snapshot(demo_status(), now) if args.demo else poller.snapshot
            if args.demo or args.always_on or is_open(now):
                lines = draw(snapshot, now, width, height, bot)
            else:
                lines = [Text("")] * height
            # Redraw only on change (about once a minute): a Pi Zero is slow.
            if (width, height, lines) != shown:
                live.update(Group(*lines), refresh=True)
                shown = (width, height, lines)
            time_module.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
