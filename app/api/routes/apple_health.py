"""Body measurements from Apple Health, or added by hand, and daily totals (steps, ...) from
Apple Health: health data kept only for you (see /privacy)."""

import uuid
from datetime import date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from app.api.deps import CurrentUser, SessionDep, login_or_api_key
from app.core import apple_health_events
from app.core import time as server_time
from app.core.time import with_server_tz
from app.models import User
from app.models.api_key import ApiKeyScope
from app.models.apple_health import (
    DailyKindPublic,
    DayPublic,
    HealthUpload,
    HealthUploadResult,
    KindPublic,
    MeasurementCreate,
    MeasurementKind,
    MeasurementPublic,
)
from app.services import apple_health, paging

router = APIRouter(prefix="/apple-health", tags=["apple-health"])

Uploader = Annotated[User, Depends(login_or_api_key(ApiKeyScope.apple_health))]


def _refused(error: apple_health.MeasurementError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error))


@router.get("/kinds")
async def list_kinds(user: CurrentUser) -> list[KindPublic]:
    """The kinds of measurement kept: each one's HealthKit type, the unit it's stored and
    returned in, the units it may be sent in, and its sensible range (anything outside it is
    refused)."""
    return apple_health.kinds()


@router.post("/samples")
async def upload_samples(
    body: HealthUpload, request: Request, session: SessionDep, user: Uploader
) -> HealthUploadResult:
    """Send samples from Apple Health, with your login or an API key with the `apple_health`
    scope (Integrations). Each sample: its `id` (the HKSample's UUID), its `type` (a kind, or
    its HealthKit identifier), `value`, `unit` (one of the kind's; its stored unit if left
    out), `date` and `source_name`. A sample sent again (by `id`) replaces itself, so batches
    may overlap. `deleted` lists ids deleted in Apple Health, applied first. `daily` holds daily
    totals: each its `type` (a daily kind, or its HealthKit identifier), `date` (the phone's
    day), `value` and `unit`, replacing that day's total of its kind (see GET /daily/kinds).
    At most 1000 of each. A sample or total that can't be stored is listed in `refused` (or
    `daily.refused`) and the rest are stored; 422, storing nothing, if it would pass the limit
    of measurements."""
    try:
        result = await apple_health.upload(session, user.id, body, server_time.zone(user.time_zone))
    except apple_health.MeasurementError as error:
        apple_health_events.samples(request, {"refused": len(body.samples) + len(body.daily)})
        raise _refused(error) from None
    daily = result.daily
    apple_health_events.samples(
        request,
        {
            "stored": result.stored + daily.stored,
            "updated": result.updated + daily.updated,
            "unchanged": result.unchanged + daily.unchanged,
            "deleted": result.deleted,
            "refused": len(result.refused) + len(daily.refused),
        },
    )
    return result


@router.get("/measurements")
async def list_measurements(
    session: SessionDep,
    user: CurrentUser,
    request: Request,
    response: Response,
    kind: MeasurementKind | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=apple_health.LIST_MAX)] = 500,
    cursor: Annotated[str | None, Query(max_length=500, description=paging.CURSOR_HELP)] = None,
) -> list[MeasurementPublic]:
    """Your measurements, newest first, each in its kind's stored unit: only of `kind`, and
    measured after `after` and before `before` (without an offset, in your time zone, or the
    server's TIMEZONE if you haven't set one), if given.

    When there's more, a `Link` header gives the next page (`<...>; rel="next"`): this request
    again with a `cursor`, which starts right after this page's last measurement, so none are
    lost or repeated, even several measured at the same moment."""
    tz = server_time.zone(user.time_zone)
    try:
        found, next_cursor = await apple_health.measurement_page(
            session,
            user.id,
            kind,
            with_server_tz(after, tz),
            with_server_tz(before, tz),
            limit,
            cursor,
        )
    except paging.CursorError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Not a cursor this server gave"
        ) from None
    if next_cursor is not None:
        response.headers["Link"] = f'<{next_link(request, next_cursor)}>; rel="next"'
    return found


def next_link(request: Request, cursor: str) -> str:
    """This request's path and query with `cursor` in place of any it had: relative, so it
    holds behind a proxy that changes the host or scheme."""
    query = request.url.include_query_params(cursor=cursor).query
    return f"{request.url.path}?{query}"


@router.post(
    "/measurements",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Added before, with this `client_id`: that one, unchanged"}},
)
async def add_measurement(
    body: MeasurementCreate, session: SessionDep, user: CurrentUser, response: Response
) -> MeasurementPublic:
    """Add a measurement by hand: its `kind`, `value` in `unit` (one of the kind's; its stored
    unit if left out) and `measured_at` (now if left out). 422 if it's outside the kind's
    range or in the future.

    `client_id` (optional, up to 100 characters) makes it safe to send again: give each new
    measurement its own, and send the same one on a retry. If you have a measurement with it
    already, that one is returned with 200 and nothing is stored, whatever the rest says."""
    try:
        row, new = await apple_health.add(session, user.id, body, server_time.zone(user.time_zone))
    except apple_health.MeasurementError as error:
        raise _refused(error) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return apple_health.public(row)


@router.delete("/measurements/{measurement_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_measurement(
    measurement_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> None:
    """Delete a measurement. One from Apple Health comes back if it's sent again."""
    row = await apple_health.get(session, user.id, measurement_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Measurement not found")
    await apple_health.delete_one(session, row)


@router.get("/daily/kinds")
async def list_daily_kinds(user: CurrentUser) -> list[DailyKindPublic]:
    """The daily totals kept: each one's HealthKit type (null for running steps, which the
    phone works out from its running workouts), the unit it's stored in, the units it may be
    sent in, and the most a day may have."""
    return apple_health.daily_kinds()


@router.get("/daily")
async def list_days(
    session: SessionDep,
    user: CurrentUser,
    since: date | None = None,
    until: date | None = None,
    limit: Annotated[int, Query(ge=1, le=apple_health.DAILY_LIST_MAX)] = 366,
) -> list[DayPublic]:
    """Your days with daily totals, newest first, from `since` to `until` (both included), if
    given. `walking_steps` is steps less running steps, when both were sent; anything not sent
    is null."""
    return await apple_health.days(session, user.id, since, until, limit)


@router.delete("/daily/{day}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_day(day: date, session: SessionDep, user: CurrentUser) -> None:
    """Delete a day's totals, every kind. They come back if Apple Health sends them again."""
    if not await apple_health.delete_day(session, user.id, day):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No totals for that day")
