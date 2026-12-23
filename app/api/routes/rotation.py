from fastapi import APIRouter, HTTPException, status

from app.api.deps import CurrentUser, SessionDep, TimeZoneDep
from app.models.rotation import RotationRules, RotationStatus
from app.services import rotation

router = APIRouter(prefix="/rotation", tags=["rotation"])


@router.get("")
async def read_status(session: SessionDep, user: CurrentUser, tz: TimeZoneDep) -> RotationStatus:
    """What you did yesterday, what's on today and what's next tomorrow.

    Follows what you did, not the calendar: activities count as workouts by name (ignoring case
    and spacing), and the rotation day after the last one you did is next, so a missed day
    shifts the rotation. Today shows its workouts `done` and `remaining`; until you do one of
    today's, tomorrow assumes you will. With no rotation set up, `rotation_day` is null and only
    the activities are listed.

    Dates (which day is today, and which day each activity falls on) are in `tz`, the same as
    GET /home's rotation for the same `tz`; without it, in your time zone (`time_zone`), or the
    server's TIMEZONE if you haven't set one. A client
    that labels them from its own calendar (Yesterday, Today) should send its time zone. 422
    for a time zone the server doesn't know."""
    return await rotation.status(session, user, tz=tz)


@router.get("/rules")
async def read_rules(session: SessionDep, user: CurrentUser) -> RotationRules:
    """Your rotation: its days in order, each with its workouts, and `routines`: the routine
    (`GET /routines`) for each of your name presets that has one."""
    return await rotation.rules_with_routines(session, user)


@router.put("/rules")
async def set_rules(body: RotationRules, session: SessionDep, user: CurrentUser) -> RotationRules:
    """Replace your rotation. Empty `days` removes it. Workouts must be your name presets (of
    any sport type; see `/users/me/name-presets`), or already in the rotation, since activities
    count as workouts by name. Two to 7 days, at most 10 workouts a day, each workout in only
    one day. 422 otherwise. `paused` workouts stay in their days but aren't planned, and a day
    whose workouts are all paused is skipped (for an injury, or a break from one kind of
    workout); names not in `days` are dropped from it.

    `routines` gives workouts a routine to do them by, `{"Leg Day": "<routine id>"}`, for any of
    your name presets, in `days` or not. It replaces them all; left out, they stay as they are."""
    try:
        return await rotation.set_rules(session, user, body)
    except rotation.RotationError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)) from None


@router.delete("/rules", status_code=status.HTTP_204_NO_CONTENT)
async def clear_rules(session: SessionDep, user: CurrentUser) -> None:
    """Remove your rotation (the same as `PUT` with empty `days`). Workouts keep their
    routines."""
    await rotation.clear(session, user)
