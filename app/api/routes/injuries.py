"""Injuries and their check-ins: health data kept only for you (see /privacy)."""

import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status

from app.api.deps import CurrentUser, SessionDep
from app.models.injury import (
    CheckInCreate,
    CheckInPublic,
    CourseDay,
    Injury,
    InjuryCreate,
    InjuryDetail,
    InjuryPublic,
    InjuryUpdate,
)
from app.services import injuries

router = APIRouter(prefix="/injuries", tags=["injuries"])


async def _owned(session: SessionDep, user: CurrentUser, injury_id: uuid.UUID) -> Injury:
    injury = await injuries.get(session, user.id, injury_id)
    if injury is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Injury not found")
    return injury


def _refused(error: injuries.InjuryError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error))


@router.get("")
async def list_injuries(session: SessionDep, user: CurrentUser) -> list[InjuryPublic]:
    """Your injuries, each with its latest check-in: current ones (no `ended_on`) first, latest
    start first, then the rest, latest end first."""
    return await injuries.list_injuries(session, user.id)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Added before, with this `client_id`: that one, unchanged"}},
)
async def create_injury(
    body: InjuryCreate, session: SessionDep, user: CurrentUser, response: Response
) -> InjuryDetail:
    """Add an injury: what it is, where (`body_part`), when it started, and `ended_on` once
    it's over (leave it out while it lasts). Neither date after today, and it can't end before
    it starts; at most 200 injuries. 422 otherwise.

    `client_id` (optional, up to 100 characters) makes it safe to send again: give each new
    injury its own, and send the same one on a retry. If you have an injury with it already,
    that one is returned with 200 and nothing is stored, whatever the rest says."""
    try:
        injury, new = await injuries.create(session, user.id, body)
    except injuries.InjuryError as error:
        raise _refused(error) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return await injuries.detail(session, injury)


@router.get("/{injury_id}")
async def read_injury(injury_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> InjuryDetail:
    """An injury and its check-ins, newest first."""
    return await injuries.detail(session, await _owned(session, user, injury_id))


@router.patch("/{injury_id}")
async def update_injury(
    injury_id: uuid.UUID, body: InjuryUpdate, session: SessionDep, user: CurrentUser
) -> InjuryDetail:
    """Change the fields given. `ended_on` set: it's over; `null`: current again. It can't
    start after its first check-in (422)."""
    injury = await _owned(session, user, injury_id)
    try:
        await injuries.update(session, injury, body)
    except injuries.InjuryError as error:
        raise _refused(error) from None
    return await injuries.detail(session, injury)


@router.delete("/{injury_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_injury(injury_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> None:
    """Delete an injury and its check-ins, for good."""
    await injuries.delete(session, await _owned(session, user, injury_id))


@router.get("/{injury_id}/course")
async def read_course(
    injury_id: uuid.UUID,
    session: SessionDep,
    user: CurrentUser,
    sport_type: Annotated[list[str] | None, Query()] = None,
    preset: Annotated[list[str] | None, Query()] = None,
) -> list[CourseDay]:
    """The injury's course: each date with check-ins or activities, newest first. Every
    check-in is listed; activities from its start to its end (today while it lasts, or its last
    check-in if later), at most the last 366 days of that; only of these `sport_type`s
    (`unknown`: none) and name `preset`s (renamed with one, or named like one), each
    repeatable, if given. Dates are in your time zone (or the server's TIMEZONE)."""
    injury = await _owned(session, user, injury_id)
    return await injuries.course(
        session, injury, tuple(sport_type or ()), tuple(preset) if preset else None
    )


@router.post(
    "/{injury_id}/check-ins",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Added before, with this `client_id`: that one, unchanged"}},
)
async def add_check_in(
    injury_id: uuid.UUID,
    body: CheckInCreate,
    session: SessionDep,
    user: CurrentUser,
    response: Response,
) -> CheckInPublic:
    """How it is on a date (today if `checked_on` is left out): a `pain` score from 0 (none) to
    10, how it feels against the last check-in (`feeling`: better, same or worse), a `note`;
    at least one of the three. Not after today or before the injury started. 422 otherwise.

    `client_id` (optional, up to 100 characters) makes it safe to send again, as for injuries:
    if the injury has a check-in with it already, that one is returned with 200 and nothing is
    stored."""
    injury = await _owned(session, user, injury_id)
    try:
        check_in, new = await injuries.add_check_in(session, injury, body)
    except injuries.InjuryError as error:
        raise _refused(error) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return CheckInPublic.model_validate(check_in)


@router.delete("/{injury_id}/check-ins/{check_in_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_check_in(
    injury_id: uuid.UUID, check_in_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> None:
    """Delete a check-in."""
    injury = await _owned(session, user, injury_id)
    if not await injuries.delete_check_in(session, injury, check_in_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Check-in not found")
