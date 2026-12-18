from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from rq.exceptions import NoSuchJobError
from rq.job import Job
from sqlalchemy import delete
from sqlmodel import col, select
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser, QueueDep, SessionDep
from app.api.routes.activities import paged
from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import InvalidTokenError, create_token, decode_token
from app.core.urls import safe_path
from app.models import StravaAccount, StravaActivity, StravaGear
from app.models.strava import ActivityPage, JobAccepted, StravaAccountPublic
from app.services import activities, paging, strava
from app.services import jobs as job_service
from app.services.activities import ActivityFilters
from app.worker import jobs
from app.worker.queue import enqueue_once

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/strava", tags=["strava"])

# Without one of these the account links but every sync fails, so refuse it up front.
ACTIVITY_SCOPES = {"activity:read", "activity:read_all"}


async def _account(session: SessionDep, user: CurrentUser) -> StravaAccount:
    account = (
        await session.exec(select(StravaAccount).where(StravaAccount.user_id == user.id))
    ).first()
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No Strava account linked")
    return account


@router.get("/connect")
async def connect(user: CurrentUser, write: bool = False) -> dict[str, str]:
    """Return the Strava consent URL. `state` is a short-lived signed JWT naming the user.

    `write=true` also asks for `activity:write`, needed to rename activities on Strava.
    Linking again for it only catches up with an incremental sync.
    """
    state = create_token(user.id, "strava_state", timedelta(minutes=10))
    return {"authorization_url": strava.authorization_url(state, write=write)}


# Set by the web GUI before it sends the browser to Strava: the GUI path to return to.
# Without it (API clients) the callback answers with JSON, or STRAVA_POST_CONNECT_REDIRECT.
RETURN_COOKIE = "terminator_after_connect"
RETURN_COOKIE_MAX_AGE_S = 600  # as long as the OAuth state lasts


class LinkError(HTTPException):
    """The callback can't link the account. `code` names it for the GUI's message."""

    def __init__(self, status_code: int, detail: str, code: str) -> None:
        super().__init__(status_code, detail)
        self.code = code


def _gui_return(request: Request) -> str | None:
    # Only a path on this site, never another host (an open redirect).
    return safe_path(request.cookies.get(RETURN_COOKIE), "") or None


def _clear_return_cookie(response: RedirectResponse) -> None:
    # The same flags it was set with: browsers ignore a non-Secure overwrite of a Secure cookie.
    response.delete_cookie(
        RETURN_COOKIE, httponly=True, secure=get_settings().secure_cookies, samesite="lax"
    )


def _with_msg(path: str, code: str) -> str:
    return f"{path}{'&' if '?' in path else '?'}msg={code}"


@router.get("/callback", response_model=None)
async def callback(
    request: Request,
    session: SessionDep,
    queue: QueueDep,
    state: str,
    code: str | None = None,
    scope: str | None = None,
    error: str | None = None,
) -> dict[str, Any] | RedirectResponse:
    """Strava redirects here after consent. Links the athlete and queues a first full sync.

    When the web GUI started the link, the browser goes back to the GUI page it came from,
    with a message saying whether it worked.
    """
    gui_return = _gui_return(request)
    try:
        body = await _link(session, queue, state, code, scope, error)
    except LinkError as exc:
        if gui_return is None:
            raise
        response = RedirectResponse(
            _with_msg(gui_return, exc.code), status_code=status.HTTP_303_SEE_OTHER
        )
        _clear_return_cookie(response)
        return response
    if gui_return is not None:
        msg = "strava_relinked" if body["relinked"] else "strava_linked"
        response = RedirectResponse(
            _with_msg(gui_return, msg), status_code=status.HTTP_303_SEE_OTHER
        )
        _clear_return_cookie(response)
        return response
    redirect = get_settings().strava_post_connect_redirect
    if redirect:
        return RedirectResponse(redirect, status_code=status.HTTP_303_SEE_OTHER)
    return body


async def _link(
    session: SessionDep,
    queue: QueueDep,
    state: str,
    code: str | None,
    scope: str | None,
    error: str | None,
) -> dict[str, Any]:
    if error or not code:
        reason = error or "no code returned"
        denied = error == "access_denied"
        raise LinkError(
            status.HTTP_400_BAD_REQUEST,
            f"Strava authorization failed: {reason}",
            "strava_denied" if denied else "strava_failed",
        )
    try:
        user_id = decode_token(state, "strava_state")
    except InvalidTokenError:
        raise LinkError(
            status.HTTP_400_BAD_REQUEST, "Invalid or expired state", "strava_expired"
        ) from None
    granted = set((scope or "").split(","))
    if not granted & ACTIVITY_SCOPES:
        raise LinkError(
            status.HTTP_400_BAD_REQUEST,
            "Activity access was not granted. Reconnect and leave the activity permission checked.",
            "strava_scope",
        )

    try:
        token, athlete = await run_in_threadpool(strava.exchange_code, code)
    except Exception:
        log.warning("strava.code_exchange_failed", user_id=str(user_id), exc_info=True)
        raise LinkError(
            status.HTTP_502_BAD_GATEWAY, "Could not complete the link with Strava", "strava_failed"
        ) from None

    # Lock the rows we may change before touching activities, so a running sync job
    # either finishes first or sees the change and discards its writes.
    existing = (
        await session.exec(
            select(StravaAccount).where(StravaAccount.athlete_id == athlete.id).with_for_update()
        )
    ).first()
    if existing and existing.user_id != user_id:
        raise LinkError(
            status.HTTP_409_CONFLICT, "Athlete is linked to another user", "strava_taken"
        )
    account = (
        existing
        or (
            await session.exec(
                select(StravaAccount).where(StravaAccount.user_id == user_id).with_for_update()
            )
        ).first()
    )
    if account is None:
        account = StravaAccount(
            user_id=user_id,
            athlete_id=athlete.id,  # type: ignore[arg-type]
            access_token_enc="",
            refresh_token_enc="",
            expires_at=datetime.now(UTC),
        )
    # The same athlete linked again by the same user, after a sync: new consent (such as
    # allowing edits), not new data. Their activities are already here.
    relinked = account.athlete_id == athlete.id and account.last_synced_at is not None
    if not relinked:
        # A different athlete (or a fresh link): drop activities and gear this user kept
        # from any other athlete, and make the queued sync a full backfill.
        await session.exec(
            delete(StravaActivity).where(
                col(StravaActivity.user_id) == user_id,
                col(StravaActivity.athlete_id).is_distinct_from(athlete.id),
            )
        )
        await session.exec(
            delete(StravaGear).where(
                col(StravaGear.user_id) == user_id,
                col(StravaGear.athlete_id) != athlete.id,
            )
        )
        account.last_synced_at = None
        if account.athlete_id != athlete.id:
            account.last_event_at = None  # heard about another athlete
        # Another athlete's place, or the same athlete's first backfill, which starts over.
        account.backfill_before = account.backfill_started_at = None
    account.athlete_id = athlete.id  # type: ignore[assignment]
    account.firstname = athlete.firstname
    account.lastname = athlete.lastname
    account.scope = scope
    strava.apply_tokens(account, token)
    session.add(account)
    await session.commit()

    # A new link always backfills, even if an older sync is still queued for this user.
    # If the athlete changed, that older sync stops itself; if not, both run harmlessly
    # (writes are upserts keyed on strava_id). A relink only catches up, like POST /sync.
    job = enqueue_once(
        queue,
        jobs.strava_sync_key(user_id),
        jobs.sync_strava_activities,
        str(user_id),
        not relinked,
        True,  # the user started it: notify when it's done (if they turned that on)
        user_id=user_id,
        replace=not relinked,
        rate_limit=jobs.strava_sync_limit(),
        retry=jobs.SYNC_RETRY,
    )
    return {
        "linked": True,
        "relinked": relinked,
        "athlete_id": athlete.id,
        "sync_job_id": job.job_id,
    }


@router.get("/account")
async def get_account(session: SessionDep, user: CurrentUser) -> StravaAccountPublic:
    """Your linked Strava account, and when the server last heard from Strava: the last
    completed sync (`last_synced_at`) and, with the webhook (`webhook`), the last event Strava
    sent about you (`last_event_at`). 404 if none is linked."""
    account = await _account(session, user)
    return StravaAccountPublic.model_validate(
        account, update={"webhook": get_settings().strava_webhook_enabled}
    )


@router.delete("/account", status_code=status.HTTP_204_NO_CONTENT)
async def unlink(session: SessionDep, user: CurrentUser) -> None:
    """Revoke access at Strava and forget the tokens. Synced activities are kept.

    If Strava can't be reached the account is kept and this returns 502, so the user
    can retry instead of us silently losing the only token that can revoke the grant.
    """
    await _account(session, user)

    def _revoke() -> bool:
        with sync_session() as sync:
            return strava.revoke_and_unlink(sync, user.id)

    try:
        await run_in_threadpool(_revoke)
    except Exception:
        log.warning("strava.deauthorize_failed", user_id=str(user.id), exc_info=True)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Could not revoke access at Strava; try again"
        ) from None


@router.post("/sync", status_code=status.HTTP_202_ACCEPTED)
async def sync(
    session: SessionDep, user: CurrentUser, queue: QueueDep, full: bool = False
) -> JobAccepted:
    """Queue an activity sync. Incremental by default; `full=true` re-pulls everything, which
    can take hours of Strava's shared rate limit, so it's for superusers only (403 for anyone
    else). A first sync after linking, and one finishing a full sync that stopped partway, are
    full by themselves, for everyone.

    Only one sync per user is queued or running at a time. While one is, this returns that
    job with `already_queued: true` instead of queueing another (even if it isn't `full`).
    The answer's `full` says whether the job returned gets everything, whatever was asked.
    """
    if full and not user.is_superuser:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Requires a superuser")
    account = await _account(session, user)
    job = enqueue_once(
        queue,
        jobs.strava_sync_key(user.id),
        jobs.sync_strava_activities,
        str(user.id),
        full,
        True,  # the user started it: notify when it's done (if they turned that on)
        user_id=user.id,
        rate_limit=jobs.strava_sync_limit(),
        retry=jobs.SYNC_RETRY,
    )
    try:
        found = await run_in_threadpool(Job.fetch, job.job_id, connection=queue.connection)
    except NoSuchJobError:  # another request's, still being queued: not known yet
        gets_all = None
    else:
        gets_all = job_service.sync_full(found, account)
    return JobAccepted(
        job_id=job.job_id, status=job.status, already_queued=not job.created, full=gets_all
    )


@router.get("/activities")
async def list_activities(
    session: SessionDep,
    user: CurrentUser,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    sport_type: str | None = None,
    cursor: Annotated[str | None, Query(max_length=500, description=paging.CURSOR_HELP)] = None,
) -> ActivityPage:
    """Synced Strava activities from the local database. Same data as `GET /activities`."""
    filters = ActivityFilters(sport_types=(sport_type,) if sport_type else ())
    page = await paged(session, user.id, limit, offset, cursor, filters)
    return await activities.with_missing(session, user, page)
