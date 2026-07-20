"""US equity (NYSE) trading calendar and BMO/AMC reaction-day logic.

Pure functions, no I/O. Covers regular holidays 2000+; does not model one-off
closures (e.g. days of mourning, weather halts) — those are rare enough that a
mis-scheduled job no-ops harmlessly, but backtests spanning them may be off by
a day for a handful of events.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from enum import StrEnum
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)


class EventTiming(StrEnum):
    BMO = "BMO"  # before market open
    AMC = "AMC"  # after market close
    UNKNOWN = "UNKNOWN"


def _easter(year: int) -> date:
    """Anonymous Gregorian computus."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    d = date(year, 12, 31) if month == 12 else date(year, month + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() - weekday) % 7)


def _observed(d: date) -> date | None:
    """NYSE observation: Saturday holidays -> Friday, Sunday -> Monday.

    Exception: a Saturday New Year's Day is not observed (no Friday close in
    the prior year), handled by the caller.
    """
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=256)
def market_holidays(year: int) -> frozenset[date]:
    holidays: set[date] = set()

    nyd = date(year, 1, 1)
    if nyd.weekday() == 6:
        holidays.add(nyd + timedelta(days=1))
    elif nyd.weekday() != 5:  # Saturday New Year's is not observed
        holidays.add(nyd)

    holidays.add(_nth_weekday(year, 1, 0, 3))  # MLK Day
    holidays.add(_nth_weekday(year, 2, 0, 3))  # Washington's Birthday
    holidays.add(_easter(year) - timedelta(days=2))  # Good Friday
    holidays.add(_last_weekday(year, 5, 0))  # Memorial Day
    if year >= 2022:
        obs = _observed(date(year, 6, 19))  # Juneteenth
        if obs:
            holidays.add(obs)
    obs = _observed(date(year, 7, 4))  # Independence Day
    if obs:
        holidays.add(obs)
    holidays.add(_nth_weekday(year, 9, 0, 1))  # Labor Day
    holidays.add(_nth_weekday(year, 11, 3, 4))  # Thanksgiving
    obs = _observed(date(year, 12, 25))  # Christmas
    if obs:
        holidays.add(obs)

    return frozenset(holidays)


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in market_holidays(d.year)


def next_trading_day(d: date) -> date:
    """First trading day strictly after d."""
    d = d + timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d


def prev_trading_day(d: date) -> date:
    """First trading day strictly before d."""
    d = d - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


def add_trading_days(d: date, n: int) -> date:
    """d shifted by n trading days (n may be negative). n=0 returns d unchanged."""
    step = next_trading_day if n > 0 else prev_trading_day
    for _ in range(abs(n)):
        d = step(d)
    return d


def reaction_day(announce_date: date, timing: EventTiming) -> date:
    """The session whose price action confirms (or rejects) the print.

    AMC on day T -> next trading day. BMO on day T -> T itself (or the next
    trading day if T isn't one). UNKNOWN is treated as AMC — the conservative
    choice: we wait for a full session that unambiguously follows the release.
    """
    if timing == EventTiming.BMO:
        return announce_date if is_trading_day(announce_date) else next_trading_day(announce_date)
    return next_trading_day(announce_date)


def entry_day(reaction: date) -> date:
    """Entries go in at the next session open after the reaction day confirms."""
    return next_trading_day(reaction)


def classify_timing_from_timestamp(published_at: datetime) -> tuple[EventTiming, str]:
    """Definitive BMO/AMC classification from the press-release timestamp.

    Before 09:30 ET -> BMO; at/after 16:00 ET -> AMC. A release during market
    hours is rare; we apply the AMC rule (react on the next FULL session) and
    say so in the note — a partial session can't give a clean reaction read.
    """
    if published_at.tzinfo is None:
        raise ValueError("press-release timestamp must be timezone-aware")
    local = published_at.astimezone(ET)
    if local.time() < MARKET_OPEN:
        return EventTiming.BMO, f"released {local:%H:%M} ET (pre-open)"
    if local.time() >= MARKET_CLOSE:
        return EventTiming.AMC, f"released {local:%H:%M} ET (post-close)"
    return EventTiming.AMC, f"released {local:%H:%M} ET (during market hours; AMC rule applied)"
