from datetime import date, datetime, timedelta

from app.core.config import get_settings


def now() -> datetime:
    """The current time in the server's TIMEZONE. The one clock for calendar questions
    ("today", "this week"); tests replace it to run on chosen days."""
    return datetime.now(get_settings().timezone)


def today() -> date:
    """Today's date in the server's TIMEZONE (see `now`)."""
    return now().date()


def week_start(day: date, first_weekday: int) -> date:
    """The first day of `day`'s week, for weeks starting on `first_weekday` (date.weekday()
    numbering: 0 Monday ... 6 Sunday; see WeekStart.weekday)."""
    return day - timedelta(days=(day.weekday() - first_weekday) % 7)


def with_server_tz(value: datetime | None) -> datetime | None:
    """Read a naive datetime in the server's TIMEZONE. Aware values are returned unchanged.

    Used for query filters, so `after=2026-01-01` means midnight where the server's user lives.
    """
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=get_settings().timezone)
