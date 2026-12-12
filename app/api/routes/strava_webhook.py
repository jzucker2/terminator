"""Strava push-subscription endpoints. Only mounted when STRAVA_WEBHOOK_ENABLED=true.

Register the subscription once with `make strava-subscribe` (see docs/strava-webhook.md).
Their address ends in STRAVA_WEBHOOK_VERIFY_TOKEN: Strava doesn't sign its events, so the
address is what keeps anyone else from sending them (each costs a read from the app's Strava
quota, shared by every user).
"""

import hmac
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from pydantic import BaseModel
from sqlmodel import select

from app.api.deps import QueueDep, SessionDep
from app.core.config import get_settings
from app.models import StravaAccount
from app.worker import jobs
from app.worker.queue import enqueue


class StravaEvent(BaseModel):
    object_type: Literal["activity", "athlete"]
    object_id: int
    aspect_type: Literal["create", "update", "delete"]
    owner_id: int
    subscription_id: int
    event_time: int
    updates: dict[str, Any] = {}


def _token() -> str:
    token = get_settings().strava_webhook_verify_token
    return "" if token is None else token.get_secret_value()


def _same(given: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


async def check_token(
    token: Annotated[str, Path(description="STRAVA_WEBHOOK_VERIFY_TOKEN")],
) -> None:
    """404 unless the address ends in STRAVA_WEBHOOK_VERIFY_TOKEN, so a wrong one looks like
    no endpoint at all. A dependency, so it's checked before the request's body."""
    if not _same(token, _token()):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


router = APIRouter(
    prefix="/strava/webhook/{token}",
    tags=["strava-webhook"],
    dependencies=[Depends(check_token)],
)


@router.get("")
async def verify(
    mode: Annotated[str, Query(alias="hub.mode")],
    challenge: Annotated[str, Query(alias="hub.challenge")],
    verify_token: Annotated[str, Query(alias="hub.verify_token")],
) -> dict[str, str]:
    if mode != "subscribe" or not _same(verify_token, _token()):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Verification failed")
    return {"hub.challenge": challenge}


@router.post("", status_code=status.HTTP_200_OK)
async def receive(event: StravaEvent, queue: QueueDep, session: SessionDep) -> dict[str, bool]:
    """Strava doesn't sign events: only one sent to the address with the right token is taken,
    and the worker re-checks each with the Strava API before changing data. Setting
    STRAVA_WEBHOOK_SUBSCRIPTION_ID also drops events that don't name our subscription."""
    expected = get_settings().strava_webhook_subscription_id
    if expected is not None and event.subscription_id != expected:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Unknown subscription")
    # The job's owner, when the athlete is linked here, so it shows among the user's jobs
    # (Integrations, GET /jobs); one indexed lookup. Strava expects a 200 within 2 seconds,
    # so just that, enqueue and return.
    owner = (
        await session.exec(
            select(StravaAccount.user_id).where(StravaAccount.athlete_id == event.owner_id)
        )
    ).first()
    enqueue(
        queue,
        jobs.handle_strava_event,
        event.model_dump(),
        user_id=owner,
        retry=jobs.WEBHOOK_RETRY,
    )
    return {"ok": True}
