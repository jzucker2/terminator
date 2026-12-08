"""Read stored Strava gear from Postgres, with usage computed from stored activities.

Never calls Strava. Gear is fetched by the sync job (see `strava.sync_gear`).
"""

import uuid
from typing import Any

from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import StravaActivity, StravaGear
from app.models.strava import GearKind, GearPublic


def _query(user_id: uuid.UUID) -> tuple[Any, Any]:
    """Gear rows with usage columns, and the usage subquery (for ordering)."""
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
        )
        .outerjoin(usage, usage.c.gear_id == col(StravaGear.strava_id))
        .where(col(StravaGear.user_id) == user_id)
    )
    return query, usage


def _public(row: Any) -> GearPublic:
    gear, count, distance, first, last = row
    return GearPublic.model_validate(
        gear,
        update={
            "activity_count": count,
            "activity_distance_m": float(distance),
            "first_used_at": first,
            "last_used_at": last,
        },
    )


async def list_gear(
    session: AsyncSession, user_id: uuid.UUID, kind: GearKind | None = None
) -> list[GearPublic]:
    """The user's gear, most recently used first (never-used gear last)."""
    query, usage = _query(user_id)
    if kind is not None:
        query = query.where(col(StravaGear.kind) == kind.value)
    rows = await session.exec(
        query.order_by(usage.c.last_used_at.desc().nulls_last(), col(StravaGear.strava_id))
    )
    return [_public(r) for r in rows]


async def get_gear(session: AsyncSession, user_id: uuid.UUID, gear_id: str) -> GearPublic | None:
    query, _ = _query(user_id)
    row = (await session.exec(query.where(col(StravaGear.strava_id) == gear_id))).first()
    return _public(row) if row is not None else None
