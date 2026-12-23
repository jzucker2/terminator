"""Exercises and yoga poses (app/services/exercises.py): the built-in library's
(app/data/exercises), users' own, and users' own versions of the library's.

An exercise and a pose are one kind of thing with a `kind`, so whatever refers to them (what
was done in a workout, a routine's steps) can mix the two and needs one id. That id is the same
for a library item and a user's own version of it."""

import uuid
from enum import StrEnum

from pydantic import field_validator
from sqlalchemy import Column, ForeignKey, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey

NAME_MAX = 100
LINE_MAX = 200  # a cue, another name, ...
LINES_MAX = 20  # how many of each
DESCRIPTION_MAX = 5000
HOLD_MAX_S = 3600
CLIENT_ID_MAX = 100


class ExerciseKind(StrEnum):
    exercise = "exercise"
    pose = "pose"


class ExerciseSource(StrEnum):
    """Whose it is."""

    library = "library"  # built in, as it comes
    customized = "customized"  # built in, with your changes
    own = "own"  # one you added


class ExerciseCategory(StrEnum):
    """Which of these go with which kind: CATEGORIES."""

    strength = "strength"
    stretching = "stretching"
    plyometrics = "plyometrics"
    powerlifting = "powerlifting"
    cardio = "cardio"
    olympic_weightlifting = "olympic_weightlifting"
    strongman = "strongman"
    # Poses'
    standing = "standing"
    floor = "floor"
    arm_balance = "arm_balance"
    inversion = "inversion"
    chair = "chair"
    breath = "breath"
    transition = "transition"


CATEGORIES: dict[ExerciseKind, tuple[ExerciseCategory, ...]] = {
    ExerciseKind.exercise: tuple(ExerciseCategory)[:7],
    ExerciseKind.pose: tuple(ExerciseCategory)[7:],
}


class ExerciseLevel(StrEnum):
    beginner = "beginner"
    intermediate = "intermediate"
    expert = "expert"


class Muscle(StrEnum):
    abdominals = "abdominals"
    abductors = "abductors"
    adductors = "adductors"
    biceps = "biceps"
    calves = "calves"
    chest = "chest"
    forearms = "forearms"
    glutes = "glutes"
    hamstrings = "hamstrings"
    hip_flexors = "hip_flexors"
    lats = "lats"
    lower_back = "lower_back"
    middle_back = "middle_back"
    neck = "neck"
    quadriceps = "quadriceps"
    shoulders = "shoulders"
    traps = "traps"
    triceps = "triceps"


class Equipment(StrEnum):
    """What it's done with."""

    band = "band"
    barbell = "barbell"
    body_weight = "body_weight"
    cable = "cable"
    dumbbell = "dumbbell"
    exercise_ball = "exercise_ball"
    ez_curl_bar = "ez_curl_bar"
    foam_roller = "foam_roller"
    kettlebell = "kettlebell"
    machine = "machine"
    medicine_ball = "medicine_ball"
    other = "other"


class Mechanic(StrEnum):
    compound = "compound"  # several joints
    isolation = "isolation"  # one


class Force(StrEnum):
    push = "push"
    pull = "pull"
    static = "static"


def _lines() -> Column[list[str]]:
    return Column(JSONB, nullable=False, server_default="[]")


class Exercise(UUIDPrimaryKey, Timestamps, table=True):
    """One a user added, or their version of a library item (`library_id`: the whole item as
    they have it, not only what they changed). The library itself is never in the database."""

    __tablename__ = "exercises"
    __table_args__ = (
        # One added again with the same client id is the same one (a retry).
        UniqueConstraint("user_id", "client_id", name="uq_exercises_client"),
        # A user has one version of each library item.
        UniqueConstraint("user_id", "library_id", name="uq_exercises_library"),
    )

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    # The library item this is the user's version of, whose id it's known by; None: their own.
    library_id: uuid.UUID | None = None
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)
    kind: str = Field(max_length=10)  # an ExerciseKind
    name: str = Field(max_length=NAME_MAX)
    alt_names: list[str] = Field(default_factory=list, sa_column=_lines())
    sanskrit: str | None = Field(default=None, max_length=LINE_MAX)
    category: str | None = Field(default=None, max_length=30)  # an ExerciseCategory
    level: str | None = Field(default=None, max_length=20)  # an ExerciseLevel
    equipment: str | None = Field(default=None, max_length=20)  # an Equipment
    mechanic: str | None = Field(default=None, max_length=20)  # a Mechanic
    force: str | None = Field(default=None, max_length=10)  # a Force
    muscles: list[str] = Field(default_factory=list, sa_column=_lines())  # Muscles
    secondary_muscles: list[str] = Field(default_factory=list, sa_column=_lines())
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX)
    cues: list[str] = Field(default_factory=list, sa_column=_lines())
    modifications: list[str] = Field(default_factory=list, sa_column=_lines())
    avoid_if: list[str] = Field(default_factory=list, sa_column=_lines())
    breath: str | None = Field(default=None, max_length=LINE_MAX)
    gaze: str | None = Field(default=None, max_length=LINE_MAX)
    hold_s: int | None = None


class ExerciseUpdate(SQLModel):
    """Only the fields given change; `null` (or an empty list) clears one, except the name."""

    name: str | None = Field(default=None, max_length=NAME_MAX)
    # Other names it's found by.
    alt_names: list[str] | None = Field(default=None, max_length=LINES_MAX)
    sanskrit: str | None = Field(default=None, max_length=LINE_MAX)  # a pose's Sanskrit name
    category: ExerciseCategory | None = None  # one of its kind's (GET /labels)
    level: ExerciseLevel | None = None
    equipment: Equipment | None = None
    mechanic: Mechanic | None = None
    force: Force | None = None
    muscles: list[Muscle] | None = None  # those it works most
    secondary_muscles: list[Muscle] | None = None  # and those that help
    description: str | None = Field(default=None, max_length=DESCRIPTION_MAX)  # how it's done
    cues: list[str] | None = Field(default=None, max_length=LINES_MAX)
    modifications: list[str] | None = Field(default=None, max_length=LINES_MAX)  # easier ways
    avoid_if: list[str] | None = Field(default=None, max_length=LINES_MAX)
    breath: str | None = Field(default=None, max_length=LINE_MAX)
    gaze: str | None = Field(default=None, max_length=LINE_MAX)  # where to look (a drishti)
    hold_s: int | None = Field(default=None, ge=1, le=HOLD_MAX_S)  # how long it's usually held

    @field_validator("hold_s", mode="before")
    @classmethod
    def _a_number(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("It isn't a number of seconds.")  # true would be read as 1
        return value


class ExerciseCreate(ExerciseUpdate):
    kind: ExerciseKind = ExerciseKind.exercise  # can't be changed later
    name: str = Field(max_length=NAME_MAX)
    # Your own id for it, so it's safe to send again: a second send with it gets the first back.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)

    @field_validator("client_id")
    @classmethod
    def _storable(cls, value: str | None) -> str | None:
        if value and "\0" in value:
            raise ValueError("It can't contain a NUL character.")  # Postgres refuses it
        return value


class ExercisePublic(SQLModel):
    id: uuid.UUID  # a library item's stays the same when you change it
    kind: ExerciseKind
    source: ExerciseSource
    name: str
    alt_names: list[str] = Field(default_factory=list)
    sanskrit: str | None = None
    category: ExerciseCategory | None = None
    level: ExerciseLevel | None = None
    equipment: Equipment | None = None
    mechanic: Mechanic | None = None
    force: Force | None = None
    muscles: list[Muscle] = Field(default_factory=list)
    secondary_muscles: list[Muscle] = Field(default_factory=list)
    description: str | None = None
    cues: list[str] = Field(default_factory=list)
    modifications: list[str] = Field(default_factory=list)
    avoid_if: list[str] = Field(default_factory=list)
    breath: str | None = None
    gaze: str | None = None
    hold_s: int | None = None
    # The credit its licence asks for, to show with it: the library's poses, changed or not.
    attribution: str | None = None
    client_id: str | None = None  # the client's id for it, if it sent one


class ExerciseList(SQLModel):
    total: int  # how many match, on every page
    items: list[ExercisePublic]
    # Send as `cursor` for the next page, whatever was added, changed or deleted meanwhile; null
    # on the last.
    next_cursor: str | None = None
