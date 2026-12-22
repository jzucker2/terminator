"""Weeks, months and years in SQL, shared by everything that sums by period."""

from typing import Any

from sqlalchemy import ColumnElement, func, literal_column

from app.models.strava import Period
from app.models.user import WeekStart


def bucket(period: Period, local: ColumnElement[Any], week_start: str) -> ColumnElement[Any]:
    """The first moment of the period `local` (a timestamp without a time zone) is in.

    Postgres weeks start on Monday. For another first day, shift every time forward so that
    day lands on a Monday, truncate, and shift the bucket back."""
    shift = (7 - WeekStart(week_start).weekday) % 7  # the column loads as a plain string
    if period is Period.week and shift:
        # `shift` is 1..6, never user input, so a literal is safe here.
        offset: ColumnElement[Any] = literal_column(f"interval '{shift} days'")
        return func.date_trunc(period.value, local + offset) - offset
    return func.date_trunc(period.value, local)
