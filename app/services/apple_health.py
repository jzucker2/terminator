"""Body measurements and daily totals from Apple Health (shared by the API and the GUI).

Apple Health has no web API, so something on the iPhone sends its samples: the phone app
with its login, or a Shortcut (or an export app) with an `apple_health` API key, to
`POST /apple-health/samples`. A sample sent again replaces itself (by its id), so sending
overlapping batches is safe. Measurements can be added by hand too.

Daily totals (steps, distance, flights, active energy, and running steps, which the phone
works out from its running workouts) come in the same upload, a value per kind and day; one
sent again replaces that day's. Walking steps are worked out here: steps less running steps.

Health data: kept only for its user, deleted with the account (the table cascades from users),
never sent on, and in metrics only as counts of samples received.
"""

import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from sqlalchemy import and_, delete, func, or_
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.core.config import get_settings
from app.models.apple_health import (
    DAILY_KINDS,
    DAILY_UNITS,
    EARLIEST_DAY,
    KINDS,
    STORED_UNIT,
    UNITS,
    AppleHealthDaily,
    AppleHealthMeasurement,
    DailyIn,
    DailyKind,
    DailyKindPublic,
    DailyRefused,
    DailyUploadResult,
    DayPublic,
    HealthUpload,
    HealthUploadResult,
    KindPublic,
    MeasurementCreate,
    MeasurementGoal,
    MeasurementKind,
    MeasurementPublic,
    SampleIn,
    SampleRefused,
    Source,
    daily_kind_for,
    kind_for,
)
from app.models.user import User, WeekStart
from app.services import paging

MAX_PER_USER = 100_000
# How far ahead of now a measurement may be dated (clocks differ a little).
FUTURE_SLACK = timedelta(days=1)
LIST_MAX = 5000


class MeasurementError(ValueError):
    """Something that can't be saved as given."""


def kinds() -> list[KindPublic]:
    return [
        KindPublic(
            kind=kind,
            label=info.label,
            healthkit=info.healthkit,
            unit=STORED_UNIT[info.quantity],
            units=list(UNITS[info.quantity]),
            low=info.low,
            high=info.high,
            keep_within=info.keep_within,
        )
        for kind, info in KINDS.items()
    ]


def unit_of(kind: MeasurementKind) -> str:
    """The unit a kind is stored and returned in."""
    return STORED_UNIT[KINDS[kind].quantity]


def to_stored(kind: MeasurementKind, value: float, unit: str | None) -> float:
    """`value` in `unit` (the stored unit if None), converted to the stored unit and checked
    against the kind's sensible range. Raises MeasurementError."""
    info = KINDS[kind]
    if not math.isfinite(value):
        # Checked here, not by the model: a 422 from validation echoes the value, and NaN
        # isn't JSON.
        raise MeasurementError(f"{info.label} must be a number.")
    factors = UNITS[info.quantity]
    name = unit if unit is not None else STORED_UNIT[info.quantity]
    if name not in factors:
        raise MeasurementError(
            f"{info.label} can't be in {name!r}: use one of {', '.join(factors)}."
        )
    stored = value * factors[name]
    if not info.low <= stored <= info.high:
        low, high = info.low / factors[name], info.high / factors[name]
        raise MeasurementError(
            f"{info.label} of {value:g} {name} is outside {low:g} to {high:g} {name}."
        )
    return stored


def _when(value: datetime | None, tz: tzinfo | None = None) -> datetime:
    """A measurement's time, aware and in UTC; now if None. One without an offset is read in
    `tz` (the user's time zone; the server's TIMEZONE without one). Raises MeasurementError."""
    when = server_time.with_server_tz(value, tz) if value is not None else server_time.now()
    assert when is not None
    if when > server_time.now() + FUTURE_SLACK:
        raise MeasurementError("It can't be measured in the future.")
    return when.astimezone(UTC)


def public(row: AppleHealthMeasurement) -> MeasurementPublic:
    kind = MeasurementKind(row.kind)
    return MeasurementPublic(
        id=row.id,
        kind=kind,
        value=row.value,
        unit=unit_of(kind),
        measured_at=row.measured_at,
        source=Source(row.source),
        source_name=row.source_name,
        sample_id=row.sample_id,
        client_id=row.client_id,
    )


@dataclass(frozen=True)
class _Row:
    sample_id: str
    kind: MeasurementKind
    value: float
    measured_at: datetime
    source_name: str | None


def _parse(sample: SampleIn, tz: tzinfo | None = None) -> _Row:
    kind = kind_for(sample.type)
    if kind is None:
        raise MeasurementError(f"Unknown type {sample.type!r}.")
    if "\0" in (sample.id or ""):  # Postgres can't store one: refuse it alone, not the upload
        raise MeasurementError("An id can't contain a NUL character.")
    when = _when(sample.date, tz)
    return _Row(
        sample_id=sample.id or f"{kind.value}@{when.isoformat()}",
        kind=kind,
        value=to_stored(kind, sample.value, sample.unit),
        measured_at=when,
        source_name=(sample.source_name or "").replace("\0", "").strip() or None,
    )


async def count(session: AsyncSession, user_id: uuid.UUID) -> int:
    query = select(func.count()).where(AppleHealthMeasurement.user_id == user_id)
    return (await session.exec(query)).one()


async def upload(
    session: AsyncSession, user_id: uuid.UUID, body: HealthUpload, tz: tzinfo | None = None
) -> HealthUploadResult:
    """Store an upload from Apple Health: deletions first, then the samples, each new one
    added and each sent before replaced. A sample that can't be stored (an unknown type or
    unit, a value outside its kind's range) is refused alone; the rest are stored. Raises
    MeasurementError, storing nothing, if it would take the user past MAX_PER_USER. A sample's
    `date` without an offset is in `tz` (the user's time zone; the server's TIMEZONE without
    one)."""
    refused: list[SampleRefused] = []
    rows: dict[str, _Row] = {}  # by sample id; a later one wins
    for index, sample in enumerate(body.samples):
        try:
            row = _parse(sample, tz)
        except MeasurementError as error:
            refused.append(SampleRefused(index=index, id=sample.id, error=str(error)))
            continue
        rows[row.sample_id] = row

    deleted = 0
    if gone := {sample_id for sample_id in body.deleted if "\0" not in sample_id}:
        result = await session.exec(
            delete(AppleHealthMeasurement)
            .where(col(AppleHealthMeasurement.user_id) == user_id)
            .where(col(AppleHealthMeasurement.source) == Source.health.value)
            .where(col(AppleHealthMeasurement.sample_id).in_(gone))
        )
        deleted = result.rowcount

    existing = {
        m.sample_id: m
        for m in await session.exec(
            select(AppleHealthMeasurement)
            .where(AppleHealthMeasurement.user_id == user_id)
            .where(col(AppleHealthMeasurement.sample_id).in_(list(rows)))
        )
    }
    changed = [
        row
        for row in rows.values()
        if (old := existing.get(row.sample_id)) is None
        or (old.kind, old.value, old.measured_at, old.source_name)
        != (row.kind.value, row.value, row.measured_at, row.source_name)
    ]
    new = sum(1 for row in changed if row.sample_id not in existing)
    if new and await count(session, user_id) + new > MAX_PER_USER:
        await session.rollback()
        raise MeasurementError(
            f"That would be more than {MAX_PER_USER:,} measurements: delete some first."
        )

    stored = 0
    if changed:
        new_ids = {row.sample_id: uuid.uuid4() for row in changed}
        stmt = insert(AppleHealthMeasurement).values(
            [
                {
                    "id": new_ids[row.sample_id],
                    "user_id": user_id,
                    "kind": row.kind.value,
                    "value": row.value,
                    "measured_at": row.measured_at,
                    "source": Source.health.value,
                    "sample_id": row.sample_id,
                    "source_name": row.source_name,
                }
                for row in changed
            ]
        )
        upsert = stmt.on_conflict_do_update(
            constraint="uq_apple_health_measurements_sample",
            set_={
                "kind": stmt.excluded.kind,
                "value": stmt.excluded.value,
                "measured_at": stmt.excluded.measured_at,
                "source_name": stmt.excluded.source_name,
                "updated_at": func.now(),
            },
        )
        # An update keeps the row's own id, so only an insert returns the one made here.
        made = set(new_ids.values())
        returned = await session.exec(upsert.returning(col(AppleHealthMeasurement.id)))
        stored = sum(1 for row_id in returned.scalars() if row_id in made)
    daily = await _upload_daily(session, user_id, body.daily)
    await session.commit()
    return HealthUploadResult(
        stored=stored,
        updated=len(changed) - stored,
        unchanged=len(rows) - len(changed),
        deleted=deleted,
        refused=refused,
        daily=daily,
    )


async def _by_client_id(
    session: AsyncSession, user_id: uuid.UUID, client_id: str
) -> AppleHealthMeasurement | None:
    query = select(AppleHealthMeasurement).where(
        AppleHealthMeasurement.user_id == user_id, AppleHealthMeasurement.client_id == client_id
    )
    return (await session.exec(query)).first()


async def add(
    session: AsyncSession, user_id: uuid.UUID, body: MeasurementCreate, tz: tzinfo | None = None
) -> tuple[AppleHealthMeasurement, bool]:
    """Add a measurement by hand: the row, and whether it's new. A `measured_at` without an
    offset is in `tz` (the user's time zone; the server's TIMEZONE without one). With a
    `client_id` the user has stored already (a retry whose answer was lost), that measurement
    is returned as it is, whatever the rest of the request says, and nothing is stored.
    Raises MeasurementError."""
    if body.client_id is not None and (
        found := await _by_client_id(session, user_id, body.client_id)
    ):
        return found, False
    if await count(session, user_id) >= MAX_PER_USER:
        # A copy sent at the same moment may have been stored since the look above, and be
        # what's counted: a retry gets it back, never a refusal. (The other checks see only
        # this request's values, which the stored copy passed already.)
        if body.client_id is not None and (
            found := await _by_client_id(session, user_id, body.client_id)
        ):
            return found, False
        raise MeasurementError(f"You have {MAX_PER_USER:,} measurements: delete some first.")
    values = {
        "id": uuid.uuid4(),
        "user_id": user_id,
        "kind": body.kind.value,
        "value": to_stored(body.kind, body.value, body.unit),
        "measured_at": _when(body.measured_at, tz),
        "source": Source.manual.value,
        "client_id": body.client_id,
    }
    # Two copies of one request at once: the unique (user_id, client_id) lets one in, and the
    # other finds it.
    insert_row = (
        insert(AppleHealthMeasurement)
        .values(**values)
        .on_conflict_do_nothing(constraint="uq_apple_health_measurements_client")
        .returning(col(AppleHealthMeasurement.id))
    )
    inserted = (await session.exec(insert_row)).first()
    await session.commit()
    if inserted is None:
        assert body.client_id is not None  # only a client id can clash
        found = await _by_client_id(session, user_id, body.client_id)
        assert found is not None
        return found, False
    row = await session.get(AppleHealthMeasurement, inserted[0])
    assert row is not None
    return row, True


async def get(
    session: AsyncSession, user_id: uuid.UUID, measurement_id: uuid.UUID
) -> AppleHealthMeasurement | None:
    row = await session.get(AppleHealthMeasurement, measurement_id)
    return row if row is not None and row.user_id == user_id else None


async def delete_one(session: AsyncSession, row: AppleHealthMeasurement) -> None:
    await session.delete(row)
    await session.commit()


async def list_measurements(
    session: AsyncSession,
    user_id: uuid.UUID,
    kind: MeasurementKind | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    limit: int = 500,
) -> list[MeasurementPublic]:
    """The user's measurements, newest first: only of `kind`, measured after `after` and
    before `before`, if given; at most `limit`."""
    found, _ = await measurement_page(session, user_id, kind, after, before, limit)
    return found


async def measurement_page(
    session: AsyncSession,
    user_id: uuid.UUID,
    kind: MeasurementKind | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    limit: int = 500,
    cursor: str | None = None,
) -> tuple[list[MeasurementPublic], str | None]:
    """A page of list_measurements, right after `cursor` if given (raises
    paging.CursorError for one it didn't give), and the next page's cursor (None on the last).
    Measurements sharing a time (a scale's weight, body fat and BMI) are ordered by id, so a
    page ending among them loses none."""
    query = select(AppleHealthMeasurement).where(AppleHealthMeasurement.user_id == user_id)
    if kind is not None:
        query = query.where(AppleHealthMeasurement.kind == kind.value)
    if after is not None:
        query = query.where(col(AppleHealthMeasurement.measured_at) > after)
    if before is not None:
        query = query.where(col(AppleHealthMeasurement.measured_at) < before)
    if cursor is not None:
        at = paging.decode(cursor)
        when, row_id = col(AppleHealthMeasurement.measured_at), col(AppleHealthMeasurement.id)
        if at.when is None:  # measurements always have a time
            raise paging.CursorError("not a measurements cursor")
        query = query.where(or_(when < at.when, and_(when == at.when, row_id > at.id)))
    limit = min(limit, LIST_MAX)
    rows = list(
        await session.exec(
            query.order_by(
                col(AppleHealthMeasurement.measured_at).desc(), col(AppleHealthMeasurement.id)
            ).limit(limit + 1)  # one more, to know whether there's a next page
        )
    )
    page, more = rows[:limit], len(rows) > limit
    next_cursor = paging.encode(page[-1].measured_at, page[-1].id) if more else None
    return [public(row) for row in page], next_cursor


async def latest(
    session: AsyncSession, user_id: uuid.UUID
) -> dict[MeasurementKind, MeasurementPublic]:
    """Each kind's latest measurement, in KINDS order (only kinds with one)."""
    rows = await session.exec(
        select(AppleHealthMeasurement)
        .where(AppleHealthMeasurement.user_id == user_id)
        .where(col(AppleHealthMeasurement.kind).in_([k.value for k in KINDS]))
        .ext(distinct_on(col(AppleHealthMeasurement.kind)))
        # Ties in the lists' order (list_measurements), so Latest is the one listed first.
        .order_by(
            col(AppleHealthMeasurement.kind),
            col(AppleHealthMeasurement.measured_at).desc(),
            col(AppleHealthMeasurement.id),
        )
    )
    found = {MeasurementKind(row.kind): public(row) for row in rows}
    return {kind: found[kind] for kind in KINDS if kind in found}


async def series(
    session: AsyncSession, user_id: uuid.UUID, kind: MeasurementKind, since: datetime | None
) -> list[tuple[datetime, float]]:
    """(measured_at, value) of a kind, oldest first, since `since` (everything if None); at
    most the latest LIST_MAX."""
    query = (
        select(AppleHealthMeasurement.measured_at, AppleHealthMeasurement.value)
        .where(AppleHealthMeasurement.user_id == user_id)
        .where(AppleHealthMeasurement.kind == kind.value)
        .order_by(col(AppleHealthMeasurement.measured_at).desc())
        .limit(LIST_MAX)
    )
    if since is not None:
        query = query.where(col(AppleHealthMeasurement.measured_at) >= since)
    return [(when, value) for when, value in await session.exec(query)][::-1]


# --- Changes and goals --------------------------------------------------------------------
# A measurement's change since the one before of its kind, judged against the user's goal for
# the kind (users.measurement_goals). The phone app applies the same rule (docs/apple-health.md,
# "Goals"), with each kind's keep_within from GET /apple-health/kinds.

TOWARD = "toward"  # the way the goal wants (or, for `keep`, within keep_within)
AWAY = "away"
# Floating point: a change this close to a limit counts as at it.
_EPSILON = 1e-9


def verdict(kind: MeasurementKind, goal: str | None, change: float) -> str | None:
    """Whether a change (this measurement less the one before, in the stored unit) is toward
    the goal or away from it. None without a goal, or for `lose` and `gain` when nothing
    changed. For `keep`, a change no bigger than the kind's keep_within is toward it."""
    if not goal:
        return None
    if goal == MeasurementGoal.keep:
        return TOWARD if abs(change) <= KINDS[kind].keep_within + _EPSILON else AWAY
    if abs(change) <= _EPSILON:
        return None
    return TOWARD if (change < 0) == (goal == MeasurementGoal.lose) else AWAY


@dataclass(frozen=True)
class Change:
    amount: float  # this one less the one before, in the stored unit
    percent: float | None  # the amount as a percentage of the one before (None if it was 0)
    verdict: str | None  # TOWARD, AWAY or None (see verdict)


def change(kind: MeasurementKind, value: float, before: float, goal: str | None) -> Change:
    amount = value - before
    percent = amount / before * 100 if before else None
    return Change(amount, percent, verdict(kind, goal, amount))


async def value_before(
    session: AsyncSession, user_id: uuid.UUID, kind: MeasurementKind, m: MeasurementPublic
) -> float | None:
    """The value of the user's measurement of `kind` just before `m`, if any: the next one in
    the lists' order (newest first, then by id), so one measured at the same time counts."""
    when = col(AppleHealthMeasurement.measured_at)
    found = await session.exec(
        select(AppleHealthMeasurement.value)
        .where(AppleHealthMeasurement.user_id == user_id)
        .where(AppleHealthMeasurement.kind == kind.value)
        .where(
            or_(
                when < m.measured_at,
                and_(when == m.measured_at, col(AppleHealthMeasurement.id) > m.id),
            )
        )
        .order_by(when.desc(), col(AppleHealthMeasurement.id))
        .limit(1)
    )
    return found.first()


async def changes(
    session: AsyncSession,
    user: User,
    kind: MeasurementKind,
    newest_first: Sequence[MeasurementPublic],
) -> list[Change | None]:
    """Each measurement's change since the one before it (the next in the list, or for the
    last, the one before it in the database), judged by the user's goal for `kind`; None for
    the first ever."""
    goal = (user.measurement_goals or {}).get(kind.value)
    found: list[Change | None] = []
    for i, m in enumerate(newest_first):
        if i + 1 < len(newest_first):
            before: float | None = newest_first[i + 1].value
        else:
            before = await value_before(session, user.id, kind, m)
        found.append(None if before is None else change(kind, m.value, before, goal))
    return found


# A measurement's change against about a week and a month ago (beside the one since the one
# before): the last one of its kind on or before the day `days` back (in the user's time zone),
# or, after a gap, an older one up to `most` days back, its change then saying how many days
# it covers. The phone app works these out from its cache by the same rule, which
# tests/measurement_change_cases.json writes down case by case.
@dataclass(frozen=True)
class Lookback:
    days: int  # how far back
    most: int  # the furthest back an earlier one may be (after a gap in measuring)


LOOKBACKS: dict[str, Lookback] = {"week": Lookback(7, 10), "month": Lookback(30, 45)}


@dataclass(frozen=True)
class ChangeOver(Change):
    days: int  # the days between the two (their days in the user's time zone)


def change_over(
    kind: MeasurementKind,
    goal: str | None,
    value: float,
    day: date,
    earlier: Sequence[tuple[date, float]],
    back: Lookback,
) -> ChangeOver | None:
    """A measurement's change (`value`, on `day`) against the last of `earlier` (the ones
    before it in the lists' order, newest first: their days and values) on or before the day
    `back.days` back; None if there's none, or it's more than `back.most` days back."""
    target = day - timedelta(days=back.days)
    for then, before in earlier:
        if then <= target:
            span = (day - then).days
            if span > back.most:
                return None
            found = change(kind, value, before, goal)
            return ChangeOver(found.amount, found.percent, found.verdict, span)
    return None


async def changes_over(
    session: AsyncSession,
    user: User,
    kind: MeasurementKind,
    newest_first: Sequence[MeasurementPublic],
    zone: tzinfo,
) -> list[dict[str, ChangeOver | None]]:
    """Each measurement's change against about a week and a month ago (LOOKBACKS, by name),
    judged by the user's goal for `kind`, with one query for those and what's before them."""
    if not newest_first:
        return []
    # From the start of the earliest day (in `zone`) any lookback can reach: days, not elapsed
    # time, so a late measurement and an early one 45 days apart (and a clock change between
    # them) are still in it.
    furthest = max(back.most for back in LOOKBACKS.values())
    oldest_day = newest_first[-1].measured_at.astimezone(zone).date()
    since = datetime.combine(oldest_day - timedelta(days=furthest), time(), zone)
    when = col(AppleHealthMeasurement.measured_at)
    rows = list(
        await session.exec(
            select(AppleHealthMeasurement.id, when, AppleHealthMeasurement.value)
            .where(AppleHealthMeasurement.user_id == user.id)
            .where(AppleHealthMeasurement.kind == kind.value)
            .where(when <= newest_first[0].measured_at)
            .where(when >= since)
            .order_by(when.desc(), col(AppleHealthMeasurement.id))
        )
    )
    days = [(row_when.astimezone(zone).date(), value) for _, row_when, value in rows]
    place = {row_id: i for i, (row_id, _, _) in enumerate(rows)}
    goal = (user.measurement_goals or {}).get(kind.value)
    found = []
    for m in newest_first:
        i = place.get(m.id)
        earlier = days[i + 1 :] if i is not None else []
        day = m.measured_at.astimezone(zone).date()
        found.append(
            {
                name: change_over(kind, goal, m.value, day, earlier, back)
                for name, back in LOOKBACKS.items()
            }
        )
    return found


# --- Daily totals --------------------------------------------------------------------------

DAILY_LIST_MAX = 5000  # days


def daily_kinds() -> list[DailyKindPublic]:
    return [
        DailyKindPublic(
            kind=kind,
            label=info.label,
            healthkit=info.healthkit,
            unit=STORED_UNIT[info.quantity],
            units=list(DAILY_UNITS[info.quantity]),
            high=info.high,
        )
        for kind, info in DAILY_KINDS.items()
    ]


def _parse_daily(total: DailyIn) -> tuple[DailyKind, date, float]:
    kind = daily_kind_for(total.type)
    if kind is None:
        raise MeasurementError(f"Unknown type {total.type!r}.")
    info = DAILY_KINDS[kind]
    if not math.isfinite(total.value):
        raise MeasurementError(f"{info.label} must be a number.")
    factors = DAILY_UNITS[info.quantity]
    name = total.unit if total.unit is not None else STORED_UNIT[info.quantity]
    if name not in factors:
        raise MeasurementError(
            f"{info.label} can't be in {name!r}: use one of {', '.join(factors)}."
        )
    value = total.value * factors[name]
    if not 0 <= value <= info.high:
        raise MeasurementError(
            f"{info.label} of {total.value:g} {name} is outside 0 to "
            f"{info.high / factors[name]:g} {name} a day."
        )
    today = server_time.now().astimezone(get_settings().timezone).date()
    if not EARLIEST_DAY <= total.date <= today + FUTURE_SLACK:
        raise MeasurementError(f"{total.date} isn't a day it could have counted.")
    return kind, total.date, value


async def _upload_daily(
    session: AsyncSession, user_id: uuid.UUID, totals: list[DailyIn]
) -> DailyUploadResult:
    """Store daily totals (in the upload's transaction): each replaces its kind's day."""
    result = DailyUploadResult()
    rows: dict[tuple[DailyKind, date], float] = {}  # a later one for the same day wins
    for index, total in enumerate(totals):
        try:
            kind, day, value = _parse_daily(total)
        except MeasurementError as error:
            result.refused.append(DailyRefused(index=index, error=str(error)))
            continue
        rows[(kind, day)] = value
    if not rows:
        return result
    existing = {
        (DailyKind(r.kind), r.day): r.value
        for r in await session.exec(
            select(AppleHealthDaily)
            .where(AppleHealthDaily.user_id == user_id)
            .where(col(AppleHealthDaily.day).in_({day for _, day in rows}))
        )
    }
    changed = {key: value for key, value in rows.items() if existing.get(key) != value}
    result.unchanged = len(rows) - len(changed)
    result.stored = sum(1 for key in changed if key not in existing)
    result.updated = len(changed) - result.stored
    if changed:
        stmt = insert(AppleHealthDaily).values(
            [
                {
                    "id": uuid.uuid4(),
                    "user_id": user_id,
                    "kind": kind.value,
                    "day": day,
                    "value": value,
                }
                for (kind, day), value in changed.items()
            ]
        )
        await session.exec(
            stmt.on_conflict_do_update(
                constraint="uq_apple_health_daily_day",
                set_={"value": stmt.excluded.value, "updated_at": func.now()},
            )
        )
    return result


def _count(value: float | None) -> int | None:
    return None if value is None else round(value)


def _day(day: date, values: dict[DailyKind, float]) -> DayPublic:
    steps = _count(values.get(DailyKind.steps))
    running = _count(values.get(DailyKind.running_steps))
    return DayPublic(
        day=day,
        steps=steps,
        running_steps=running,
        walking_steps=max(0, steps - running)
        if steps is not None and running is not None
        else None,
        walking_running_distance_m=values.get(DailyKind.walking_running_distance),
        flights_climbed=_count(values.get(DailyKind.flights_climbed)),
        active_energy_kcal=values.get(DailyKind.active_energy),
    )


async def days(
    session: AsyncSession,
    user_id: uuid.UUID,
    since: date | None = None,
    until: date | None = None,
    limit: int = 366,
) -> list[DayPublic]:
    """The user's days with any total, newest first, from `since` to `until` (both
    included), at most `limit` (DAILY_LIST_MAX)."""
    query = select(col(AppleHealthDaily.day)).where(AppleHealthDaily.user_id == user_id)
    if since is not None:
        query = query.where(col(AppleHealthDaily.day) >= since)
    if until is not None:
        query = query.where(col(AppleHealthDaily.day) <= until)
    wanted = list(
        await session.exec(
            query.distinct()
            .order_by(col(AppleHealthDaily.day).desc())
            .limit(min(limit, DAILY_LIST_MAX))
        )
    )
    return await days_of(session, user_id, wanted)


async def days_of(
    session: AsyncSession, user_id: uuid.UUID, wanted: Sequence[date]
) -> list[DayPublic]:
    """These days of the user's, in the order given."""
    if not wanted:
        return []
    values: dict[date, dict[DailyKind, float]] = {day: {} for day in wanted}
    for row in await session.exec(
        select(AppleHealthDaily)
        .where(AppleHealthDaily.user_id == user_id)
        .where(col(AppleHealthDaily.day).in_(wanted))
        .where(col(AppleHealthDaily.kind).in_([k.value for k in DAILY_KINDS]))
    ):
        values[row.day][DailyKind(row.kind)] = row.value
    return [_day(day, values[day]) for day in wanted]


@dataclass(frozen=True)
class StepDays:
    """Which day is "today" and which week is "this week" for daily totals: the one rule
    Home and Measurements both use (docs: apple-health.md, "Today and this week").

    With the user's own time zone (`own_zone`), both are simply that zone's: today there, and
    the week holding it, starting on the user's week start.

    Without one:
    - `today` is the phone's day (`phone_today`): the server's today, or tomorrow once the
      phone has sent totals for it.
    - This week is the server's: the week holding the server's today (in TIMEZONE), starting
      on the user's week start, the same week as Home's activities. So "Today" can be a day
      past this week's end, and isn't counted in it.
    """

    today: date
    week_start: date
    timezone: str
    own_zone: bool = False

    @property
    def week_end(self) -> date:
        """The day after this week's last."""
        return self.week_start + timedelta(days=7)


async def step_days(session: AsyncSession, user: User) -> StepDays:
    first_day = WeekStart(user.week_start).weekday
    if user.time_zone:
        today = server_time.today(user.time_zone)
        return StepDays(
            today=today,
            week_start=server_time.week_start(today, first_day),
            timezone=str(server_time.zone(user.time_zone)),
            own_zone=True,
        )
    return StepDays(
        today=await phone_today(session, user.id),
        week_start=server_time.week_start(server_time.today(), WeekStart(user.week_start).weekday),
        timezone=str(get_settings().timezone),
    )


async def phone_today(session: AsyncSession, user_id: uuid.UUID) -> date:
    """Today on the user's phone, as near as the server can tell: the server's today (in
    TIMEZONE), or tomorrow if the phone has sent totals for it already (it's ahead)."""
    today = server_time.now().astimezone(get_settings().timezone).date()
    tomorrow = today + FUTURE_SLACK
    ahead = await session.exec(
        select(col(AppleHealthDaily.day))
        .where(AppleHealthDaily.user_id == user_id, AppleHealthDaily.day == tomorrow)
        .limit(1)
    )
    return tomorrow if ahead.first() is not None else today


async def delete_day(session: AsyncSession, user_id: uuid.UUID, day: date) -> int:
    """Delete a day's totals, every kind. Returns how many there were."""
    result = await session.exec(
        delete(AppleHealthDaily)
        .where(col(AppleHealthDaily.user_id) == user_id)
        .where(col(AppleHealthDaily.day) == day)
    )
    await session.commit()
    return int(result.rowcount)
