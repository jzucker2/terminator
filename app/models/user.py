import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import EmailStr, field_validator
from sqlalchemy import Boolean, Column, DateTime, Integer, String, false, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.core.time import known_zones
from app.models.apple_health import MeasurementGoal, MeasurementKind
from app.models.base import Timestamps, UUIDPrimaryKey


class WeekStart(StrEnum):
    monday = "monday"
    sunday = "sunday"

    @property
    def weekday(self) -> int:
        """As date.weekday() numbers it: Monday 0 ... Sunday 6."""
        return 6 if self is WeekStart.sunday else 0


class Units(StrEnum):
    """How the GUI shows distances, elevation, pace and speed. Only display: everything is
    stored, and returned by the API, in SI units."""

    metric = "metric"  # km, m, min/km, km/h
    imperial = "imperial"  # mi, ft, min/mi, mph


class TimeFormat(StrEnum):
    """How the GUI shows times of day. Display only."""

    h24 = "24h"  # 18:14
    h12 = "12h"  # 6:14 PM


class ActivityColumn(StrEnum):
    """Columns the GUI's activity lists can show (display only). The name and the Rename
    button are always there."""

    date = "date"
    sport = "sport"
    distance = "distance"
    moving_time = "moving_time"
    elapsed_time = "elapsed_time"
    pace = "pace"  # pace or speed, by sport
    elevation_gain = "elevation_gain"
    average_heartrate = "average_heartrate"
    max_heartrate = "max_heartrate"
    average_watts = "average_watts"
    kilojoules = "kilojoules"
    calories = "calories"  # from full details only
    temperature = "temperature"  # from full details only
    perceived_exertion = "perceived_exertion"  # from full details only
    elev_high = "elev_high"
    gear = "gear"
    device = "device"
    workout_type = "workout_type"
    kudos = "kudos"
    achievements = "achievements"
    flags = "flags"  # commute, trainer, manual, private


DEFAULT_ACTIVITY_COLUMNS = (
    ActivityColumn.date,
    ActivityColumn.sport,
    ActivityColumn.distance,
    ActivityColumn.moving_time,
    ActivityColumn.pace,
    ActivityColumn.elevation_gain,
)


class GearColumn(StrEnum):
    """Columns the GUI's gear tables can show (display only). The name, the checkbox and
    the status tags (default, not active, ...) are always there."""

    make_model = "make_model"
    strava_distance = "strava_distance"  # Strava's total, including distance added by hand
    activity_distance = "activity_distance"  # summed over the synced activities
    activities = "activities"
    first_used = "first_used"
    last_used = "last_used"
    active = "active"  # in use: ours if set, else not retired on Strava
    running = "running"
    description = "description"


# When a push notification of each kind was last sent (User columns, set by services/push.py):
# derived from Strava's activities, so unlinking Strava clears them (strava.unlink_and_forget).
NOTIFIED_AT_COLUMNS = (
    "run_shoes_notified_at",
    "run_rename_notified_at",
    "workout_notified_at",
    "yoga_notified_at",
    "run_stretch_notified_at",
    "sync_done_notified_at",
)
# The injury check-in reminder's hour (check_in_reminder_hour), in the user's time zone.
CHECK_IN_HOUR_DEFAULT = 19
# The post-run stretch window (stretch_window_h): a stretch workout must start within this many
# hours of the run's end.
STRETCH_WINDOW_DEFAULT_H = 3
STRETCH_WINDOW_MAX_H = 12


DEFAULT_GEAR_COLUMNS = (
    GearColumn.make_model,
    GearColumn.strava_distance,
    GearColumn.activities,
    GearColumn.last_used,
)


def _chosen[C: StrEnum](
    stored: list[str] | None, kind: type[C], defaults: tuple[C, ...]
) -> list[C]:
    """The columns to show, in order, from what's stored: the defaults when nothing (or
    nothing still known) is. Unknown names, such as a column since removed, are skipped."""
    names = {c.value for c in kind}
    known = [kind(c) for c in stored or () if c in names]
    return list(dict.fromkeys(known)) or list(defaults)


def activity_columns(stored: list[str] | None) -> list[ActivityColumn]:
    return _chosen(stored, ActivityColumn, DEFAULT_ACTIVITY_COLUMNS)


def gear_columns(stored: list[str] | None) -> list[GearColumn]:
    return _chosen(stored, GearColumn, DEFAULT_GEAR_COLUMNS)


class UserBase(SQLModel):
    email: EmailStr = Field(unique=True, index=True, max_length=320)
    full_name: str | None = Field(default=None, max_length=255)


STEP_GOAL_MAX = 100_000
TIME_ZONE_MAX = 64  # characters in an IANA time zone's name (the longest is about 30)


class User(UserBase, UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "users"

    hashed_password: str
    is_active: bool = True
    is_superuser: bool = False
    # Bumped by "log out everywhere" (and password changes): every token carries the value
    # it was issued with, and only tokens with the current value are accepted.
    session_epoch: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    # First day of the week on the GUI's home page.
    week_start: WeekStart = Field(
        default=WeekStart.monday,
        sa_column=Column(String(10), nullable=False, server_default=WeekStart.monday.value),
    )
    # Units the GUI shows numbers in (display only; the data stays SI).
    units: Units = Field(
        default=Units.metric,
        sa_column=Column(String(10), nullable=False, server_default=Units.metric.value),
    )
    # 24-hour or 12-hour clock in the GUI (display only).
    time_format: TimeFormat = Field(
        default=TimeFormat.h24,
        sa_column=Column(String(10), nullable=False, server_default=TimeFormat.h24.value),
    )
    # The user's own time zone (IANA, "America/New_York"), for every calendar question asked
    # for them: today, this week, which day something fell on, times shown, the check-in
    # reminder's hour (app.core.time.zone). None: the server's TIMEZONE.
    time_zone: str | None = Field(default=None, max_length=TIME_ZONE_MAX)
    # Off by default, so no edit removes an activity's gear by accident: while it's off the
    # GUI and the API refuse to. Changed only in the GUI's settings, not the API.
    allow_gear_removal: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    # Look up the weather (NWS) / air quality (AirNow) for new outdoor activities
    # (app/worker/followups.py). Off by default: each sends the activity's start location to
    # that service. Superusers can also turn a source off for everyone (server_settings).
    look_up_weather: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    look_up_air_quality: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    # Also look those up from Open-Meteo (worldwide, modelled), for whichever of the two is on:
    # its own choice, off by default, since it sends the start location to one more service.
    look_up_open_meteo: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    # Push notifications to the phone app for new activities there's something to do about
    # (services/push.py): a run's shoes, a workout's preset, a name. Off by default.
    notify_new_activities: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    # With notify_new_activities: for every such activity (true), or only when something is
    # missing (false, the default): a run with no shoes or the default ones, or still named as
    # Strava names it; a workout not named with a preset; yoga still named as Strava names it.
    notify_always: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    # With notify_new_activities: for every run (true), or only when something is missing
    # (false, the default), as notify_always is for every sport. Off by default.
    notify_run_always: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    # With notify_new_activities: each kind of notification on its own (services/push.py), all
    # on by default: a run's shoes, a run's new name, a workout's preset, yoga's new name.
    notify_run_shoes: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=true())
    )
    notify_run_rename: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=true())
    )
    notify_workout: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=true())
    )
    notify_yoga: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=true())
    )
    # When Apple last took a notification of each kind for one of the user's phones (samples
    # don't count): None until one is.
    run_shoes_notified_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    run_rename_notified_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    workout_notified_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    yoga_notified_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    run_stretch_notified_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    sync_done_notified_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # A notification when a Strava sync the user started (Integrations' Sync, POST
    # /strava/sync, linking Strava) finishes (services/push.py). Off by default.
    notify_sync_done: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    # A daily reminder to check in on a current injury without a check-in that day, at
    # check_in_reminder_hour (0 to 23, in the user's time zone). Off by default. When the
    # last one was sent: not derived from Strava, so unlinking keeps it.
    check_in_reminders: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    check_in_reminder_hour: int = Field(
        default=CHECK_IN_HOUR_DEFAULT,
        sa_column=Column(Integer, nullable=False, server_default=str(CHECK_IN_HOUR_DEFAULT)),
    )
    check_in_notified_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # The post-run stretch (services/push.py): a run with no stretch workout (one named with
    # "stretch") starting within stretch_window_h hours of its end is missing one (`stretch`),
    # and, with notify_new_activities, gets a reminder. On by default.
    stretch_reminders: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=true())
    )
    stretch_window_h: int = Field(
        default=STRETCH_WINDOW_DEFAULT_H,
        sa_column=Column(Integer, nullable=False, server_default=str(STRETCH_WINDOW_DEFAULT_H)),
    )
    # A daily step goal, drawn on the steps chart (Measurements); None: no goal.
    daily_step_goal: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    # What the user is aiming for with each measurement kind, {"weight": "lose", ...}: a
    # MeasurementGoal by MeasurementKind; a kind left out has none (no change is judged).
    measurement_goals: dict[str, str] = Field(
        default_factory=dict,
        sa_column=Column(JSONB, nullable=False, server_default="{}"),
    )
    # Steps on the home page (the week's, from Apple Health's daily totals), when there are
    # any: on until the user turns it off (Integrations).
    show_steps_on_home: bool = Field(
        default=True, sa_column=Column(Boolean, nullable=False, server_default=true())
    )
    # Quick names for renaming activities, by Strava sport type (see services/presets.py).
    # None until the user edits them: until then they get DEFAULT_PRESETS.
    name_presets: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    # The workout rotation (see services/rotation.py): {"days": [[name, ...], ...],
    # "show_on_home": bool}. None until the user sets one up.
    workout_rotation: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    # The routine picked for each name preset (see services/rotation.py): {preset's key: routine
    # id}. A link stays when its preset or routine goes, unused, so read them only there.
    preset_routines: dict[str, str] | None = Field(
        default=None, sa_column=Column(JSONB, nullable=True)
    )
    # Columns of the GUI's activity lists, in order (ActivityColumn values). None until the
    # user picks: until then they get DEFAULT_ACTIVITY_COLUMNS. Read with activity_columns().
    activity_columns: list[str] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))
    # Likewise for the gear tables (GearColumn values; DEFAULT_GEAR_COLUMNS until picked).
    gear_columns: list[str] | None = Field(default=None, sa_column=Column(JSONB, nullable=True))


class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=128)


class UserRegister(UserCreate):
    # Needed while sign-ups are by invite: a code from a superuser.
    invite_code: str | None = Field(default=None, max_length=100)


class Signups(SQLModel):
    """Who may sign up on this server (GET /auth/signups), asked before logging in: open
    (anyone), invite (with an invite code) or closed (nobody; an admin makes accounts)."""

    signups: Literal["open", "invite", "closed"]


class AdminUser(UserBase):
    """A user as superusers see them."""

    id: uuid.UUID
    is_active: bool
    is_superuser: bool
    created_at: datetime
    strava_athlete: str | None  # linked athlete's name, or None if not linked
    activity_count: int


class AdminUserUpdate(SQLModel):
    # Superuser rights aren't here on purpose: only the CLI grants them (make superuser).
    is_active: bool


class UserPublic(UserBase):
    id: uuid.UUID
    is_active: bool
    is_superuser: bool  # one of the server's admins (a full Strava sync is theirs only)
    week_start: WeekStart
    units: Units
    time_format: TimeFormat
    # Your time zone (IANA) for today, this week and the days things fell on; null: the
    # server's TIMEZONE (GET /home's `timezone` says which zone it answered in).
    time_zone: str | None
    allow_gear_removal: bool  # set in the GUI's settings only
    look_up_weather: bool  # the weather (NWS) for new outdoor activities
    look_up_air_quality: bool  # the air quality (AirNow) for new outdoor activities
    look_up_open_meteo: bool  # those also from Open-Meteo (worldwide), for whichever is on
    notify_new_activities: bool  # push notifications to the phone app for new activities
    notify_always: bool  # for every one (true) or only when something's missing (false)
    notify_run_always: bool  # the same for runs only (either makes every run get them)
    # Each kind on its own (with notify_new_activities), and when one was last sent (null:
    # never): a run's shoes, a run's new name, a workout's preset, yoga's new name.
    notify_run_shoes: bool
    notify_run_rename: bool
    notify_workout: bool
    notify_yoga: bool
    run_shoes_notified_at: datetime | None
    run_rename_notified_at: datetime | None
    workout_notified_at: datetime | None
    yoga_notified_at: datetime | None
    # The post-run stretch: whether a run with no stretch workout after it (within
    # stretch_window_h hours of its end) is missing one and gets a reminder, and when the last
    # reminder was sent (null: never).
    stretch_reminders: bool
    stretch_window_h: int
    run_stretch_notified_at: datetime | None
    # A notification when a Strava sync you started finishes, and when the last was sent.
    notify_sync_done: bool
    sync_done_notified_at: datetime | None
    # A daily reminder to check in on a current injury without a check-in that day, at
    # check_in_reminder_hour (0 to 23, in your time zone), and when the last was sent.
    check_in_reminders: bool
    check_in_reminder_hour: int
    check_in_notified_at: datetime | None
    daily_step_goal: int | None  # steps a day, drawn on the steps chart; null: none
    # What you're aiming for with each measurement kind ("lose", "gain" or "keep"), so a
    # change since the measurement before reads as toward it or away; a kind left out has none.
    measurement_goals: dict[str, MeasurementGoal]
    show_steps_on_home: bool  # the week's steps on the GUI's home page, when there are any
    # The GUI's activity list columns, in order (the defaults until changed).
    activity_columns: list[ActivityColumn]
    gear_columns: list[GearColumn]  # the GUI's gear table columns, likewise

    @field_validator("activity_columns", mode="before")
    @classmethod
    def _activity_columns(cls, stored: list[str] | None) -> list[ActivityColumn]:
        return activity_columns(stored)

    @field_validator("gear_columns", mode="before")
    @classmethod
    def _gear_columns(cls, stored: list[str] | None) -> list[GearColumn]:
        return gear_columns(stored)


class Preferences(SQLModel):
    """Display preferences. Omitted fields stay as they are."""

    week_start: WeekStart | None = None  # first day of a week, for weekly totals
    units: Units | None = None  # how the GUI shows distances (the API always returns SI)
    time_format: TimeFormat | None = None  # 24h or 12h clock in the GUI (the API returns ISO)
    # Your time zone (IANA, e.g. America/New_York), for today, this week, totals' periods, the
    # days things fell on, times on pages and the check-in reminder's hour; "" goes back to
    # the server's. A `tz` sent with a request (GET /home, GET /rotation) still wins for it.
    time_zone: str | None = Field(default=None, max_length=TIME_ZONE_MAX)
    # Columns of the GUI's activity lists, in order; repeats are dropped. [] restores the
    # defaults.
    activity_columns: list[ActivityColumn] | None = Field(default=None, max_length=50)
    gear_columns: list[GearColumn] | None = Field(default=None, max_length=50)  # likewise
    # Look up the weather (NWS) / air quality (AirNow) for new outdoor activities, sending
    # their start locations there. Each is off until turned on.
    look_up_weather: bool | None = None
    look_up_air_quality: bool | None = None
    # Also from Open-Meteo (worldwide, modelled), for whichever of the two is on; off until
    # turned on.
    look_up_open_meteo: bool | None = None
    # Push notifications to the phone app for new runs, workouts and yoga, to pick shoes, a
    # preset or a name (off until turned on); and whether for every one (`notify_always`) or
    # only when something's missing (the default).
    notify_new_activities: bool | None = None
    notify_always: bool | None = None
    # Whether for every run, even with nothing missing (off until turned on), as
    # `notify_always` is for every sport.
    notify_run_always: bool | None = None
    # Each kind of notification on its own (all on until turned off): a run's shoes, a run's
    # new name, a workout's preset, yoga's new name.
    notify_run_shoes: bool | None = None
    notify_run_rename: bool | None = None
    notify_workout: bool | None = None
    notify_yoga: bool | None = None
    # The post-run stretch (on until turned off): a run with no workout named with "stretch"
    # starting within `stretch_window_h` hours (1 to 12, 3 until changed) of its end is
    # missing one, and with notifications on gets a reminder.
    stretch_reminders: bool | None = None
    stretch_window_h: int | None = Field(default=None, ge=1, le=STRETCH_WINDOW_MAX_H)
    # A notification when a Strava sync you started finishes (off until turned on).
    notify_sync_done: bool | None = None
    # A daily reminder to check in on a current injury without a check-in that day (off until
    # turned on), at `check_in_reminder_hour` (0 to 23, in your time zone; 19 until changed).
    check_in_reminders: bool | None = None
    check_in_reminder_hour: int | None = Field(default=None, ge=0, le=23)
    # Steps a day, drawn on the steps chart (Measurements); 0 removes the goal.
    daily_step_goal: int | None = Field(default=None, ge=0, le=STEP_GOAL_MAX)
    # Goals by measurement kind, merged into yours: {"weight": "lose"} sets weight's and keeps
    # the others; null removes a kind's ({"weight": null}).
    measurement_goals: dict[MeasurementKind, MeasurementGoal | None] | None = None
    # The week's steps on the GUI's home page (from Apple Health), when there are any.
    show_steps_on_home: bool | None = None

    @field_validator("time_zone")
    @classmethod
    def _known_zone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if value and value not in known_zones():
            raise ValueError("Unknown time zone: use an IANA name, such as America/New_York")
        return value


class TokenPair(SQLModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105


class PasswordChange(SQLModel):
    """Your password again (so a stolen login alone can't change it), and the new one."""

    current_password: str = Field(max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class AccountDeletion(SQLModel):
    """Your password again, so a stolen login alone can't delete the account."""

    password: str = Field(max_length=128)


class RefreshRequest(SQLModel):
    refresh_token: str


class NamePresets(SQLModel):
    """Quick names for renaming activities, by Strava sport type."""

    presets: dict[str, list[str]]
    defaults: bool  # true until the user edits them


class NamePresetsUpdate(SQLModel):
    # One sport type's names, in order. Blank and repeated names are dropped; none removes
    # the sport type.
    names: list[str]
