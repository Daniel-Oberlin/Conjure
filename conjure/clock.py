"""Time as an agent hears it (docs/specs/agents.md §5.3 `{time}`, §7.5 `on_resume`).

A companion should know it is late on a Thursday, and that he has been gone a week — never that it is
23:14:07. So this module turns instants into coarse words, and stamps transcript entries with the
precise instant the words are later computed from.

The clock is the server's local zone unless `CONJURE_TZ` names an IANA zone (e.g. ``Europe/Berlin``);
an unknown name falls back to local rather than failing a turn.
"""

from __future__ import annotations

import datetime as _dt
import os
from typing import Optional

UTC = _dt.timezone.utc


def now() -> _dt.datetime:
    """The current instant, timezone-aware (UTC). One seam, so tests can pin the clock."""
    return _dt.datetime.now(UTC)


def stamp(at: Optional[_dt.datetime] = None) -> str:
    """ISO 8601, UTC, to the second — what a transcript entry's `ts` and session meta's `created` hold."""
    return (at or now()).astimezone(UTC).replace(microsecond=0).isoformat()


def parse(ts: str) -> Optional[_dt.datetime]:
    """A stamp back to an aware instant; None for a missing or malformed one (old transcripts have none)."""
    if not ts or not isinstance(ts, str):
        return None
    try:
        at = _dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def local_zone() -> _dt.tzinfo:
    name = os.environ.get("CONJURE_TZ", "").strip()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:  # noqa: BLE001 — a typo'd zone must not break a turn
            pass
    return _dt.datetime.now().astimezone().tzinfo or UTC


def time_of_day(at: Optional[_dt.datetime] = None) -> str:
    """'late evening, a Thursday' — the part of the day and the weekday, local time, no clock."""
    t = (at or now()).astimezone(local_zone())
    h = t.hour
    if h < 5:
        part = "the middle of the night"
    elif h < 9:
        part = "early morning"
    elif h < 12:
        part = "morning"
    elif h < 14:
        part = "around midday"
    elif h < 17:
        part = "afternoon"
    elif h < 20:
        part = "early evening"
    elif h < 23:
        part = "late evening"
    else:
        part = "late at night"
    return f"{part}, a {t.strftime('%A')}"


def gap_words(seconds: float) -> str:
    """A coarse duration: 'about an hour', 'a few days', 'about a week', 'over a year'. '' under an hour —
    a gap that small isn't news."""
    h = seconds / 3600
    if h < 1:
        return ""
    if h < 2:
        return "about an hour"
    if h < 6:
        return "a few hours"
    if h < 18:
        return "most of a day"
    d = h / 24
    if d < 1.5:
        return "about a day"
    if d < 5:
        return "a few days"
    if d < 10:
        return "about a week"
    if d < 24:
        return "a couple of weeks"
    if d < 45:
        return "about a month"
    if d < 330:
        return f"about {max(2, round(d / 30))} months"
    if d < 548:
        return "about a year"
    return "over a year"


def time_line(last: Optional[_dt.datetime], at: Optional[_dt.datetime] = None) -> str:
    """The `{time}` injection: 'It is late evening, a Thursday.' plus, when the last exchange was over an
    hour ago, ' About a week since you last spoke.' Unknown `last` (a brand-new or pre-timestamp session)
    → time of day only."""
    at = at or now()
    line = f"It is {time_of_day(at)}."
    if last is not None:
        gap = gap_words((at - last).total_seconds())
        if gap:
            line += f" {gap[0].upper()}{gap[1:]} since you last spoke."
    return line
