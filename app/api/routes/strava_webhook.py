"""Strava push-subscription endpoints. Only mounted when STRAVA_WEBHOOK_ENABLED=true.

Register the subscription once with `make strava-subscribe` (see README).
"""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status

from app.api.deps import QueueDep
from app.core.config import get_settings
from app.worker import jobs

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
async def receive(event: dict[str, Any], queue: QueueDep) -> dict[str, bool]:
    # Strava expects a 200 within 2 seconds, so just enqueue and return.
    queue.enqueue(jobs.handle_strava_event, event)
    return {"ok": True}
