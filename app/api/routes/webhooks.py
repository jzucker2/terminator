"""Outbound webhooks: your URLs that get a signed POST for each of your new activities."""

import uuid

from fastapi import APIRouter, HTTPException, Response, status
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, QueueDep, SessionDep
from app.models.strava import JobAccepted
from app.models.webhook import WebhookCreate, WebhookCreated, WebhookPublic
from app.services import webhooks
from app.worker import followups

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.get("")
async def list_webhooks(session: SessionDep, user: CurrentUser) -> list[WebhookPublic]:
    """Your webhooks, oldest first, with how each one's last delivery went. Secrets are never
    shown again."""
    return await webhooks.list_webhooks(session, user.id)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Added before, with this `client_id`: that one, with its secret"},
        409: {"description": "Added with this `client_id` over 10 minutes ago: not shown again"},
    },
)
async def create_webhook(
    body: WebhookCreate, session: SessionDep, user: CurrentUser, response: Response
) -> WebhookCreated:
    """Add a webhook: each of your new activities that started within FOLLOWUP_MAX_AGE_DAYS is
    POSTed to `url`, with its weather and air quality. The response is the only time its
    `secret` is shown; use it to check each request's `Terminator-Signature` (see
    https://jzucker2.github.io/terminator/webhooks/).
    400 if the URL isn't https (plain http only to a private address, where the server allows
    those), its host is on a private network, or you already have 10.
    With a `client_id` you added one with already (a retry whose answer was lost), that one is
    returned with 200, and its secret, if it was added in the last 10 minutes; nothing is added,
    whatever the rest says. Later, 409: it exists, and its secret isn't shown again."""
    try:
        row, secret, new = await webhooks.create(
            session, user.id, body.url, body.description, body.client_id
        )
    except webhooks.WebhookError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from None
    except webhooks.SecretShownAlready:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "A webhook was added with this client_id over 10 minutes ago, and its secret isn't "
            "shown again: remove it and add another if you need the secret.",
        ) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    return WebhookCreated.model_validate(row, update={"secret": secret})


@router.delete("/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_webhook(webhook_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> None:
    """Remove a webhook. Deliveries still queued for it are dropped."""
    if not await webhooks.delete(session, user.id, webhook_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Webhook not found")


@router.post("/{webhook_id}/test", status_code=status.HTTP_202_ACCEPTED)
async def test_webhook(
    webhook_id: uuid.UUID, session: SessionDep, user: CurrentUser, queue: QueueDep
) -> JobAccepted:
    """Send a `ping` event, signed like the rest, to check the receiver. Poll the job with
    GET /jobs/{job_id}; the webhook's `last_status` and `last_error` show how it went."""
    if await webhooks.get(session, user.id, webhook_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Webhook not found")
    job = await run_in_threadpool(followups.ping_webhook, queue, webhook_id, user.id)
    return JobAccepted(job_id=job.job_id, status=job.status, already_queued=not job.created)


@router.post("/{webhook_id}/resume")
async def resume_webhook(
    webhook_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> WebhookPublic:
    """Unpause a webhook paused after too many failed deliveries (`paused_at`), and reset
    `failed_deliveries`. New activities go to it again; those that arrived while it was paused
    aren't sent. Try `POST /webhooks/{id}/test` first: tests are sent even while paused."""
    if not await webhooks.resume(session, user.id, webhook_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Webhook not found")
    row = await webhooks.get(session, user.id, webhook_id)
    assert row is not None
    return WebhookPublic.model_validate(row)
