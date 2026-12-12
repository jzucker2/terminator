"""Body measurements from Apple Health (shared by the API and the GUI).

Apple Health has no web API, so something on the iPhone sends its samples: the phone app
with its login, or a Shortcut (or an export app) with an `apple_health` API key, to
`POST /apple-health/samples`. A sample sent again replaces itself (by its id), so sending
overlapping batches is safe. Measurements can be added by hand too.

Health data: kept only for its user, deleted with the account (the table cascades from users),
never sent on, and in metrics only as counts of samples received.
"""

import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.models.apple_health import (
    KINDS,
    STORED_UNIT,
    UNITS,
    AppleHealthMeasurement,
    HealthUpload,
    HealthUploadResult,
    KindPublic,
    MeasurementCreate,
    MeasurementKind,
    MeasurementPublic,
    SampleIn,
    SampleRefused,
    Source,
    kind_for,
)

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


def _when(value: datetime | None) -> datetime:
    """A measurement's time, aware and in UTC; now if None. Raises MeasurementError."""
    when = server_time.with_server_tz(value) if value is not None else server_time.now()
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
    )


@dataclass(frozen=True)
class _Row:
    sample_id: str
    kind: MeasurementKind
    value: float
    measured_at: datetime
    source_name: str | None


def _parse(sample: SampleIn) -> _Row:
    kind = kind_for(sample.type)
    if kind is None:
        raise MeasurementError(f"Unknown type {sample.type!r}.")
    when = _when(sample.date)
    return _Row(
        sample_id=sample.id or f"{kind.value}@{when.isoformat()}",
        kind=kind,
        value=to_stored(kind, sample.value, sample.unit),
        measured_at=when,
        source_name=(sample.source_name or "").strip() or None,
    )


async def count(session: AsyncSession, user_id: uuid.UUID) -> int:
    query = select(func.count()).where(AppleHealthMeasurement.user_id == user_id)
    return (await session.exec(query)).one()


async def upload(
    session: AsyncSession, user_id: uuid.UUID, body: HealthUpload
) -> HealthUploadResult:
    """Store an upload from Apple Health: deletions first, then the samples, each new one
    added and each sent before replaced. A sample that can't be stored (an unknown type or
    unit, a value outside its kind's range) is refused alone; the rest are stored. Raises
    MeasurementError, storing nothing, if it would take the user past MAX_PER_USER."""
    refused: list[SampleRefused] = []
    rows: dict[str, _Row] = {}  # by sample id; a later one wins
    for index, sample in enumerate(body.samples):
        try:
            row = _parse(sample)
        except MeasurementError as error:
            refused.append(SampleRefused(index=index, id=sample.id, error=str(error)))
            continue
        rows[row.sample_id] = row

    deleted = 0
    if body.deleted:
        result = await session.exec(
            delete(AppleHealthMeasurement)
            .where(col(AppleHealthMeasurement.user_id) == user_id)
            .where(col(AppleHealthMeasurement.source) == Source.health.value)
            .where(col(AppleHealthMeasurement.sample_id).in_(set(body.deleted)))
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
    await session.commit()
    return HealthUploadResult(
        stored=stored,
        updated=len(changed) - stored,
        unchanged=len(rows) - len(changed),
        deleted=deleted,
        refused=refused,
    )


async def add(
    session: AsyncSession, user_id: uuid.UUID, body: MeasurementCreate
) -> AppleHealthMeasurement:
    """Add a measurement by hand. Raises MeasurementError."""
    if await count(session, user_id) >= MAX_PER_USER:
        raise MeasurementError(f"You have {MAX_PER_USER:,} measurements: delete some first.")
    row = AppleHealthMeasurement(
        user_id=user_id,
        kind=body.kind.value,
        value=to_stored(body.kind, body.value, body.unit),
        measured_at=_when(body.measured_at),
        source=Source.manual.value,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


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
    query = select(AppleHealthMeasurement).where(AppleHealthMeasurement.user_id == user_id)
    if kind is not None:
        query = query.where(AppleHealthMeasurement.kind == kind.value)
    if after is not None:
        query = query.where(col(AppleHealthMeasurement.measured_at) > after)
    if before is not None:
        query = query.where(col(AppleHealthMeasurement.measured_at) < before)
    query = query.order_by(
        col(AppleHealthMeasurement.measured_at).desc(), col(AppleHealthMeasurement.id)
    ).limit(min(limit, LIST_MAX))
    return [public(row) for row in await session.exec(query)]


async def latest(
    session: AsyncSession, user_id: uuid.UUID
) -> dict[MeasurementKind, MeasurementPublic]:
    """Each kind's latest measurement, in KINDS order (only kinds with one)."""
    rows = await session.exec(
        select(AppleHealthMeasurement)
        .where(AppleHealthMeasurement.user_id == user_id)
        .where(col(AppleHealthMeasurement.kind).in_([k.value for k in KINDS]))
        .ext(distinct_on(col(AppleHealthMeasurement.kind)))
        .order_by(col(AppleHealthMeasurement.kind), col(AppleHealthMeasurement.measured_at).desc())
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
