"""Workout rotation schemas (the rules live in users.workout_rotation; no table of their own)."""

import datetime as dt
import uuid

from pydantic import computed_field
from sqlmodel import Field, SQLModel


class RotationRules(SQLModel):
    """A cycle of days, each with its workouts, in order: after the last day comes the first.
    Workouts are your name presets, since they are matched to activities by name. No days means
    no rotation."""

    days: list[list[str]] = Field(default_factory=list)
    show_on_home: bool = True  # also show yesterday, today and tomorrow on the GUI's home page
    # Workouts left out for a while (an injury, a break from one kind of workout): they stay in
    # their days, but aren't planned, and a day whose workouts are all paused is skipped. Only
    # workouts in `days` can be paused; others are dropped. Their totals don't change.
    paused: list[str] = Field(default_factory=list)
    # The routine (its id) for each workout that has one, for any of your name presets, in the
    # rotation or not. Left out (or null) when saving: they stay as they are.
    routines: dict[str, uuid.UUID] | None = None


class RotationRoutine(SQLModel):
    """A workout's routine, to log a workout from (`routine_id` of POST /workouts)."""

    workout: str
    routine_id: uuid.UUID
    name: str  # the routine's


class RotationActivity(SQLModel):
    id: uuid.UUID
    name: str | None  # as shown here: a local rename if there is one
    sport_type: str | None
    start_date: dt.datetime | None
    # Which of this date's rotation day's workouts it counts as; None for anything else,
    # including another day's workout done on this date.
    workout: str | None
    preset_name: str | None  # the name preset it was renamed with, if any
    generic_name: bool  # still named as Strava names new ones ("Morning Activity")
    # "Garmin [device model]" when recorded on a Garmin device (Garmin's attribution, see
    # models.strava.garmin_attribution), else None.
    attribution: str | None = None


class RotationDay(SQLModel):
    date: dt.date
    # The rotation day (1 is the first), or None: nothing from the rotation was done
    # (yesterday), or there is no rotation.
    rotation_day: int | None
    workouts: list[str]  # that rotation day's workouts
    done: list[str]  # those of them done on this date
    remaining: list[str]  # those not done (yet)
    activities: list[RotationActivity]  # everything done on this date, oldest first
    routines: list[RotationRoutine] = Field(default_factory=list)  # of `workouts`, if any

    @computed_field  # type: ignore[prop-decorator]
    @property
    def garmin_devices(self) -> list[str]:
        """The Garmin devices this date's activities were recorded on (Garmin's attribution for
        what's built from them, as for totals)."""
        return sorted({a.attribution for a in self.activities if a.attribution})


class RotationStatus(SQLModel):
    """What you did yesterday, what's on today (and how much of it is done) and what's next
    tomorrow. Dates are in the time zone the caller asked for (`tz` on GET /rotation and GET
    /home), or the server's TIMEZONE without one."""

    days: list[list[str]]
    paused: list[str]  # workouts left out for now (see RotationRules)
    yesterday: RotationDay
    today: RotationDay
    tomorrow: RotationDay
