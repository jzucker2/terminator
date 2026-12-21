"""Our gear fields as SQL, matching GearPublic.active, .running and .default.

A module of their own, needing only the models, so that services/push.py can use them without
importing services/gear.py (which imports the worker's follow-ups and the labels, which import
push again).
"""

from typing import Any

from sqlalchemy.orm import aliased
from sqlmodel import col, exists, false, func

from app.models import StravaGear
from app.models.strava import GearKind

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
