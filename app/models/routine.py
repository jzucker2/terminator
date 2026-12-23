"""Routines (app/services/routines.py): exercises and poses in order, each with the sets to aim
for, to log a workout from. A few are built in (app/data/routines.json); the rest are the
user's own. Their entries are as a workout's, so one becomes the other as it is."""

import datetime as dt
import uuid
from enum import StrEnum
from typing import Any

from pydantic import model_validator
from sqlalchemy import Column, ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey
from app.models.workout import (
    CLIENT_ID_MAX,
    NAME_MAX,
    NOTE_MAX,
    WorkoutEntryIn,
    WorkoutEntryPublic,
    WorkoutSet,
)

ENTRIES_MAX = 50  # per routine
SETS_MAX = 20  # per entry


class Routine(UUIDPrimaryKey, Timestamps, table=True):
    """One of the user's own."""

    __tablename__ = "routines"
    __table_args__ = (
        # One added again with the same client id is the same one (a retry).
        UniqueConstraint("user_id", "client_id", name="uq_routines_client"),
    )

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    name: str = Field(max_length=NAME_MAX)
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    # In order, each {id, exercise_id, name, kind, sets, note}: always read and written whole.
    # Its exercise's name and kind are from when the routine was last changed, for when one of
    # the user's own is deleted.
    entries: list[dict[str, Any]] = Field(
        default_factory=list, sa_column=Column(JSONB, nullable=False, server_default="[]")
    )
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)


class RoutineSource(StrEnum):
    """Whose it is."""

    library = "library"  # built in: the same for everyone, and can't be changed
    own = "own"  # one you added


class RoutineEntryIn(WorkoutEntryIn):
    sets: list[WorkoutSet] = Field(default_factory=list, max_length=SETS_MAX)  # to aim for


class RoutineCreate(SQLModel):
    name: str = Field(max_length=NAME_MAX)  # "Push day"
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    entries: list[RoutineEntryIn] = Field(default_factory=list, max_length=ENTRIES_MAX)
    # Instead of `entries`: those of one of your workouts, with their sets and notes as logged.
    workout_id: uuid.UUID | None = None
    # Your own id for it, so it's safe to send again: a second send with it gets the first back.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)

    @model_validator(mode="after")
    def _one_of_them(self) -> "RoutineCreate":
        if self.workout_id is not None and "entries" in self.model_fields_set:
            raise ValueError("Give entries (even none) or a workout_id, not both.")
        return self


class RoutineUpdate(SQLModel):
    """Only the fields given change. `entries` replaces all of them, in this order."""

    name: str | None = Field(default=None, max_length=NAME_MAX)
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    entries: list[RoutineEntryIn] | None = Field(default=None, max_length=ENTRIES_MAX)

    @model_validator(mode="after")
    def _not_null(self) -> "RoutineUpdate":
        for field in ("name", "entries"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} can't be null: leave it out to keep it.")
        return self


class RoutinePublic(SQLModel):
    id: uuid.UUID
    name: str
    source: RoutineSource
    note: str | None
    entries: list[WorkoutEntryPublic]  # as a workout's; `sets` are what to aim for
    created_at: dt.datetime | None = None  # null for a built-in one, as are the next two
    updated_at: dt.datetime | None = None
    client_id: str | None = None  # the client's id for it, if it sent one


class RoutineList(SQLModel):
    items: list[RoutinePublic]
