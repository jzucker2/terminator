"""Your devices: phone app logins, and where their push notifications go."""

import uuid

from fastapi import APIRouter, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool

from app.api.deps import CurrentLogin, QueueDep, SessionDep
from app.models import Device
from app.models.device import DevicePublic, DeviceUpdate
from app.models.strava import JobAccepted
from app.services import devices, push
from app.worker import followups

router = APIRouter(prefix="/devices", tags=["devices"])

NOT_A_DEVICE = "This login isn't a device's. The phone app logs in with POST /auth/device-login."


def _current(login: CurrentLogin) -> Device:
    if login.device is None:
        raise HTTPException(status.HTTP_409_CONFLICT, NOT_A_DEVICE)
    return login.device


@router.get("")
async def list_devices(session: SessionDep, login: CurrentLogin) -> list[DevicePublic]:
    """Your devices, most recently seen first. `current` marks the one making this request."""
    current = login.device.id if login.device else None
    return [devices.public(d, current) for d in await devices.list_devices(session, login.user.id)]


@router.patch("/current")
async def update_current(
    body: DeviceUpdate, session: SessionDep, login: CurrentLogin
) -> DevicePublic:
    """From the app: set its push token once it has one (or a new one), or its name or
    version. Leave out what doesn't change; `push_token: null` stops notifications. 409 for a
    login that isn't a device's."""
    device = _current(login)
    await devices.update_device(session, device, body.model_dump(exclude_unset=True))
    return devices.public(device, device.id)


@router.post("/current/test-push", status_code=status.HTTP_202_ACCEPTED)
async def test_push(session: SessionDep, login: CurrentLogin, queue: QueueDep) -> JobAccepted:
    """From the app: queue a test notification to this device (category `terminator.test`),
    unless one is still pending. 409 for a login that isn't a device's, or a device without a
    push token; 503 while this server can't send notifications (APNs not set up, or turned
    off for everyone). Follow it with GET /jobs/{job_id}: its result is `sent`, or what Apple
    said (`unregistered`: Apple doesn't know the token, so it's dropped; send a new one)."""
    device = _current(login)
    if device.push_token is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This device has no push token.")
    if not await push.aenabled(session):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "This server isn't sending notifications."
        )
    job = await run_in_threadpool(followups.queue_test_push, queue, login.user.id, device.id)
    return JobAccepted(job_id=job.job_id, status=job.status, already_queued=not job.created)


@router.delete("/current", status_code=status.HTTP_204_NO_CONTENT)
async def log_out_current(session: SessionDep, login: CurrentLogin) -> Response:
    """Log this device out: its tokens stop working and it gets no more notifications."""
    await devices.remove(session, _current(login))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_device(device_id: uuid.UUID, session: SessionDep, login: CurrentLogin) -> Response:
    """Remove one of your devices (a lost phone): it's logged out at once."""
    device = await devices.get(session, login.user.id, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    await devices.remove(session, device)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
