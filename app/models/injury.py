"""Injuries and their check-ins (app/services/injuries.py). Health data: deleted with the
account, never sent on (outbound webhooks) and never in metrics."""

import datetime as dt
import uuid
from enum import StrEnum

from pydantic import model_validator
from sqlalchemy import Column, DateTime, ForeignKey, Index, UniqueConstraint, func
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey, utcnow

NAME_MAX = 100
BODY_PART_MAX = 50
NOTE_MAX = 2000
PAIN_MAX = 10
# A client's own id for an injury or check-in it adds (`client_id`), so a retry finds it.
CLIENT_ID_MAX = 100


class Feeling(StrEnum):
    """How it feels at a check-in, against the last one."""

    better = "better"
    same = "same"
    worse = "worse"


class Side(StrEnum):
    """Which side of the body, for a body part that has two."""

    left = "left"
    right = "right"
    both = "both"


class Injury(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "injuries"
    # An injury added again with the same client id is the same one (a retry).
    __table_args__ = (UniqueConstraint("user_id", "client_id", name="uq_injuries_client"),)

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    name: str = Field(max_length=NAME_MAX)  # what it is ("Sprained ankle", "Runner's knee")
    body_part: str | None = Field(default=None, max_length=BODY_PART_MAX)  # where ("Knee")
    side: str | None = Field(default=None, max_length=5)  # a Side; None: not given, or no side
    started_on: dt.date
    ended_on: dt.date | None = None  # None while it lasts
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    # The id a client gave it when adding it (POST /injuries' `client_id`), so a retry of the
    # same request finds it instead of storing it twice. None without one.
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)


class InjuryCheckIn(UUIDPrimaryKey, table=True):
    __tablename__ = "injury_check_ins"
    # Likewise a check-in, per injury. Check-ins are never edited, only added and deleted, so
    # GET /changes finds those added since a time by `created_at`.
    __table_args__ = (
        UniqueConstraint("injury_id", "client_id", name="uq_injury_check_ins_client"),
        Index("ix_injury_check_ins_changed", "injury_id", "created_at"),
    )

    injury_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("injuries.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    checked_on: dt.date
    pain: int | None = None  # 0 (none) to 10 (worst)
    feeling: str | None = Field(default=None, max_length=10)  # a Feeling
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)  # as for injuries
    created_at: dt.datetime = Field(
        default_factory=utcnow,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )


def blank_to_none(value: str | None) -> str | None:
    """Text with its spacing trimmed, or None when nothing is left."""
    return (value or "").strip() or None


class InjuryCreate(SQLModel):
    name: str = Field(min_length=1, max_length=NAME_MAX)  # what it is: "Sprained ankle"
    body_part: str | None = Field(default=None, max_length=BODY_PART_MAX)  # where: "Ankle"
    side: Side | None = None
    started_on: dt.date
    ended_on: dt.date | None = None  # leave out while it lasts
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    # Your own id for it, so it's safe to send again: a second send with it gets the first back.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)


class InjuryUpdate(SQLModel):
    """Only the fields given change; `ended_on: null` makes it current again."""

    name: str | None = Field(default=None, min_length=1, max_length=NAME_MAX)
    body_part: str | None = Field(default=None, max_length=BODY_PART_MAX)
    side: Side | None = None
    started_on: dt.date | None = None
    ended_on: dt.date | None = None
    note: str | None = Field(default=None, max_length=NOTE_MAX)


class CheckInCreate(SQLModel):
    """At least one of `pain`, `feeling` and `note`."""

    checked_on: dt.date | None = None  # today (in your time zone) if left out
    pain: int | None = Field(default=None, ge=0, le=PAIN_MAX)
    feeling: Feeling | None = None
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    # Your own id for it, as for injuries (per injury).
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)

    @model_validator(mode="after")
    def _something(self) -> "CheckInCreate":
        self.note = blank_to_none(self.note)
        if self.pain is None and self.feeling is None and self.note is None:
            raise ValueError("A check-in needs a pain score, how it feels or a note.")
        return self


class CheckInPublic(SQLModel):
    id: uuid.UUID
    checked_on: dt.date
    pain: int | None
    feeling: Feeling | None
    note: str | None
    created_at: dt.datetime
    client_id: str | None = None  # the client's id for it, if it sent one


class InjuryPublic(SQLModel):
    id: uuid.UUID
    name: str
    body_part: str | None
    side: Side | None
    started_on: dt.date
    ended_on: dt.date | None
    note: str | None
    created_at: dt.datetime
    client_id: str | None = None  # the client's id for it, if it sent one
    last_check_in: CheckInPublic | None = None  # the latest one, if any


class CheckInChange(CheckInPublic):
    """A check-in in GET /changes: as GET /injuries/{id} gives it, with its injury."""

    injury_id: uuid.UUID


class InjuryDetail(InjuryPublic):
    check_ins: list[CheckInPublic]  # newest first


class CourseActivity(SQLModel):
    id: uuid.UUID
    name: str | None  # as shown here: a local rename if there is one
    sport_type: str | None
    start_date: dt.datetime | None
    attribution: str | None = None  # "Garmin [device model]", as on activities


class CourseDay(SQLModel):
    """One date of an injury's course: its check-ins and that day's activities."""

    date: dt.date
    check_ins: list[CheckInPublic]
    activities: list[CourseActivity]
