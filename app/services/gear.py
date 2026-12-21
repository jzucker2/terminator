"""Read stored Strava gear from Postgres, with usage computed from stored activities, and
change our own fields on it (active, running, local default).

Never calls Strava. Gear is fetched by the sync job (see `strava.sync_gear`), and by gear jobs
(`followups.fetch_gear`), which `queue_refresh` asks for.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from fastapi.concurrency import run_in_threadpool
from rq import Queue
from sqlalchemy.orm import aliased
from sqlmodel import col, exists, false, func, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import StravaActivity, StravaGear
from app.models.strava import (
    GearBulkUpdate,
    GearDefaults,
    GearKind,
    GearPublic,
    GearRefresh,
    GearUpdate,
)
from app.services import labels
from app.worker import followups

# Our fields as SQL, matching GearPublic.active and .running.
ACTIVE = func.coalesce(col(StravaGear.is_active), ~func.coalesce(col(StravaGear.retired), false()))
RUNNING = func.coalesce(col(StravaGear.is_running), col(StravaGear.kind) == GearKind.shoe.value)


def _default() -> Any:
    """Whether a row is the default of its kind here: the local default, or Strava's primary
    when no gear of its kind (of the same user) is the local default."""
    other = aliased(StravaGear)
    local_of_kind = exists().where(
        col(other.user_id) == col(StravaGear.user_id),
        col(other.kind) == col(StravaGear.kind),
        col(other.local_default),
    )
    return col(StravaGear.local_default) | (
        func.coalesce(col(StravaGear.primary), false()) & ~local_of_kind
    )


DEFAULT = _default()


@dataclass(frozen=True)
class GearFilters:
    kind: GearKind | None = None
    active: bool | None = None
    running: bool | None = None
    default: bool | None = None

    def apply(self, query: Any) -> Any:
        if self.kind is not None:
            query = query.where(col(StravaGear.kind) == self.kind.value)
        for expr, wanted in (
            (ACTIVE, self.active),
            (RUNNING, self.running),
            (DEFAULT, self.default),
        ):
            if wanted is not None:
                query = query.where(expr if wanted else ~expr)
        return query


def _query(user_id: uuid.UUID) -> tuple[Any, Any]:
    """Gear rows with usage columns and `default`, and the usage subquery (for ordering)."""
    usage = (
        select(  # type: ignore[call-overload]
            col(StravaActivity.gear_id).label("gear_id"),
            func.count().label("activity_count"),
            func.coalesce(func.sum(StravaActivity.distance_m), 0.0).label("activity_distance_m"),
            func.min(StravaActivity.start_date).label("first_used_at"),
            func.max(StravaActivity.start_date).label("last_used_at"),
        )
        .where(col(StravaActivity.user_id) == user_id, col(StravaActivity.gear_id).is_not(None))
        .group_by(col(StravaActivity.gear_id))
        .subquery()
    )
    query = (
        select(  # type: ignore[call-overload]
            StravaGear,
            func.coalesce(usage.c.activity_count, 0),
            func.coalesce(usage.c.activity_distance_m, 0.0),
            usage.c.first_used_at,
            usage.c.last_used_at,
            DEFAULT,
        )
        .outerjoin(usage, usage.c.gear_id == col(StravaGear.strava_id))
        .where(col(StravaGear.user_id) == user_id)
    )
    return query, usage


def _public(row: Any) -> GearPublic:
    gear, count, distance, first, last, default = row
    return GearPublic.model_validate(
        gear,
        update={
            "activity_count": count,
            "activity_distance_m": float(distance),
            "first_used_at": first,
            "last_used_at": last,
            "default": bool(default),
        },
    )


async def list_gear(
    session: AsyncSession, user_id: uuid.UUID, filters: GearFilters | None = None
) -> list[GearPublic]:
    """The user's gear, most recently used first (never-used gear last)."""
    query, usage = _query(user_id)
    query = (filters or GearFilters()).apply(query)
    rows = await session.exec(
        query.order_by(usage.c.last_used_at.desc().nulls_last(), col(StravaGear.strava_id))
    )
    return [_public(r) for r in rows]


async def get_gear(session: AsyncSession, user_id: uuid.UUID, gear_id: str) -> GearPublic | None:
    query, _ = _query(user_id)
    row = (await session.exec(query.where(col(StravaGear.strava_id) == gear_id))).first()
    return _public(row) if row is not None else None


# Sport types whose gear is shoes for running: running gear comes first in the edit dialog.
RUN_SPORTS = frozenset({"Run", "TrailRun", "VirtualRun"})


async def for_edit(
    session: AsyncSession, user_id: uuid.UUID, activity: StravaActivity
) -> list[GearPublic]:
    """Gear to offer in the activity edit dialog: active gear only, plus the activity's
    current gear even if it isn't. For runs, running gear comes first; then the kind the sport
    is done in (`labels.GEAR_SPORTS`: shoes for a walk, bikes for a ride); then the defaults;
    each group most recently used first. The sport type can change in the same form, so
    nothing is hidden by sport."""
    items = await list_gear(session, user_id, GearFilters(active=True))
    if activity.gear_id and activity.gear_id not in {g.strava_id for g in items}:
        current = await get_gear(session, user_id, activity.gear_id)
        if current is not None:
            items.append(current)
    runs = activity.sport_type in RUN_SPORTS
    kind = labels.gear_kind_for(activity.sport_type)
    return sorted(
        items,
        key=lambda g: (runs and not g.running, kind is not None and g.kind != kind, not g.default),
    )


async def defaults(session: AsyncSession, user_id: uuid.UUID) -> GearDefaults:
    """The default bike and shoes here (local default, else Strava's primary)."""
    found = {g.kind: g for g in await list_gear(session, user_id, GearFilters(default=True))}
    return GearDefaults(bike=found.get(GearKind.bike), shoe=found.get(GearKind.shoe))


async def update_gear(
    session: AsyncSession, user_id: uuid.UUID, gear_id: str, changes: GearUpdate
) -> GearPublic | None:
    """Change our fields on one item of gear (only those set in `changes`; null is a value
    for is_active and is_running). None if the user has no such gear."""
    row = (
        await session.exec(
            select(StravaGear).where(
                col(StravaGear.user_id) == user_id, col(StravaGear.strava_id) == gear_id
            )
        )
    ).first()
    if row is None:
        return None
    sent = changes.model_fields_set
    for field in ("is_active", "is_running"):
        if field in sent:
            setattr(row, field, getattr(changes, field))
    if "local_default" in sent and changes.local_default is not None:
        if changes.local_default:
            # One local default per kind: the new one replaces any other.
            await session.exec(
                update(StravaGear)
                .where(
                    col(StravaGear.user_id) == user_id,
                    col(StravaGear.kind) == row.kind,
                    col(StravaGear.id) != row.id,
                    col(StravaGear.local_default),
                )
                .values(local_default=False)
            )
        row.local_default = changes.local_default
    session.add(row)
    await session.commit()
    return await get_gear(session, user_id, gear_id)


async def update_many(session: AsyncSession, user_id: uuid.UUID, changes: GearBulkUpdate) -> int:
    """The same change (is_active, is_running; those set, null included) to several items of
    the user's gear. Returns how many were found; ids that aren't the user's are skipped."""
    values = {
        field: getattr(changes, field)
        for field in ("is_active", "is_running")
        if field in changes.model_fields_set
    }
    query = select(func.count()).where(
        col(StravaGear.user_id) == user_id, col(StravaGear.strava_id).in_(changes.gear_ids)
    )
    found = (await session.exec(query)).one()
    if values and found:
        await session.exec(
            update(StravaGear)
            .where(
                col(StravaGear.user_id) == user_id,
                col(StravaGear.strava_id).in_(changes.gear_ids),
            )
            .values(**values, updated_at=func.now())
        )
        await session.commit()
    return int(found)


async def queue_refresh(
    session: AsyncSession, queue: Queue, user_id: uuid.UUID, gear_id: str | None = None
) -> GearRefresh | None:
    """Fetch the user's gear from Strava again, in gear jobs (one Strava call each, one at a
    time across everyone): `gear_id`, or all of it that Strava still has. None if `gear_id`
    isn't theirs. Gear with a job pending already isn't asked for twice."""
    query = select(StravaGear.strava_id).where(
        StravaGear.user_id == user_id, col(StravaGear.deleted_in_strava).is_(False)
    )
    if gear_id is not None:
        query = query.where(StravaGear.strava_id == gear_id)
    ids = list(await session.exec(query))
    if gear_id is not None and not ids:
        return None
    queued = await run_in_threadpool(followups.queue_gear, user_id, ids, queue)
    return GearRefresh(queued=queued, already_queued=len(ids) - queued)
