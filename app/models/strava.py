import re
import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from pydantic import computed_field
from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    String,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey
from app.models.conditions import ConditionsSummary

# Strava's workout_type codes worth showing (the rest are the defaults: 0 runs, 10 rides).
WORKOUT_TYPES = {1: "Race", 2: "Long run", 3: "Workout", 11: "Race", 12: "Workout"}


# Strava names new activities "<time of day> <sport>", such as "Morning Run" or "Evening Weight
# Training". An activity still named like that hasn't been renamed. The sports are Strava's
# English labels; a name with a label not listed here counts as renamed.
GENERIC_TIMES = ("Morning", "Lunch", "Afternoon", "Evening", "Night")
GENERIC_SPORTS = (
    "Activity",
    "Run", "Trail Run", "Virtual Run",
    "Ride", "Mountain Bike Ride", "Gravel Ride", "E-Bike Ride", "E-Mountain Bike Ride",
    "Virtual Ride", "Velomobile", "Handcycle", "Wheelchair",
    "Walk", "Hike", "Snowshoe",
    "Swim",
    "Workout", "Weight Training", "Yoga", "Pilates", "HIIT", "CrossFit", "Crossfit",
    "Elliptical", "Stair-Stepper", "Row", "Rowing", "Virtual Row",
    "Alpine Ski", "Nordic Ski", "Backcountry Ski", "Roller Ski", "Snowboard",
    "Ice Skate", "Inline Skate", "Skateboard",
    "Kayaking", "Canoe", "Stand Up Paddling", "Surf", "Sail", "Windsurf", "Kitesurf",
    "Rock Climb", "Golf", "Tennis", "Pickleball", "Padel", "Badminton", "Squash",
    "Table Tennis", "Racquetball", "Soccer",
)  # fmt: skip
# Both Python's re and Postgres's `~` read it the same way.
GENERIC_NAME_PATTERN = (
    f"^({'|'.join(GENERIC_TIMES)}) ({'|'.join(re.escape(s) for s in GENERIC_SPORTS)})$"
)
_GENERIC_NAME = re.compile(GENERIC_NAME_PATTERN)


def is_generic_name(name: str | None) -> bool:
    """Whether `name` is one Strava gives new activities (so not renamed yet)."""
    return name is not None and _GENERIC_NAME.match(name) is not None


GARMIN = "Garmin"


def garmin_attribution(device_name: str | None) -> str | None:
    """The attribution Garmin's API brand guidelines ask for beside data from one of its
    devices, "Garmin [device model]" (Strava's `device_name`, such as "Garmin Forerunner 265"),
    or None if it wasn't recorded on a Garmin device (or the device isn't known: Strava names it
    only in an activity's full details)."""
    name = " ".join((device_name or "").split())
    brand, _, model = name.partition(" ")
    if brand.lower() != GARMIN.lower():
        return None
    return f"{GARMIN} {model}" if model else GARMIN


class StravaAccount(UUIDPrimaryKey, Timestamps, table=True):
    """A user's linked Strava athlete. OAuth tokens are Fernet-encrypted at rest."""

    __tablename__ = "strava_accounts"

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    )
    athlete_id: int = Field(sa_type=BigInteger, unique=True, index=True)
    firstname: str | None = None
    lastname: str | None = None
    scope: str | None = None
    access_token_enc: str
    refresh_token_enc: str
    expires_at: datetime = Field(sa_type=DateTime(timezone=True))
    last_synced_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # An unfinished full sync's place (strava.sync_activities): Strava lists a full sync
    # newest first, so `backfill_before` is the start of the oldest activity stored so far, and
    # `backfill_started_at` when that full sync began (it becomes `last_synced_at` once one
    # finishes). Both None when no full sync is unfinished.
    backfill_before: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    backfill_started_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # When a Strava webhook event for this athlete was last handled (an activity added,
    # changed or deleted on Strava): None until one is (or without the webhook).
    last_event_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class StravaAccountPublic(SQLModel):
    athlete_id: int
    firstname: str | None
    lastname: str | None
    scope: str | None
    # When the last completed sync began: everything Strava listed then is here.
    last_synced_at: datetime | None
    # When the server last handled a webhook event from Strava for you (an activity added,
    # changed or deleted there); null until one, and always without the webhook.
    last_event_at: datetime | None = None
    # Whether this server gets Strava's webhook events: new activities arrive within a minute
    # or so; otherwise only with a sync.
    webhook: bool = False


class ActivityBase(SQLModel):
    strava_id: int = Field(sa_type=BigInteger, unique=True, index=True)
    name: str | None = None
    sport_type: str | None = Field(default=None, index=True)
    start_date: datetime | None = Field(default=None, sa_type=DateTime(timezone=True), index=True)
    # Wall-clock time where the activity happened (no tz), as Strava reports it.
    start_date_local: datetime | None = Field(default=None, sa_type=DateTime(timezone=False))
    timezone: str | None = None
    distance_m: float | None = None
    moving_time_s: int | None = None
    elapsed_time_s: int | None = None
    total_elevation_gain_m: float | None = None
    average_speed_mps: float | None = None
    max_speed_mps: float | None = None
    average_heartrate: float | None = None
    max_heartrate: float | None = None
    elev_high_m: float | None = None  # highest and lowest points, metres above sea level
    elev_low_m: float | None = None
    # Where it started and finished (none for indoor or manual activities).
    start_lat: float | None = None
    start_lng: float | None = None
    end_lat: float | None = None
    end_lng: float | None = None
    achievement_count: int | None = None
    kudos_count: int | None = None
    # Strava's code for runs and rides: 1 race, 2 long run, 3 workout (runs); 11 race,
    # 12 workout (rides); 0 and 10 are the defaults. See WORKOUT_TYPES.
    workout_type: int | None = None
    # The recording device ("Garmin Forerunner 265"). Full details always have it; a sync sets
    # it only when the summary does, and never clears it.
    device_name: str | None = None
    average_watts: float | None = None
    kilojoules: float | None = None
    # From an activity's full details only (syncs page through summaries, which lack them),
    # so syncs never set or clear these. See `detail_values` in services/strava.py.
    description: str | None = None  # also in `raw`, with our edit note
    calories_kcal: float | None = None  # Strava's estimate; 0 means it had none
    average_temp_c: float | None = None  # from the recording device's sensor
    perceived_exertion: float | None = None  # the athlete's own rating, 1 (easy) to 10
    # When its full details were last fetched; None if only its summary has been stored.
    details_fetched_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    trainer: bool | None = None
    commute: bool | None = None
    manual: bool | None = None
    private: bool | None = None
    summary_polyline: str | None = None
    # Strava gear id (e.g. "g123" for shoes, "b123" for bikes); details in strava_gear.
    gear_id: str | None = Field(default=None, index=True)
    # A name given here only (a local rename), shown instead of `name`. Syncs never change
    # it; renaming on Strava clears it.
    local_name: str | None = Field(default=None, max_length=255)
    # The name preset it was renamed with (here or on Strava), so it's known to be that
    # workout, not just named like it. Renaming with a custom name clears it; syncs never
    # change it.
    preset_name: str | None = Field(default=None, max_length=255)


class StravaActivity(ActivityBase, UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "strava_activities"
    # Only the few activities waiting for a deletion check: keeps check_unlisted's query and
    # the terminator_activities_unlisted count at scrape time cheap however big the table.
    __table_args__ = (
        Index(
            "ix_strava_activities_unlisted",
            "user_id",
            "start_date",
            postgresql_where=text("unlisted_at IS NOT NULL"),
        ),
        # What changed since a time (GET /changes).
        Index("ix_strava_activities_changed", "user_id", "updated_at"),
    )

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    # The Strava athlete this activity came from. Lets us drop a previous athlete's
    # activities when a user links a different Strava account. Nullable only for rows
    # synced before this column existed.
    athlete_id: int | None = Field(default=None, sa_type=BigInteger, index=True)
    # Full Strava payload, so new fields can be backfilled without re-fetching.
    raw: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    # When a details job found Strava doesn't have it (deleted, or no longer this athlete's),
    # so backfills stop choosing it; fetching its full details clears it.
    details_gone_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # Which `DETAILS_VERSION` (services/strava.py) stored its full details. Older than the
    # current one counts as missing, so backfills and the nightly trickle fetch them again.
    # Internal, like details_gone_at: not in the API.
    details_version: int | None = None
    # When Strava last showed it to us (a sync listing it, full details, an edit's answer). With
    # STRAVA_FORGET_UNLISTED, a finished sync marks the activities in what it covered that
    # Strava didn't list (`unlisted_at`), and a job deletes those Strava confirms are gone, as
    # its API Policy asks: see `mark_unlisted` and `check_unlisted` in services/strava.py. None
    # for rows stored before 0.35.0, until a sync lists them.
    seen_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # When a sync first didn't list it, until Strava is asked (`check_unlisted`) or shows it
    # again (any upsert clears it). Internal: not in the API.
    unlisted_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class StravaBestEffort(UUIDPrimaryKey, table=True):
    """One of a run's best efforts (Strava's fastest 400m, 1K, mile, 5K, ... inside it), from
    its full details: replaced whole whenever details with `best_efforts` are stored, kept by
    an answer without them (`strava.store_best_efforts`). Derived from Strava data, so it goes
    with its activity (cascade), as Strava's API Policy asks. No `user_id`: an activity moves to
    another user when its athlete is relinked, so records join through the activity."""

    __tablename__ = "strava_best_efforts"

    activity_id: uuid.UUID = Field(
        sa_column=Column(
            ForeignKey("strava_activities.id", ondelete="CASCADE"), index=True, nullable=False
        )
    )
    name: str = Field(max_length=50)  # Strava's: "400m", "1K", "1 mile", "5K", "Half-Marathon"
    distance_m: float
    elapsed_time_s: int
    moving_time_s: int | None = None
    # Strava's rank of it among the athlete's own when it was recorded (1 to 3), or None.
    pr_rank: int | None = None


class GearKind(StrEnum):
    shoe = "shoe"
    bike = "bike"
    other = "other"


def gear_kind(gear_id: str) -> GearKind:
    """Strava gear ids start with "g" for shoes and "b" for bikes."""
    return {"g": GearKind.shoe, "b": GearKind.bike}.get(gear_id[:1], GearKind.other)


class GearBase(SQLModel):
    strava_id: str = Field(unique=True, index=True)  # e.g. "g28416614"
    kind: GearKind = Field(sa_type=String)
    name: str | None = None
    brand_name: str | None = None
    model_name: str | None = None
    description: str | None = None
    primary: bool | None = None  # Strava's default gear of its kind (changed only on Strava)
    # Strava's "retired" flag, when its gear payload has one (its docs don't list it).
    retired: bool | None = None
    # Strava's running total for this gear, including distance added by hand in Strava.
    distance_m: float | None = None
    # When these details were last fetched (or found missing) from Strava.
    fetched_at: datetime = Field(sa_type=DateTime(timezone=True))
    # Strava returned 404 at fetched_at (the athlete deleted the gear). Earlier details, if
    # any, are kept.
    deleted_in_strava: bool = False
    # Ours, set in the GUI or with PATCH /gear; syncs never change them (like an activity's
    # local_name). None follows Strava or a guess: see GearPublic.active and .running.
    is_active: bool | None = None
    is_running: bool | None = None
    # Our default of its kind, overriding Strava's `primary` here only (Strava's API can't
    # change that). At most one per user and kind: see services/gear.set_local_default.
    local_default: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )


class StravaGear(GearBase, UUIDPrimaryKey, Timestamps, table=True):
    """Shoes and bikes, fetched from Strava for the gear ids seen on activities."""

    __tablename__ = "strava_gear"
    # At most one local default per user and kind.
    __table_args__ = (
        Index(
            "uq_strava_gear_local_default",
            "user_id",
            "kind",
            unique=True,
            postgresql_where=text("local_default"),
        ),
    )

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    athlete_id: int = Field(sa_type=BigInteger, index=True)
    raw: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))


class GearUsage(SQLModel):
    """Computed from the stored activities that use this gear."""

    activity_count: int
    activity_distance_m: float
    first_used_at: datetime | None
    last_used_at: datetime | None


class GearPublic(GearBase, GearUsage):
    # The default of its kind in this app: the local default if one of its kind is set,
    # otherwise Strava's primary.
    default: bool = False

    @computed_field  # type: ignore[prop-decorator]
    @property
    def active(self) -> bool:
        """`is_active` if set, otherwise active unless Strava says it's retired."""
        return self.is_active if self.is_active is not None else not self.retired

    @computed_field  # type: ignore[prop-decorator]
    @property
    def running(self) -> bool:
        """`is_running` if set, otherwise true for shoes."""
        return self.is_running if self.is_running is not None else self.kind == GearKind.shoe


class GearDefaults(SQLModel):
    """The default gear of each kind (see GearPublic.default); None when there's none."""

    bike: GearPublic | None
    shoe: GearPublic | None


class GearUpdate(SQLModel):
    """Our own fields for gear. Leave a field out to keep it."""

    is_active: bool | None = None  # null: follow Strava (active unless retired)
    is_running: bool | None = None  # null: shoes are, the rest aren't
    # true: the local default of its kind, here only (replacing any other of its kind);
    # false: not the local default (with none of its kind, Strava's primary is the default).
    local_default: bool | None = None


class GearBulkUpdate(SQLModel):
    """The same change to several items of gear."""

    gear_ids: list[str] = Field(min_length=1, max_length=500)
    is_active: bool | None = None
    is_running: bool | None = None


class GearBulkResult(SQLModel):
    updated: int  # how many of the ids were yours (the rest are skipped)


class GearRefresh(SQLModel):
    """Gear jobs asked for: one per bike or pair of shoes, each fetching it from Strava."""

    queued: int  # new jobs
    already_queued: int  # gear with a job pending already (left as it is)


class ActivityPublic(ActivityBase):
    id: uuid.UUID

    @computed_field  # type: ignore[prop-decorator]
    @property
    def attribution(self) -> str | None:
        """ "Garmin [device model]" if it was recorded on a Garmin device, which Garmin asks to
        be kept with the data wherever it's shown or sent on; null otherwise, or while its
        device isn't known (Strava names it in full details only)."""
        return garmin_attribution(self.device_name)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def generic_name(self) -> bool:
        """True while it has a name Strava gives new activities ("Morning Run"), so it hasn't
        been renamed; a local rename counts."""
        return is_generic_name(self.local_name or self.name)

    # What it's missing, as a new activity's notification would say (`terminator.missing`):
    # a run `shoes` (none, or the default ones), `name` (still Strava's) and `stretch` (no
    # post-run stretch after it, unless the owner turned that off), a workout `preset`, yoga
    # `name`; [] for anything else, or once it has them. The API fills it in; webhooks leave it
    # out.
    missing: list[str] = Field(default_factory=list)
    # Its weather and air quality in a few figures, for lists (null if nothing was found, and
    # for indoor activities): see ConditionsSummary. The API fills it in; webhooks leave it out
    # (they have the full readings).
    conditions_summary: ConditionsSummary | None = None


class ActivityDetail(ActivityPublic):
    """One activity, with Strava's full stored payload."""

    created_at: datetime
    updated_at: datetime
    raw: dict[str, Any]


class ActivityRename(SQLModel):
    name: str = Field(min_length=1, max_length=255)
    # True: rename on Strava too (needs the activity:write permission) and add a note to its
    # description. False: rename here only; Strava keeps its name and syncs won't undo it.
    strava: bool = True
    # True: `name` is one of your name presets, and the activity is linked to it
    # (`preset_name`), so the workout rotation counts it as that workout. 422 if it isn't one.
    # False clears any link.
    preset: bool = False


class ActivityEdit(SQLModel):
    """Changes to make on Strava. Leave a field out to keep it; at least one is needed."""

    sport_type: str | None = None  # one of Strava's sport types, e.g. "Run", "Workout"
    gear_id: str | None = None  # one of your gear ids (GET /gear)
    # Take the gear off the activity. Refused (403) unless "Allow removing gear" is on in
    # Settings; gear_id null is refused (422), so nothing removes gear by accident.
    remove_gear: bool = False
    description: str | None = Field(default=None, max_length=10_000)  # "" empties it
    commute: bool | None = None
    trainer: bool | None = None


class ActivityCount(SQLModel):
    count: int
    # Sport type -> count, largest first. Activities without one are under "unknown".
    by_sport_type: dict[str, int]


class Period(StrEnum):
    week = "week"  # starts Monday
    month = "month"
    year = "year"


class ActivitySums(SQLModel):
    count: int
    distance_m: float
    moving_time_s: int
    elapsed_time_s: int
    total_elevation_gain_m: float


class ActivityTotalsBucket(ActivitySums):
    start: date  # first day of the period, in `timezone` (yours, or the server's)
    sport_type: str | None = None  # set when by_sport=true ("unknown" if missing)
    preset: str | None = None  # set when by_preset=true: the name preset, as you spell it


class ActivityTotals(SQLModel):
    period: Period
    timezone: str  # the time zone the periods are in: yours, or the server's TIMEZONE
    week_start: str  # first day of a week bucket: "monday" or "sunday"
    by_sport: bool
    by_preset: bool = False  # buckets per preset; activities that aren't one are left out
    # Oldest first. Periods with no activities are left out.
    buckets: list[ActivityTotalsBucket]
    total: ActivitySums  # everything in the buckets
    # The Garmin devices ("Garmin Forerunner 265") that recorded any of the activities summed:
    # Garmin asks totals built from its devices' data to name them. Sorted; empty if none.
    garmin_devices: list[str] = []


class BestEffortPublic(SQLModel):
    """A best effort: Strava's fastest stretch of a distance inside one run."""

    name: str  # Strava's: "5K", "1 mile", ...
    distance_m: float
    elapsed_time_s: int
    moving_time_s: int | None
    pr_rank: int | None  # Strava's rank of it among your own when recorded (1 to 3)


class RecordEffort(BestEffortPublic):
    """A best effort among your fastest at its distance, with the run it was in."""

    activity_id: uuid.UUID
    activity_name: str | None  # as the activity shows it (a local rename first)
    start_date: datetime
    sport_type: str | None
    attribution: str | None  # "Garmin Forerunner 265" when recorded on a Garmin


class DistanceRecords(SQLModel):
    name: str
    distance_m: float
    efforts: list[RecordEffort]  # fastest first


class ActivityRecords(SQLModel):
    """Your fastest best efforts per distance among the runs that match the filters."""

    distances: list[DistanceRecords]  # shortest distance first
    # Runs among those that have no full details yet (so no best efforts stored): backfills
    # and the nightly trickle fetch them, and the activity's page can.
    runs_without_details: int
    # The Garmin devices that recorded any of the efforts listed, for the attribution beside them.
    garmin_devices: list[str]
    # The years with best efforts, newest first, in your time zone: every one, whatever the
    # filters, to offer as periods (`after`/`before` for one), as the web app's Records page does.
    years: list[int]


class ActivityPage(SQLModel):
    items: list[ActivityPublic]
    total: int
    limit: int
    offset: int
    # Send as `cursor` for the next page (right after this one's last, whatever was added or
    # deleted meanwhile); null on the last page.
    next_cursor: str | None = None


class JobAccepted(SQLModel):
    job_id: str
    status: str
    # True when an earlier job for the same work was still queued or running, and is
    # returned instead of a new one.
    already_queued: bool = False
    # A Strava sync's: whether it gets everything (asked for, or the account's first), which
    # may differ from what was asked when an earlier sync is returned. Null for other jobs, and
    # for a sync another request is still queueing.
    full: bool | None = None


class JobStatus(SQLModel):
    job_id: str
    status: str
    result: Any | None = None
    error: str | None = None
    # A Strava sync's, as in JobAccepted (as it decided when it started, once it has). Null
    # for other jobs.
    full: bool | None = None
