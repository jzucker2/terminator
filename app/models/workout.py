"""Workouts logged by hand (app/services/workouts.py): what was done, exercise by exercise and
set by set. The user's own, not Strava's: one can be attached to an activity, and is kept
without it when the activity goes. Only for its user, never sent on and never in metrics."""

import datetime as dt
import uuid
from typing import Any

from pydantic import field_validator, model_validator
from sqlalchemy import Column, ForeignKey, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey
from app.models.exercise import NAME_MAX as EXERCISE_NAME_MAX
from app.models.exercise import ExerciseKind, Muscle
from app.models.strava import Period

NAME_MAX = 100
NOTE_MAX = 2000
ENTRY_NOTE_MAX = 500
CLIENT_ID_MAX = 100
ENTRIES_MAX = 100  # per workout
SETS_MAX = 100  # per entry
REPS_MAX = 10_000
WEIGHT_MAX_KG = 1000
DURATION_MAX_S = 86_400


class Workout(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "workouts"
    __table_args__ = (
        # One added again with the same client id is the same one (a retry).
        UniqueConstraint("user_id", "client_id", name="uq_workouts_client"),
        # An activity has one log of what was done in it.
        UniqueConstraint("activity_id", name="uq_workouts_activity"),
        Index("ix_workouts_done", "user_id", "done_on"),
        Index("ix_workouts_changed", "user_id", "updated_at"),  # GET /changes
    )

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    )
    # The activity it was, if any. What's here is what the user typed, so it stays when the
    # activity goes; nothing else of the activity's is copied, since that must be deleted.
    activity_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(ForeignKey("strava_activities.id", ondelete="SET NULL"), nullable=True),
    )
    done_on: dt.date
    name: str | None = Field(default=None, max_length=NAME_MAX)
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)


class WorkoutEntry(UUIDPrimaryKey, table=True):
    """One exercise or pose of a workout, in its place, with its sets."""

    __tablename__ = "workout_entries"

    workout_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("workouts.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    position: int  # from 0
    # As GET /exercises gives it. The library isn't in the database, so no foreign key: its name
    # and kind when it was logged are kept, for when one of the user's own is deleted.
    exercise_id: uuid.UUID = Field(index=True)
    exercise_name: str = Field(max_length=EXERCISE_NAME_MAX)
    exercise_kind: str = Field(max_length=10)  # an ExerciseKind
    sets: list[dict[str, Any]] = Field(  # WorkoutSets
        default_factory=list, sa_column=Column(JSONB, nullable=False, server_default="[]")
    )
    note: str | None = Field(default=None, max_length=ENTRY_NOTE_MAX)


class WorkoutSet(SQLModel):
    """One set: how many times, or for how long, or both. `weight_kg` is left out for body
    weight."""

    reps: int | None = Field(default=None, ge=1, le=REPS_MAX)
    weight_kg: float | None = Field(default=None, ge=0, le=WEIGHT_MAX_KG)
    duration_s: int | None = Field(default=None, ge=1, le=DURATION_MAX_S)

    @field_validator("reps", "weight_kg", "duration_s", mode="before")
    @classmethod
    def _a_number(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("It isn't a number.")  # true would be read as 1
        return value

    @model_validator(mode="after")
    def _something(self) -> "WorkoutSet":
        if self.reps is None and self.duration_s is None:
            raise ValueError("A set needs its reps, or how long it was.")
        return self


class WorkoutEntryIn(SQLModel):
    exercise_id: uuid.UUID  # an exercise's or a pose's (GET /exercises)
    sets: list[WorkoutSet] = Field(default_factory=list, max_length=SETS_MAX)  # may be empty
    note: str | None = Field(default=None, max_length=ENTRY_NOTE_MAX)


class WorkoutUpdate(SQLModel):
    """Only the fields given change. `entries` replaces all of them, in this order."""

    name: str | None = Field(default=None, max_length=NAME_MAX)  # "Push day"
    done_on: dt.date | None = None
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    activity_id: uuid.UUID | None = None  # one of your activities; null: none
    entries: list[WorkoutEntryIn] | None = Field(default=None, max_length=ENTRIES_MAX)

    @model_validator(mode="after")
    def _not_null(self) -> "WorkoutUpdate":
        for field in ("done_on", "entries"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} can't be null: leave it out to keep it.")
        return self


class WorkoutCreate(SQLModel):
    name: str | None = Field(default=None, max_length=NAME_MAX)  # "Push day"
    # The activity's day if left out, or today without one (in your time zone).
    done_on: dt.date | None = None
    note: str | None = Field(default=None, max_length=NOTE_MAX)
    activity_id: uuid.UUID | None = None  # one of your activities, without a workout yet
    entries: list[WorkoutEntryIn] = Field(default_factory=list, max_length=ENTRIES_MAX)
    # Instead of `entries`: a routine's (GET /routines), as they are, and its name without one.
    routine_id: uuid.UUID | None = None
    # Your own id for it, so it's safe to send again: a second send with it gets the first back.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)

    @model_validator(mode="after")
    def _one_of_them(self) -> "WorkoutCreate":
        if self.routine_id is not None and "entries" in self.model_fields_set:
            raise ValueError("Give entries (even none) or a routine_id, not both.")
        return self


class WorkoutEntryPublic(SQLModel):
    id: uuid.UUID  # new whenever `entries` is replaced
    exercise_id: uuid.UUID
    name: str  # the exercise's name now; the one it had, once it's deleted
    kind: ExerciseKind
    exercise_deleted: bool = False  # one of yours, deleted since
    sets: list[WorkoutSet]
    note: str | None
    attribution: str | None = None  # the credit its licence asks for, to show with it


class WorkoutPublic(SQLModel):
    id: uuid.UUID
    name: str | None
    done_on: dt.date
    note: str | None
    activity_id: uuid.UUID | None  # null once the activity is deleted
    entries: list[WorkoutEntryPublic]
    created_at: dt.datetime
    updated_at: dt.datetime
    client_id: str | None = None  # the client's id for it, if it sent one


class WorkoutList(SQLModel):
    total: int  # how many match, on every page
    items: list[WorkoutPublic]
    # Send as `cursor` for the next page, whatever was added, changed or deleted meanwhile; null
    # on the last.
    next_cursor: str | None = None


# --- Totals and progress (app/services/workout_progress.py) ---------------------------------


class SetSums(SQLModel):
    sets: int
    reps: int
    # Each set's reps by its weight, added up. A set without a weight (body weight), or without
    # reps, adds nothing.
    volume_kg: float
    duration_s: int  # only of the sets with a time


class WorkoutSums(SetSums):
    workouts: int  # with any of it in


class WorkoutTotalsBucket(WorkoutSums):
    start: dt.date  # the period's first day


class MuscleTotals(SetSums):
    """What was done with exercises that work a muscle most. One that works two counts in both,
    so these add up to more than the total."""

    muscle: Muscle
    helped_sets: int  # sets of exercises it only helps in, counted in nothing else here


class ExerciseTotals(WorkoutSums):
    exercise_id: uuid.UUID
    name: str  # as in a workout's entries
    kind: ExerciseKind
    exercise_deleted: bool = False
    attribution: str | None = None  # the credit its licence asks for, to show with it


class WorkoutTotals(SQLModel):
    period: Period
    week_start: str  # first day of a week bucket: "monday" or "sunday"
    buckets: list[WorkoutTotalsBucket]  # oldest first; periods with nothing are left out
    total: WorkoutSums  # everything in the buckets
    muscles: list[MuscleTotals]  # most volume first, then most sets
    exercises: list[ExerciseTotals]  # the same


class ExerciseBest(SQLModel):
    """A set that's the best of its kind, and when it was: the first time, if it was equalled."""

    done_on: dt.date
    workout_id: uuid.UUID
    reps: int | None
    weight_kg: float | None
    duration_s: int | None
    one_rep_max_kg: float | None  # estimated; null when it can't be


class ExerciseDay(SetSums):
    done_on: dt.date
    heaviest_kg: float | None  # null: no weight
    most_reps: int | None  # in one set
    longest_s: int | None  # one set
    one_rep_max_kg: float | None  # estimated, from the day's best set for it


class ExerciseProgress(SQLModel):
    exercise_id: uuid.UUID
    heaviest: ExerciseBest | None  # null: never with a weight
    one_rep_max: ExerciseBest | None  # the set with the highest estimate
    most_reps: ExerciseBest | None
    longest: ExerciseBest | None
    days: list[ExerciseDay]  # oldest first: the days with sets of it
