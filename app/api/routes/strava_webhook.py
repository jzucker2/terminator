"""Strava push-subscription endpoints. Only mounted when STRAVA_WEBHOOK_ENABLED=true.

Register the subscription once with `make strava-subscribe` (see docs/strava-webhook.md).
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from app.api.deps import QueueDep
from app.core.config import get_settings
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


router = APIRouter(prefix="/strava/webhook", tags=["strava-webhook"])


@router.get("")
async def verify(
    mode: Annotated[str, Query(alias="hub.mode")],
    challenge: Annotated[str, Query(alias="hub.challenge")],
    verify_token: Annotated[str, Query(alias="hub.verify_token")],
) -> dict[str, str]:
    expected = get_settings().strava_webhook_verify_token
    if mode != "subscribe" or expected is None or verify_token != expected.get_secret_value():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Verification failed")
    return {"hub.challenge": challenge}


@router.post("", status_code=status.HTTP_200_OK)
async def receive(event: StravaEvent, queue: QueueDep) -> dict[str, bool]:
    """Strava doesn't sign events, so the worker re-checks each one with the Strava API
    before changing data. Setting STRAVA_WEBHOOK_SUBSCRIPTION_ID also drops events that
    don't name our subscription."""
    expected = get_settings().strava_webhook_subscription_id
    if expected is not None and event.subscription_id != expected:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Unknown subscription")
    # Strava expects a 200 within 2 seconds, so just enqueue and return.
    enqueue(queue, jobs.handle_strava_event, event.model_dump(), retry=jobs.WEBHOOK_RETRY)
    return {"ok": True}
