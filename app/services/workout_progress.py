"""What logged workouts (services/workouts.py) add up to: volume, sets, reps and time by period,
muscle and exercise, and how each exercise has gone: its best sets and each day's.

Nothing is stored: it's worked out from the sets when it's asked for. An exercise's muscles are
the ones the user has it with now, so changing them changes past totals too.
"""

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Float,
    Integer,
    Numeric,
    Uuid,
    and_,
    case,
    cast,
    literal,
    null,
    true,
    tuple_,
    union_all,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.sql.type_api import TypeEngine
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import ExerciseKind, Muscle
from app.models.strava import Period
from app.models.user import WeekStart
from app.models.workout import (
    ExerciseBest,
    ExerciseDay,
    ExerciseProgress,
    ExerciseTotals,
    MuscleTotals,
    SetSums,
    Workout,
    WorkoutEntry,
    WorkoutSums,
    WorkoutTotals,
    WorkoutTotalsBucket,
)
from app.services import exercises, periods

# Estimates from more reps than this say little about one: they're about endurance.
ONE_REP_MAX_REPS = 12


@dataclass(frozen=True)
class TotalsFilters:
    first: date | None = None  # done on or after
    last: date | None = None  # done on or before
    exercise_id: uuid.UUID | None = None
    muscle: Muscle | None = None  # exercises that work it most


def _set_columns() -> tuple[Any, Any, Any, Any]:
    """The sets of the entries selected, a row each, for `outerjoin` or `join`: the row itself
    (`value`, and its place `n`), then its reps, its weight and its time (null without)."""
    one = (
        func.jsonb_array_elements(col(WorkoutEntry.sets))
        .table_valued("value", with_ordinality="n")
        .render_derived(name="one")
    )

    def number(field: str, kind: type[TypeEngine[Any]]) -> ColumnElement[Any]:
        return cast(one.c.value.op("->>")(field), kind)

    return one, number("reps", Integer), number("weight_kg", Float), number("duration_s", Integer)


def _one_rep_max(reps: Any, weight_kg: Any) -> ColumnElement[Any]:
    """The most that could be lifted once, estimated from a set (Epley: weight x (1 + reps/30));
    a single is what it was. Null without a weight, or from too many reps. To a tenth of a
    gram, so that equal estimates are equal (100 x 1.1 isn't quite 110)."""
    estimate = case((reps == 1, weight_kg), else_=weight_kg * (1 + reps / 30.0))
    return case(
        (
            and_(weight_kg > 0, reps.between(1, ONE_REP_MAX_REPS)),
            cast(func.round(cast(estimate, Numeric), 4), Float),
        ),
        else_=None,
    )


# --- Totals -------------------------------------------------------------------------------


async def totals(
    session: AsyncSession,
    user_id: uuid.UUID,
    period: Period,
    filters: TotalsFilters,
    week_start: str = WeekStart.monday,
) -> WorkoutTotals:
    """Everything logged that matches, summed by period, by muscle and by exercise. Workouts
    with nothing in them aren't counted."""
    where = [col(Workout.user_id) == user_id]
    if filters.first is not None:
        where.append(col(Workout.done_on) >= filters.first)
    if filters.last is not None:
        where.append(col(Workout.done_on) <= filters.last)
    if filters.exercise_id is not None:
        where.append(col(WorkoutEntry.exercise_id) == filters.exercise_id)
    if filters.muscle is not None:
        ids = await exercises.working(session, user_id, filters.muscle)
        where.append(col(WorkoutEntry.exercise_id).in_(ids))
    day = cast(col(Workout.done_on), DateTime)
    # A week that starts on a Sunday can start before the first date there is.
    start = func.greatest(periods.bucket(period, day, week_start), literal(datetime.min))
    one, reps, weight_kg, duration_s = _set_columns()
    rows = (
        select(  # type: ignore[call-overload]
            start.label("start"),
            col(WorkoutEntry.exercise_id).label("exercise_id"),
            col(Workout.id).label("workout_id"),
            one.c.value.label("value"),
            reps.label("reps"),
            (reps * weight_kg).label("volume_kg"),
            duration_s.label("duration_s"),
            col(WorkoutEntry.exercise_name).label("name"),
            col(WorkoutEntry.exercise_kind).label("kind"),
        )
        .join(WorkoutEntry, col(WorkoutEntry.workout_id) == col(Workout.id))
        .outerjoin(one, true())
        .where(*where)
        .subquery()
    )
    # By period, by exercise and in all, from one read, so they always agree. The column that
    # isn't grouped by comes back null.
    result = await session.exec(
        select(  # type: ignore[call-overload]
            rows.c.start,
            rows.c.exercise_id,
            func.count(func.distinct(rows.c.workout_id)),
            func.count(rows.c.value),
            func.coalesce(func.sum(rows.c.reps), 0),
            func.coalesce(func.sum(rows.c.volume_kg), 0.0),
            func.coalesce(func.sum(rows.c.duration_s), 0),
            func.max(rows.c.name),
            func.max(rows.c.kind),
        ).group_by(func.grouping_sets(tuple_(rows.c.start), tuple_(rows.c.exercise_id), tuple_()))
    )
    total = WorkoutSums(workouts=0, sets=0, reps=0, volume_kg=0.0, duration_s=0)
    buckets, by_exercise = [], {}
    logged: dict[uuid.UUID, tuple[str, str]] = {}  # a name and the kind each was logged with
    for starts, exercise_id, *sums, name, kind in result:
        summed = WorkoutSums(**dict(zip(SUMMED, sums, strict=True)))
        if starts is not None:
            buckets.append(WorkoutTotalsBucket(start=starts.date(), **summed.model_dump()))
        elif exercise_id is not None:
            by_exercise[exercise_id] = summed
            logged[exercise_id] = (name, kind)
        else:
            total = summed
    buckets.sort(key=lambda b: b.start)
    known = await exercises.by_ids(session, user_id, by_exercise)
    return WorkoutTotals(
        period=period,
        week_start=WeekStart(week_start).value,
        buckets=buckets,
        total=total,
        muscles=_by_muscle(by_exercise, known, filters.muscle),
        exercises=await _by_exercise(session, user_id, by_exercise, known, logged),
    )


SUMMED = ("workouts", "sets", "reps", "volume_kg", "duration_s")


def _most(sums: SetSums) -> tuple[float, int]:
    return (-sums.volume_kg, -sums.sets)


def _by_muscle(
    done: dict[uuid.UUID, WorkoutSums],
    known: dict[uuid.UUID, Any],
    only: Muscle | None,
) -> list[MuscleTotals]:
    """A deleted exercise's muscles went with it: it's in none."""
    found: dict[Muscle, MuscleTotals] = {}

    def of(muscle: Muscle) -> MuscleTotals:
        return found.setdefault(
            muscle,
            MuscleTotals(muscle=muscle, sets=0, reps=0, volume_kg=0.0, duration_s=0, helped_sets=0),
        )

    for exercise_id, sums in done.items():
        item = known.get(exercise_id)
        if item is None or not sums.sets:
            continue
        for muscle in set(item.muscles):
            row = of(muscle)
            for field in SetSums.model_fields:
                setattr(row, field, getattr(row, field) + getattr(sums, field))
        for muscle in set(item.secondary_muscles) - set(item.muscles):
            of(muscle).helped_sets += sums.sets
    return sorted(
        (row for row in found.values() if only in (None, row.muscle)),
        key=lambda row: (*_most(row), -row.helped_sets, row.muscle),
    )


async def _by_exercise(
    session: AsyncSession,
    user_id: uuid.UUID,
    done: dict[uuid.UUID, WorkoutSums],
    known: dict[uuid.UUID, Any],
    logged: dict[uuid.UUID, tuple[str, str]],
) -> list[ExerciseTotals]:
    """`logged`: what to call one that's deleted, if its last entry goes before it's read."""
    if gone := [i for i in done if i not in known]:  # as they were last logged
        result = await session.exec(
            select(WorkoutEntry.exercise_id, WorkoutEntry.exercise_name, WorkoutEntry.exercise_kind)
            .join(Workout, col(Workout.id) == col(WorkoutEntry.workout_id))
            .where(col(Workout.user_id) == user_id, col(WorkoutEntry.exercise_id).in_(gone))
            .ext(distinct_on(col(WorkoutEntry.exercise_id)))
            .order_by(
                col(WorkoutEntry.exercise_id),
                col(Workout.done_on).desc(),
                col(Workout.created_at).desc(),
                col(WorkoutEntry.position).desc(),
            )
        )
        logged = logged | {i: (name, kind) for i, name, kind in result}
    rows = []
    for exercise_id, sums in done.items():
        item = known.get(exercise_id)
        name, kind = (item.name, item.kind) if item else logged[exercise_id]
        rows.append(
            ExerciseTotals(
                exercise_id=exercise_id,
                name=name,
                kind=ExerciseKind(kind),
                exercise_deleted=item is None,
                attribution=item.attribution if item else None,
                **sums.model_dump(),
            )
        )
    return sorted(rows, key=lambda row: (*_most(row), row.name.casefold(), row.exercise_id))


# --- One exercise's progress ----------------------------------------------------------------


async def progress(
    session: AsyncSession,
    user_id: uuid.UUID,
    exercise_id: uuid.UUID,
    first: date | None = None,
    last: date | None = None,
) -> ExerciseProgress:
    """How an exercise has gone: its best sets and each day's, between the days given. Worked
    out by the database, since there can be millions of sets, and in one read, so the bests are
    always of the days."""
    where = [col(Workout.user_id) == user_id, col(WorkoutEntry.exercise_id) == exercise_id]
    if first is not None:
        where.append(col(Workout.done_on) >= first)
    if last is not None:
        where.append(col(Workout.done_on) <= last)
    one, reps, weight_kg, duration_s = _set_columns()
    done = (
        select(  # type: ignore[call-overload]
            col(Workout.done_on).label("done_on"),
            col(Workout.created_at).label("created_at"),
            col(Workout.id).label("workout_id"),
            col(WorkoutEntry.position).label("position"),
            one.c.n.label("n"),
            reps.label("reps"),
            weight_kg.label("weight_kg"),
            duration_s.label("duration_s"),
            _one_rep_max(reps, weight_kg).label("one_rep_max_kg"),
        )
        .join(WorkoutEntry, col(WorkoutEntry.workout_id) == col(Workout.id))
        .join(one, true())
        .where(*where)
        .cte("done")
    )
    c = done.c
    earliest = (c.done_on, c.created_at, c.workout_id, c.position, c.n)

    def best(kind: str, value: Any, then: Any) -> Any:
        """The highest `value`, then the highest `then` (no weight is 0), then the first."""
        found = (
            select(  # type: ignore[call-overload]
                literal(kind).label("kind"),
                c.done_on,
                c.workout_id,
                c.reps,
                c.weight_kg,
                c.duration_s,
                c.one_rep_max_kg,
                *(literal(0).label(f"all_{field}") for field in SetSums.model_fields),
            )
            .where(value > 0)
            .order_by(value.desc(), func.coalesce(then, 0).desc(), *earliest)
            .limit(1)
            .subquery()
        )
        return select(found)

    # A day has the highest of each where a best has its set's.
    days = select(  # type: ignore[call-overload]
        literal("day"),
        c.done_on,
        cast(null(), Uuid),
        func.max(c.reps),
        func.max(c.weight_kg),
        func.max(c.duration_s),
        func.max(c.one_rep_max_kg),
        func.count(),
        func.coalesce(func.sum(c.reps), 0),
        func.coalesce(func.sum(c.reps * c.weight_kg), 0.0),
        func.coalesce(func.sum(c.duration_s), 0),
    ).group_by(c.done_on)
    result = await session.exec(  # type: ignore[call-overload]
        union_all(
            best("heaviest", c.weight_kg, c.reps),
            best("one_rep_max", c.one_rep_max_kg, c.weight_kg),
            best("most_reps", c.reps, c.weight_kg),
            best("longest", c.duration_s, c.weight_kg),
            days,
        )
    )
    bests: dict[str, ExerciseBest] = {}
    by_day = []
    for kind, done_on, workout_id, most, heaviest, longest, estimate, *sums in result:
        if kind != "day":
            bests[kind] = ExerciseBest(
                done_on=done_on,
                workout_id=workout_id,
                reps=most,
                weight_kg=heaviest,
                duration_s=longest,
                one_rep_max_kg=estimate,
            )
            continue
        by_day.append(
            ExerciseDay(
                done_on=done_on,
                heaviest_kg=heaviest or None,  # 0 is no weight
                most_reps=most,
                longest_s=longest,
                one_rep_max_kg=estimate,
                **dict(zip(SetSums.model_fields, sums, strict=True)),
            )
        )
    return ExerciseProgress(
        exercise_id=exercise_id,
        heaviest=bests.get("heaviest"),
        one_rep_max=bests.get("one_rep_max"),
        most_reps=bests.get("most_reps"),
        longest=bests.get("longest"),
        days=sorted(by_day, key=lambda day: day.done_on),
    )
