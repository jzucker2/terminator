from datetime import date, datetime, timedelta, tzinfo
from functools import cache
from zoneinfo import ZoneInfo, available_timezones

from app.core.config import get_settings


def now() -> datetime:
    """The current time in the server's TIMEZONE. The one clock for calendar questions
    ("today", "this week"); tests replace it to run on chosen days."""
    return datetime.now(get_settings().timezone)


@cache
def known_zones() -> frozenset[str]:
    """The IANA time zones this server knows (a user's `time_zone` is one of them)."""
    return frozenset(available_timezones())


def zone(name: str | None = None) -> tzinfo:
    """A user's time zone (their `time_zone` preference), or the server's TIMEZONE without one
    (or for one this server no longer knows). Every calendar question asked for a user (what's
    today, which week, which day something fell on) is answered in it."""
    if name and name in known_zones():
        return ZoneInfo(name)
    return get_settings().timezone


def today(name: str | None = None) -> date:
    """Today's date in `zone(name)`: the user's time zone, or the server's TIMEZONE (see
    `now`)."""
    return now().astimezone(zone(name)).date()


def week_start(day: date, first_weekday: int) -> date:
    """The first day of `day`'s week, for weeks starting on `first_weekday` (date.weekday()
    numbering: 0 Monday ... 6 Sunday; see WeekStart.weekday)."""
    return day - timedelta(days=(day.weekday() - first_weekday) % 7)


def with_server_tz(value: datetime | None, tz: tzinfo | None = None) -> datetime | None:
    """Read a naive datetime in `tz` (a user's `zone`), or the server's TIMEZONE without one.
    Aware values are returned unchanged.

    Used for query filters, so `after=2026-01-01` means midnight where the user lives.
    """
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=tz or get_settings().timezone)
