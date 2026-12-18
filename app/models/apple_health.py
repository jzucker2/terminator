"""Body measurements and daily totals from Apple Health (app/services/apple_health.py).

Health data: kept only for its user, deleted with the account, never sent on (outbound
webhooks carry activities only), and in metrics only as counts of samples received.

Each measurement's `kind` is a plain string, one of `MeasurementKind`; what each kind is (its
HealthKit type, unit and sensible range) is in `KINDS`. Adding a kind is a new member there
and a new entry in `KINDS`: no migration.

Daily totals (steps, distance, ...) are a different shape: one value per user, kind and day,
the day's total as Health counts it (it removes the overlap between the phone and the watch),
in `apple_health_daily`. Their kinds are `DailyKind`, described in `DAILY_KINDS`, likewise.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated

from pydantic import StringConstraints
from sqlalchemy import Column, DateTime, ForeignKey, Index, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey

SAMPLE_ID_MAX = 100
# A client's own id for a measurement it adds (its retries send the same one).
CLIENT_ID_MAX = 100
SOURCE_NAME_MAX = 100
TYPE_MAX = 100


class MeasurementKind(StrEnum):
    weight = "weight"
    waist = "waist"
    body_fat = "body_fat"
    lean_body_mass = "lean_body_mass"
    bmi = "bmi"
    height = "height"


class MeasurementGoal(StrEnum):
    """What the user is aiming for with a kind (users.measurement_goals): a change since the
    measurement before reads as toward it or away from it (services/apple_health.verdict)."""

    lose = "lose"  # down is toward it
    gain = "gain"  # up is toward it
    keep = "keep"  # within the kind's keep_within either way is toward it


class Quantity(StrEnum):
    """What a kind measures, which decides its stored unit, the units it's sent in and how
    it's shown."""

    mass = "mass"  # stored in kg; sent in kg, g, lb or st; shown in kg or lb
    length = "length"  # stored in m; sent in m, cm, mm, in or ft; shown in cm or in
    fraction = "fraction"  # stored 0 to 1; sent as % (0 to 100) or fraction (0 to 1)
    number = "number"  # no unit (BMI, steps)
    energy = "energy"  # stored in kcal; sent in kcal, Cal or kJ


class Source(StrEnum):
    health = "health"  # sent from Apple Health
    manual = "manual"  # added by hand


@dataclass(frozen=True)
class KindInfo:
    label: str
    quantity: Quantity
    healthkit: str  # its HKQuantityTypeIdentifier, which uploads may send in place of the kind
    low: float  # the sensible range, in the stored unit; anything outside it is refused
    high: float
    # A change no bigger than this (in the stored unit) counts as kept, for a `keep` goal:
    # day-to-day noise (water, a different scale, a tape measured a little differently).
    keep_within: float


KINDS: dict[MeasurementKind, KindInfo] = {
    MeasurementKind.weight: KindInfo(
        "Weight", Quantity.mass, "HKQuantityTypeIdentifierBodyMass", 1, 650, 0.5
    ),
    MeasurementKind.waist: KindInfo(
        "Waist", Quantity.length, "HKQuantityTypeIdentifierWaistCircumference", 0.2, 3, 0.01
    ),
    MeasurementKind.body_fat: KindInfo(
        "Body fat",
        Quantity.fraction,
        "HKQuantityTypeIdentifierBodyFatPercentage",
        0.01,
        0.8,
        0.005,  # half a percentage point
    ),
    MeasurementKind.lean_body_mass: KindInfo(
        "Lean body mass", Quantity.mass, "HKQuantityTypeIdentifierLeanBodyMass", 1, 400, 0.5
    ),
    MeasurementKind.bmi: KindInfo(
        "BMI", Quantity.number, "HKQuantityTypeIdentifierBodyMassIndex", 5, 150, 0.2
    ),
    MeasurementKind.height: KindInfo(
        "Height", Quantity.length, "HKQuantityTypeIdentifierHeight", 0.3, 2.8, 0.01
    ),
}

# The stored unit of each quantity, as the API reports it.
STORED_UNIT = {
    Quantity.mass: "kg",
    Quantity.length: "m",
    Quantity.fraction: "fraction",
    Quantity.number: "count",
    Quantity.energy: "kcal",
}

# The units each quantity may be sent in, as factors to the stored unit. HealthKit's percent
# unit (`HKUnit.percent()`) gives 0 to 1: send those as "fraction", not "%".
UNITS: dict[Quantity, dict[str, float]] = {
    Quantity.mass: {"kg": 1.0, "g": 0.001, "lb": 0.45359237, "st": 6.35029318},
    Quantity.length: {"m": 1.0, "cm": 0.01, "mm": 0.001, "in": 0.0254, "ft": 0.3048},
    Quantity.fraction: {"fraction": 1.0, "%": 0.01},
    Quantity.number: {"count": 1.0},
    Quantity.energy: {"kcal": 1.0, "Cal": 1.0, "kJ": 1 / 4.184},
}

BY_HEALTHKIT = {info.healthkit: kind for kind, info in KINDS.items()}


def kind_for(name: str) -> MeasurementKind | None:
    """The kind a sample's `type` names: ours ("weight") or HealthKit's identifier."""
    try:
        return MeasurementKind(name)
    except ValueError:
        return BY_HEALTHKIT.get(name)


class AppleHealthMeasurement(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "apple_health_measurements"
    __table_args__ = (
        # A sample sent again replaces itself. Rows added by hand have no sample id (and NULLs
        # never clash).
        UniqueConstraint("user_id", "sample_id", name="uq_apple_health_measurements_sample"),
        # A measurement added again with the same client id is the same one (a retry).
        UniqueConstraint("user_id", "client_id", name="uq_apple_health_measurements_client"),
        Index("ix_apple_health_measurements_kind", "user_id", "kind", "measured_at"),
        Index("ix_apple_health_measurements_changed", "user_id", "updated_at"),  # GET /changes
    )

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    kind: str = Field(max_length=40)  # a MeasurementKind
    value: float  # in the kind's stored unit (STORED_UNIT)
    measured_at: datetime = Field(sa_type=DateTime(timezone=True))
    source: str = Field(max_length=12)  # a Source
    # The sample's id in Apple Health (its UUID), or one made from its kind and time when an
    # upload didn't send one. None for rows added by hand.
    sample_id: str | None = Field(default=None, max_length=SAMPLE_ID_MAX)
    # The app or device that recorded it, as Apple Health says ("Withings", "Ada's iPhone").
    source_name: str | None = Field(default=None, max_length=SOURCE_NAME_MAX)
    # The id a client gave a measurement it added by hand (POST /apple-health/measurements'
    # `client_id`), so a retry of the same request finds it instead of storing it twice. None
    # without one, and for samples.
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)


class SampleIn(SQLModel):
    """One sample from Apple Health."""

    # Its id in Apple Health (the HKSample's UUID). Without one, the kind and time stand in:
    # a later sample of the same kind at the same moment replaces it.
    id: str | None = Field(default=None, min_length=1, max_length=SAMPLE_ID_MAX)
    # A kind ("weight") or its HealthKit identifier ("HKQuantityTypeIdentifierBodyMass").
    type: str = Field(min_length=1, max_length=TYPE_MAX)
    value: float
    unit: str | None = None  # one of the kind's units; the stored unit if left out
    date: datetime  # when it was measured; without an offset, in the owner's time zone
    source_name: str | None = Field(default=None, max_length=SOURCE_NAME_MAX)


MAX_SAMPLES = 1000  # per upload


class HealthUpload(SQLModel):
    samples: list[SampleIn] = Field(default_factory=list, max_length=MAX_SAMPLES)
    # Ids of samples deleted in Apple Health since the last upload: deleted here too.
    deleted: list[Annotated[str, StringConstraints(max_length=SAMPLE_ID_MAX)]] = Field(
        default_factory=list, max_length=MAX_SAMPLES
    )
    # Daily totals (steps, distance, ...): each replaces that day's total of its kind.
    daily: list["DailyIn"] = Field(default_factory=list, max_length=MAX_SAMPLES)


class SampleRefused(SQLModel):
    index: int  # its place in `samples`, from 0
    id: str | None
    error: str


class HealthUploadResult(SQLModel):
    stored: int  # new
    updated: int  # sent before, now changed
    unchanged: int  # sent before, the same
    deleted: int
    refused: list[SampleRefused]
    daily: "DailyUploadResult"  # what became of `daily`


class MeasurementCreate(SQLModel):
    """A measurement added by hand."""

    kind: MeasurementKind
    value: float
    unit: str | None = None  # one of the kind's units; the stored unit if left out
    measured_at: datetime | None = None  # now if left out; without an offset, your time zone
    # The client's own id for it (the phone app's local id), the same on every retry: if you
    # have a measurement with it already, that one is returned (200) and nothing is stored.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)


class MeasurementPublic(SQLModel):
    id: uuid.UUID
    kind: MeasurementKind
    value: float  # in `unit`, the kind's stored unit
    unit: str
    measured_at: datetime
    source: Source
    source_name: str | None
    sample_id: str | None
    client_id: str | None  # the client's id for one added by hand, if it sent one


class KindPublic(SQLModel):
    kind: MeasurementKind
    label: str
    healthkit: str
    unit: str  # stored and returned in this
    units: list[str]  # may be sent in any of these
    low: float  # the sensible range, in `unit`
    high: float
    # For a `keep` goal (GET /users/me's measurement_goals): a change since the measurement
    # before no bigger than this, in `unit`, counts as kept.
    keep_within: float


# --- Daily totals -------------------------------------------------------------------------


class DailyKind(StrEnum):
    steps = "steps"
    running_steps = "running_steps"
    walking_running_distance = "walking_running_distance"
    flights_climbed = "flights_climbed"
    active_energy = "active_energy"


@dataclass(frozen=True)
class DailyInfo:
    label: str
    quantity: Quantity
    # Its HKQuantityTypeIdentifier, which uploads may send in place of the kind; None for one
    # the phone works out itself (running steps: the steps inside the day's running workouts).
    healthkit: str | None
    high: float  # the most a day can have, in the stored unit; more is refused


DAILY_KINDS: dict[DailyKind, DailyInfo] = {
    DailyKind.steps: DailyInfo(
        "Steps", Quantity.number, "HKQuantityTypeIdentifierStepCount", 300_000
    ),
    DailyKind.running_steps: DailyInfo("Running steps", Quantity.number, None, 300_000),
    DailyKind.walking_running_distance: DailyInfo(
        "Walking + running distance",
        Quantity.length,
        "HKQuantityTypeIdentifierDistanceWalkingRunning",
        400_000,
    ),
    DailyKind.flights_climbed: DailyInfo(
        "Flights climbed", Quantity.number, "HKQuantityTypeIdentifierFlightsClimbed", 5_000
    ),
    DailyKind.active_energy: DailyInfo(
        "Active energy", Quantity.energy, "HKQuantityTypeIdentifierActiveEnergyBurned", 20_000
    ),
}
DAILY_BY_HEALTHKIT = {i.healthkit: k for k, i in DAILY_KINDS.items() if i.healthkit}
# The units daily totals may be sent in: the measurements' (UNITS), plus km and mi for
# distance, which only a day's total needs (a waist or a height in km would be a mistake).
DAILY_UNITS: dict[Quantity, dict[str, float]] = {
    **UNITS,
    Quantity.length: {**UNITS[Quantity.length], "km": 1000.0, "mi": 1609.344},
}
EARLIEST_DAY = date(1990, 1, 1)  # days before this are refused


def daily_kind_for(name: str) -> DailyKind | None:
    """The daily kind a total's `type` names: ours ("steps") or HealthKit's identifier."""
    try:
        return DailyKind(name)
    except ValueError:
        return DAILY_BY_HEALTHKIT.get(name)


class AppleHealthDaily(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "apple_health_daily"
    __table_args__ = (
        # A day's total sent again (later that day, or corrected) replaces itself.
        UniqueConstraint("user_id", "kind", "day", name="uq_apple_health_daily_day"),
        Index("ix_apple_health_daily_changed", "user_id", "updated_at"),  # GET /changes
    )

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    kind: str = Field(max_length=40)  # a DailyKind
    day: date  # the phone's calendar day
    value: float  # in the kind's stored unit (STORED_UNIT)


class DailyIn(SQLModel):
    """One day's total of one kind, as Health counts it (HKStatisticsCollectionQuery with
    cumulativeSum, a day at a time)."""

    # A daily kind ("steps") or its HealthKit identifier ("HKQuantityTypeIdentifierStepCount").
    type: str = Field(min_length=1, max_length=TYPE_MAX)
    date: date  # the day, in the phone's calendar
    value: float
    unit: str | None = None  # one of the kind's units; the stored unit if left out


class DailyRefused(SQLModel):
    index: int  # its place in `daily`, from 0
    error: str


class DailyUploadResult(SQLModel):
    stored: int = 0  # days new for that kind
    updated: int = 0  # sent before, now changed
    unchanged: int = 0
    refused: list[DailyRefused] = Field(default_factory=list)


class DayPublic(SQLModel):
    """One day's totals; None for what wasn't sent."""

    day: date
    steps: int | None
    running_steps: int | None
    # Steps less running steps: only when both were sent.
    walking_steps: int | None
    walking_running_distance_m: float | None
    flights_climbed: int | None
    active_energy_kcal: float | None


class DailyKindPublic(SQLModel):
    kind: DailyKind
    label: str
    healthkit: str | None  # None: the phone works it out (see the docs)
    unit: str  # stored and returned in this
    units: list[str]  # may be sent in any of these
    high: float  # the most a day may have, in `unit`


HealthUpload.model_rebuild()
HealthUploadResult.model_rebuild()
