"""Body measurements from Apple Health, or added by hand (app/services/apple_health.py).

Health data: kept only for its user, deleted with the account, never sent on (outbound
webhooks carry activities only), and in metrics only as counts of samples received.

Each measurement's `kind` is a plain string, one of `MeasurementKind`; what each kind is (its
HealthKit type, unit and sensible range) is in `KINDS`. Adding a kind is a new member there
and a new entry in `KINDS`: no migration.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Annotated

from pydantic import StringConstraints
from sqlalchemy import Column, DateTime, ForeignKey, Index, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey

SAMPLE_ID_MAX = 100
SOURCE_NAME_MAX = 100
TYPE_MAX = 100


class MeasurementKind(StrEnum):
    weight = "weight"
    waist = "waist"
    body_fat = "body_fat"
    lean_body_mass = "lean_body_mass"
    bmi = "bmi"
    height = "height"


class Quantity(StrEnum):
    """What a kind measures, which decides its stored unit, the units it's sent in and how
    it's shown."""

    mass = "mass"  # stored in kg; sent in kg, g, lb or st; shown in kg or lb
    length = "length"  # stored in m; sent in m, cm, mm, in or ft; shown in cm or in
    fraction = "fraction"  # stored 0 to 1; sent as % (0 to 100) or fraction (0 to 1)
    number = "number"  # no unit (BMI)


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


KINDS: dict[MeasurementKind, KindInfo] = {
    MeasurementKind.weight: KindInfo(
        "Weight", Quantity.mass, "HKQuantityTypeIdentifierBodyMass", 1, 650
    ),
    MeasurementKind.waist: KindInfo(
        "Waist", Quantity.length, "HKQuantityTypeIdentifierWaistCircumference", 0.2, 3
    ),
    MeasurementKind.body_fat: KindInfo(
        "Body fat", Quantity.fraction, "HKQuantityTypeIdentifierBodyFatPercentage", 0.01, 0.8
    ),
    MeasurementKind.lean_body_mass: KindInfo(
        "Lean body mass", Quantity.mass, "HKQuantityTypeIdentifierLeanBodyMass", 1, 400
    ),
    MeasurementKind.bmi: KindInfo(
        "BMI", Quantity.number, "HKQuantityTypeIdentifierBodyMassIndex", 5, 150
    ),
    MeasurementKind.height: KindInfo(
        "Height", Quantity.length, "HKQuantityTypeIdentifierHeight", 0.3, 2.8
    ),
}

# The stored unit of each quantity, as the API reports it.
STORED_UNIT = {
    Quantity.mass: "kg",
    Quantity.length: "m",
    Quantity.fraction: "fraction",
    Quantity.number: "count",
}

# The units each quantity may be sent in, as factors to the stored unit. HealthKit's percent
# unit (`HKUnit.percent()`) gives 0 to 1: send those as "fraction", not "%".
UNITS: dict[Quantity, dict[str, float]] = {
    Quantity.mass: {"kg": 1.0, "g": 0.001, "lb": 0.45359237, "st": 6.35029318},
    Quantity.length: {"m": 1.0, "cm": 0.01, "mm": 0.001, "in": 0.0254, "ft": 0.3048},
    Quantity.fraction: {"fraction": 1.0, "%": 0.01},
    Quantity.number: {"count": 1.0},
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
        Index("ix_apple_health_measurements_kind", "user_id", "kind", "measured_at"),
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


class SampleIn(SQLModel):
    """One sample from Apple Health."""

    # Its id in Apple Health (the HKSample's UUID). Without one, the kind and time stand in:
    # a later sample of the same kind at the same moment replaces it.
    id: str | None = Field(default=None, min_length=1, max_length=SAMPLE_ID_MAX)
    # A kind ("weight") or its HealthKit identifier ("HKQuantityTypeIdentifierBodyMass").
    type: str = Field(min_length=1, max_length=TYPE_MAX)
    value: float
    unit: str | None = None  # one of the kind's units; the stored unit if left out
    date: datetime  # when it was measured; without an offset, the server's TIMEZONE
    source_name: str | None = Field(default=None, max_length=SOURCE_NAME_MAX)


MAX_SAMPLES = 1000  # per upload


class HealthUpload(SQLModel):
    samples: list[SampleIn] = Field(default_factory=list, max_length=MAX_SAMPLES)
    # Ids of samples deleted in Apple Health since the last upload: deleted here too.
    deleted: list[Annotated[str, StringConstraints(max_length=SAMPLE_ID_MAX)]] = Field(
        default_factory=list, max_length=MAX_SAMPLES
    )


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


class MeasurementCreate(SQLModel):
    """A measurement added by hand."""

    kind: MeasurementKind
    value: float
    unit: str | None = None  # one of the kind's units; the stored unit if left out
    measured_at: datetime | None = None  # now if left out; without an offset, TIMEZONE


class MeasurementPublic(SQLModel):
    id: uuid.UUID
    kind: MeasurementKind
    value: float  # in `unit`, the kind's stored unit
    unit: str
    measured_at: datetime
    source: Source
    source_name: str | None
    sample_id: str | None


class KindPublic(SQLModel):
    kind: MeasurementKind
    label: str
    healthkit: str
    unit: str  # stored and returned in this
    units: list[str]  # may be sent in any of these
    low: float  # the sensible range, in `unit`
    high: float
