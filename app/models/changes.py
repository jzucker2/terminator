"""What changed since a time (GET /changes, app/services/changes.py), for the phone app to
pull only that. Deletions are recorded by the database itself (triggers, in the migration that
made this table) as rows here, kept CHANGES_KEEP (30 days) and then cleared by the worker."""

import datetime as dt
import uuid

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Index, func
from sqlmodel import Field, SQLModel

from app.models.apple_health import DayPublic, MeasurementPublic
from app.models.exercise import ExercisePublic
from app.models.injury import CheckInChange, InjuryPublic
from app.models.routine import RoutinePublic
from app.models.strava import ActivityPublic, GearPublic
from app.models.workout import WorkoutPublic


class Deletion(SQLModel, table=True):
    """Something of a user's that was deleted: which kind (`activity`, `measurement`, `day`,
    `check_in`, `exercise`, `workout`) and its id (a day's is YYYY-MM-DD; an exercise's the one
    it's known by, the library's for a user's version of one of its items). A check-in deleted
    with its injury isn't recorded (the injury leaving the list says so). Ids only, never what
    it was, except an activity's start (`at`): runs before it may have lost their post-run
    stretch, so GET /changes sends them again. An activity whose start changed is recorded
    too (`moved`, with its old start), for the same reason; it isn't a deletion. Written by
    triggers on the tables, whatever deleted the row; deleted with the account (a user's own
    deletions while their account goes aren't recorded)."""

    __tablename__ = "deletions"
    __table_args__ = (
        Index("ix_deletions_user_deleted", "user_id", "deleted_at"),
        Index("ix_deletions_deleted_at", "deleted_at"),
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True))
    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    )
    kind: str = Field(max_length=20)
    item: str = Field(max_length=40)
    deleted_at: dt.datetime = Field(
        sa_column=Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    )
    # An activity's start (None for other kinds, and activities without one).
    at: dt.datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )


class Deleted(SQLModel):
    """Ids deleted since the cursor (some may never have reached you: drop what you have)."""

    activities: list[uuid.UUID] = Field(default_factory=list)
    measurements: list[uuid.UUID] = Field(default_factory=list)
    days: list[dt.date] = Field(default_factory=list)
    # Check-ins deleted on their own (those of a deleted injury go with it: not listed here).
    check_ins: list[uuid.UUID] = Field(default_factory=list)
    # Yours, not your changes to a built-in one: undoing those sends it in `exercises`.
    exercises: list[uuid.UUID] = Field(default_factory=list)
    workouts: list[uuid.UUID] = Field(default_factory=list)


class Changes(SQLModel):
    """What changed since `since`. Apply `deleted` first, then the rest (a day deleted and sent
    again since is in both), and keep `cursor` for the next time."""

    # Pass as `since` next time, once what's here is stored. Opaque: don't parse it.
    cursor: str
    # True: no `since`, one too old (over 30 days) or not this server's, or too much changed to
    # send. Nothing else is filled in: pull everything the usual way (GET /activities, ...),
    # then keep `cursor` (taken before that pull, so nothing is missed in between).
    reset: bool = False
    # True: what each activity's `missing` depends on changed (name presets, default gear, the
    # post-run stretch switch or window), so every activity's may have: pull activities again
    # the usual way. `activities` still has the ones that changed themselves.
    refetch_activities: bool = False
    # As GET /activities: those that changed, and runs whose post-run stretch may have (a
    # workout near them changed, was deleted or moved).
    activities: list[ActivityPublic] = Field(default_factory=list)
    measurements: list[MeasurementPublic] = Field(default_factory=list)
    days: list[DayPublic] = Field(default_factory=list)  # each changed day, whole
    # The whole list, as GET /gear and GET /injuries give it, if anything in it changed; else
    # null. Replace yours with it (what's missing from it was deleted).
    gear: list[GearPublic] | None = None
    injuries: list[InjuryPublic] | None = None
    # Check-ins added since, each with its injury's id (check-ins are never edited). With
    # `deleted.check_ins`, enough to keep every injury's check-ins without GET /injuries/{id}.
    check_ins: list[CheckInChange] = Field(default_factory=list)
    # As GET /exercises: those you added or changed since, and built-in ones whose changes you
    # undid, as they came.
    exercises: list[ExercisePublic] = Field(default_factory=list)
    # True: the built-in library changed (the server was updated): pull GET /exercises again.
    refetch_exercises: bool = False
    # As GET /workouts, each with all its entries: those changed since, or whose activity was
    # deleted, or with an exercise whose name changed or that was deleted.
    workouts: list[WorkoutPublic] = Field(default_factory=list)
    # True: more of them changed than are sent (many workouts have an exercise that was renamed,
    # say), so `workouts` is empty: pull them again the usual way. `deleted` still applies.
    refetch_workouts: bool = False
    # The whole list, as GET /routines gives it, if anything in it changed; else null.
    routines: list[RoutinePublic] | None = None
    deleted: Deleted = Field(default_factory=Deleted)
