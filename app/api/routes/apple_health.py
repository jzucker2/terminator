"""Body measurements from Apple Health, or added by hand: health data kept only for you (see
/privacy)."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.api.deps import CurrentUser, SessionDep, login_or_api_key
from app.core import apple_health_events
from app.core.time import with_server_tz
from app.models import User
from app.models.api_key import ApiKeyScope
from app.models.apple_health import (
    HealthUpload,
    HealthUploadResult,
    KindPublic,
    MeasurementCreate,
    MeasurementKind,
    MeasurementPublic,
)
from app.services import apple_health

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
    may overlap. `deleted` lists ids deleted in Apple Health, applied first. At most 1000 of
    each. A sample that can't be stored is listed in `refused` and the rest are stored; 422,
    storing nothing, if it would pass the limit of measurements."""
    try:
        result = await apple_health.upload(session, user.id, body)
    except apple_health.MeasurementError as error:
        apple_health_events.samples(request, {"refused": len(body.samples)})
        raise _refused(error) from None
    apple_health_events.samples(
        request,
        {
            "stored": result.stored,
            "updated": result.updated,
            "unchanged": result.unchanged,
            "deleted": result.deleted,
            "refused": len(result.refused),
        },
    )
    return result


@router.get("/measurements")
async def list_measurements(
    session: SessionDep,
    user: CurrentUser,
    kind: MeasurementKind | None = None,
    after: datetime | None = None,
    before: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=apple_health.LIST_MAX)] = 500,
) -> list[MeasurementPublic]:
    """Your measurements, newest first, each in its kind's stored unit: only of `kind`, and
    measured after `after` and before `before` (without an offset, in the server's
    TIMEZONE), if given."""
    return await apple_health.list_measurements(
        session, user.id, kind, with_server_tz(after), with_server_tz(before), limit
    )


@router.post("/measurements", status_code=status.HTTP_201_CREATED)
async def add_measurement(
    body: MeasurementCreate, session: SessionDep, user: CurrentUser
) -> MeasurementPublic:
    """Add a measurement by hand: its `kind`, `value` in `unit` (one of the kind's; its stored
    unit if left out) and `measured_at` (now if left out). 422 if it's outside the kind's
    range or in the future."""
    try:
        row = await apple_health.add(session, user.id, body)
    except apple_health.MeasurementError as error:
        raise _refused(error) from None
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
