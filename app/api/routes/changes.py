"""What changed since the last pull, for the phone app."""

from typing import Annotated

from fastapi import APIRouter, Query, Request

from app.api.deps import CurrentUser, SessionDep
from app.core import changes_events
from app.models.changes import Changes
from app.services import changes

router = APIRouter(prefix="/changes", tags=["changes"])


@router.get("")
async def read_changes(
    request: Request,
    session: SessionDep,
    user: CurrentUser,
    since: Annotated[str | None, Query(max_length=1000)] = None,
) -> Changes:
    """What changed since `since` (the `cursor` the last answer gave): activities, measurements
    days, check-ins, exercises and workouts changed or deleted since, and your gear, injuries and
    routines whole if anything in them changed (else null). Apply `deleted` first, then the
    rest, and keep `cursor` for next time.

    Something changed shortly before the last answer may come again: store by id. `reset`
    (no `since`, one over 30 days old, or too much changed to send): pull everything the usual
    way, then keep this `cursor`. `refetch_activities`: your name presets or default gear
    changed, so every activity's `missing` may have: pull activities again. Likewise
    `refetch_exercises` (the built-in library changed) and `refetch_workouts` (too many changed
    to send, such as by renaming an exercise you do often)."""
    answer = await changes.changes(session, user, since)
    changes_events.answered(request, "reset" if answer.reset else "changes")
    return answer
