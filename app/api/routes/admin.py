"""Superusers manage accounts, invites, server switches and background jobs."""

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from fastapi.concurrency import run_in_threadpool

from app.api.deps import QueueDep, RedisDep, SessionDep, SuperUser
from app.core import auth_events
from app.core.config import get_settings
from app.models import User
from app.models.bug_report import (
    SIGNATURE_MAX,
    SIGNATURE_PATTERN,
    AdminBugReport,
    AdminBugReportDetail,
    BugReportsDeleted,
)
from app.models.invite import InviteCreate, InviteCreated, InvitePublic
from app.models.job import (
    CleanupResult,
    ClearResult,
    DetailsBackfill,
    JobKindCounts,
    LookupQueued,
    RetryResult,
)
from app.models.server_setting import (
    ApnsCheck,
    ClientFeatures,
    ClientFeaturesUpdate,
    ConditionsSwitches,
    ConditionsSwitchesUpdate,
    DetailsTrickle,
    PushState,
    PushSwitch,
    PushTest,
    SignupsState,
    SignupsUpdate,
    WebhooksSwitch,
)
from app.models.strava import JobAccepted
from app.models.user import AdminUser, AdminUserUpdate
from app.services import (
    apns,
    app_links,
    bug_reports,
    client_config,
    conditions,
    push,
    server_settings,
    users,
    webhooks,
)
from app.services import jobs as job_service
from app.worker import followups
from app.worker.jobs import JOB_KINDS
from app.worker.queue import enqueue_once

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


async def _user(session: SessionDep, user_id: uuid.UUID) -> User:
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    return target


@router.get("/users")
async def list_users(session: SessionDep, admin: SuperUser) -> list[AdminUser]:
    """Every account, oldest first, with its Strava link and activity count."""
    return await users.list_users(session)


@router.patch("/users/{user_id}")
async def update_user(
    user_id: uuid.UUID, body: AdminUserUpdate, session: SessionDep, admin: SuperUser
) -> AdminUser:
    """Activate or deactivate an account. Deactivated accounts can't log in, and their
    current logins stop working; their data is kept. Not your own. Superuser rights aren't
    changed here: only the CLI grants them (`make superuser`)."""
    target = await _user(session, user_id)
    try:
        await users.set_active(session, admin, target, body.is_active)
    except users.AdminError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None
    return next(u for u in await users.list_users(session) if u.id == user_id)


@router.post("/users/{user_id}/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_user(
    user_id: uuid.UUID, request: Request, session: SessionDep, admin: SuperUser
) -> Response:
    """End every login the user has (tokens and web sessions)."""
    await users.log_out_everywhere(session, await _user(session, user_id))
    auth_events.logout_everywhere(request, "admin")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/invites",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"description": "Made before, with this `client_id`: that invite, with its code"},
        409: {
            "description": "Made with this `client_id` over 10 minutes ago: its code isn't "
            "shown again"
        },
    },
)
async def create_invite(
    body: InviteCreate,
    request: Request,
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    admin: SuperUser,
) -> InviteCreated:
    """A one-time sign-up code (for sign-ups by invite). The response is the only time the
    code is shown, with `link`, the code as a link for the phone app (`terminator://signup`)
    for this server's address as this request reached it.

    With `client_id`, the client's own id for it, sending it again is safe: within 10 minutes
    a retry gets the same invite and code back (`200`); later, `409`, since only the code's hash
    is kept (withdraw it on Admin > Invites and make another)."""
    try:
        invite, code, new = await users.create_invite(
            session, redis, admin, body.note, body.expires_in_days, body.client_id
        )
    except users.InviteShownAlready:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "An invite was made with this client_id over 10 minutes ago, and its code isn't "
            "shown again: withdraw it and make another if you need the code.",
        ) from None
    if not new:
        response.status_code = status.HTTP_200_OK
    link = app_links.signup_link(str(request.base_url), code)
    return InviteCreated.model_validate(invite, update={"code": code, "link": link})


@router.get("/invites")
async def list_invites(session: SessionDep, admin: SuperUser) -> list[InvitePublic]:
    """Newest first, used or not."""
    return await users.list_invites(session)


@router.delete("/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_invite(invite_id: uuid.UUID, session: SessionDep, admin: SuperUser) -> None:
    """Withdraw an invite (an unused code stops working)."""
    if not await users.delete_invite(session, invite_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invite not found")


@router.get("/bug-reports")
async def list_bug_reports(
    session: SessionDep,
    admin: SuperUser,
    signature: Annotated[
        str | None, Query(min_length=1, max_length=SIGNATURE_MAX, pattern=SIGNATURE_PATTERN)
    ] = None,
) -> list[AdminBugReport]:
    """Bug reports from the phone app, newest first, without their text: who sent each, when,
    its summary, length, `source` and `signature`. `repeats` is how many stored share its
    signature (the same crash, from any user; 1 without one). With `signature`, only those."""
    return await bug_reports.list_reports(session, signature)


@router.delete("/bug-reports", status_code=status.HTTP_200_OK)
async def delete_bug_reports_of_a_crash(
    session: SessionDep,
    admin: SuperUser,
    signature: Annotated[
        str, Query(min_length=1, max_length=SIGNATURE_MAX, pattern=SIGNATURE_PATTERN)
    ],
) -> BugReportsDeleted:
    """Delete every stored report of the same crash (its `signature`), once it's dealt with.
    Returns how many went (0 if none had it)."""
    return BugReportsDeleted(deleted=await bug_reports.delete_signature(session, signature))


@router.get("/bug-reports/{report_id}")
async def read_bug_report(
    report_id: uuid.UUID, session: SessionDep, admin: SuperUser
) -> AdminBugReportDetail:
    """A bug report with its text."""
    report = await bug_reports.get(session, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bug report not found")
    return report


@router.delete("/bug-reports/{report_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_bug_report(report_id: uuid.UUID, session: SessionDep, admin: SuperUser) -> None:
    """Delete a bug report, once read: reports are kept until a superuser deletes them (or the
    account goes)."""
    if not await bug_reports.delete(session, report_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bug report not found")


@router.get("/conditions")
async def get_conditions_switches(session: SessionDep, admin: SuperUser) -> ConditionsSwitches:
    """Weather (NWS), air quality (AirNow) and Open-Meteo's (both) lookups for everyone. A
    source is `on` when the server set it up (`configured`: NWS_USER_AGENT, AIRNOW_API_KEY,
    OPEN_METEO) and no superuser turned it off (`enabled`, on by default). Users still turn
    each on for themselves."""
    return await conditions.aswitches(session)


@router.patch("/conditions")
async def set_conditions_switches(
    body: ConditionsSwitchesUpdate, session: SessionDep, admin: SuperUser
) -> ConditionsSwitches:
    """Turn weather or air quality lookups off (or back on) for everyone, e.g. while a source
    isn't working. Fields left out stay as they are. Jobs already queued check again when they
    run, so they skip too."""
    return await conditions.set_switches(
        session, admin.id, body.weather, body.air_quality, body.open_meteo
    )


@router.get("/details-trickle")
async def get_details_trickle(session: SessionDep, admin: SuperUser) -> DetailsTrickle:
    """The nightly full details trickle: how many activities a night (0: off)."""
    return DetailsTrickle(per_night=await server_settings.adetails_per_night(session))


@router.patch("/details-trickle")
async def set_details_trickle(
    body: DetailsTrickle, session: SessionDep, admin: SuperUser
) -> DetailsTrickle:
    """Get full details for `per_night` older activities a night (0, the default, turns it
    off), everyone's together, users taking turns, from 3am in the server's TIMEZONE. Turned
    on after 3am, today's starts within a minute. Its jobs keep to the same spacing and
    STRAVA_DETAILS_PER_DAY as any backfill, so that caps what a night can do."""
    await server_settings.write(
        session, admin.id, {server_settings.DETAILS_PER_NIGHT: body.per_night}
    )
    log.info("admin.details_trickle", by=str(admin.id), per_night=body.per_night)
    return body


def _signups_state(mode: users.SignupMode, chosen: bool) -> SignupsState:
    return SignupsState(
        signups=mode, source="admin" if chosen else "setting", setting=get_settings().signups
    )


@router.get("/signups")
async def get_signups(session: SessionDep, admin: SuperUser) -> SignupsState:
    """Who may sign up now, and whether a superuser chose it or it's the SIGNUPS setting."""
    return _signups_state(*await users.signups(session))


@router.patch("/signups")
async def set_signups(body: SignupsUpdate, session: SessionDep, admin: SuperUser) -> SignupsState:
    """Choose who may sign up: `open` (anyone who can reach the site), `invite` (with a code from
    `POST /admin/invites`) or `closed` (superusers add accounts); `null` goes back to the
    SIGNUPS setting. It applies at once, to the web app and `POST /auth/register` alike, without
    a restart, and stays chosen through restarts and deploys."""
    state = _signups_state(*await users.set_signups(session, admin.id, body.signups))
    log.info("admin.signups", by=str(admin.id), signups=state.signups, source=state.source)
    return state


@router.get("/webhooks")
async def get_webhooks_switch(session: SessionDep, admin: SuperUser) -> WebhooksSwitch:
    """Whether outbound webhook deliveries are on for everyone (the default)."""
    return WebhooksSwitch(enabled=await webhooks.aenabled(session))


@router.patch("/webhooks")
async def set_webhooks_switch(
    body: WebhooksSwitch, session: SessionDep, admin: SuperUser
) -> WebhooksSwitch:
    """Turn outbound webhook deliveries off (or back on) for everyone, e.g. while a receiver
    misbehaves. Off, new activities queue none and deliveries already queued (tests too) are
    skipped when they run; they aren't sent later. Users keep their webhooks."""
    return WebhooksSwitch(enabled=await webhooks.set_enabled(session, admin.id, body.enabled))


@router.get("/push")
async def get_push_switch(session: SessionDep, admin: SuperUser) -> PushState:
    """Whether push notifications to the phone app are on for everyone (the default), and
    whether APNs is set up at all."""
    return PushState(enabled=await push.aswitch(session), configured=apns.configured())


@router.patch("/push")
async def set_push_switch(body: PushSwitch, session: SessionDep, admin: SuperUser) -> PushState:
    """Turn push notifications off (or back on) for everyone. Off, new activities queue none
    and those already queued (tests too) are skipped when they run; they aren't sent later.
    Users keep their choices."""
    on = await push.set_switch(session, admin.id, body.enabled)
    return PushState(enabled=on, configured=apns.configured())


@router.get("/client-config")
async def get_client_features(session: SessionDep, admin: SuperUser) -> ClientFeatures:
    """The phone app's features for everyone, as `GET /client-config` gives them."""
    return await client_config.features(session)


@router.patch("/client-config")
async def set_client_features(
    body: ClientFeaturesUpdate, session: SessionDep, admin: SuperUser
) -> ClientFeatures:
    """Turn the phone app's features on or off for everyone; fields left out stay as they are.
    Phones see it the next time they read `GET /client-config` (at launch)."""
    changes = body.model_dump(exclude_unset=True)
    features = await client_config.set_features(session, admin.id, changes)
    log.info("admin.client_config", by=str(admin.id), changes=changes)
    return features


@router.post("/push/check", status_code=status.HTTP_202_ACCEPTED)
async def check_apns(body: ApnsCheck, admin: SuperUser, queue: QueueDep) -> JobAccepted:
    """Check that Apple takes the APNs key, key id, team id and topic, without a phone: a job
    sends to a made-up device token, against production or (`sandbox`) the sandbox. Its result
    (`GET /jobs/{job_id}`) is `accepted`, `auth_failed` (the key refused), `refused` (the
    notification refused, e.g. the topic) or `off`; a failed job means APNs couldn't be
    reached. 503 while APNs isn't set up."""
    if not apns.configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "APNs isn't set up.")
    job = await run_in_threadpool(followups.queue_apns_check, queue, admin.id, body.sandbox)
    log.info("admin.apns_check", by=str(admin.id), sandbox=body.sandbox)
    return JobAccepted(job_id=job.job_id, status=job.status, already_queued=not job.created)


@router.post("/push/test", status_code=status.HTTP_202_ACCEPTED)
async def test_push(
    body: PushTest, session: SessionDep, admin: SuperUser, queue: QueueDep
) -> list[JobAccepted]:
    """Send a test notification (category `terminator.test`) to one device, any user's, or to
    every device that can get one (a push token, an active owner) when `device_id` is left out:
    a job each, as the app's own test (`GET /jobs/{job_id}` gives what Apple said). 404 without
    such a device; 503 while the server can't send notifications.

    With `kind` (`run`, `workout`, `yoga`), a sample of each owner's newest activity of that
    sport instead (as `POST /devices/current/test-push` sends): 404 for one device whose owner
    has none; with every device, one whose owner has none ends `no_activity`."""
    try:
        targets = await push.test_targets(session, body.device_id)
    except push.PushTestError as error:
        if error.reason == "off":
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "This server isn't sending notifications."
            ) from None
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No device with a push token.") from None
    if (
        body.kind is not None
        and body.device_id is not None
        and await push.anewest(session, targets[0].user_id, body.kind) is None
    ):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"Its owner has no {body.kind.value} to send a sample of."
        )
    jobs = await run_in_threadpool(followups.queue_test_pushes, queue, targets, body.kind)
    log.info("admin.push_test", by=str(admin.id), devices=len(jobs))
    return [
        JobAccepted(job_id=j.job_id, status=j.status, already_queued=not j.created) for j in jobs
    ]


@router.get("/jobs")
async def job_kinds(queue: QueueDep, admin: SuperUser) -> list[JobKindCounts]:
    """Every kind of background job, across all users, with how many are waiting (queued,
    waiting for a rate limit slot, or scheduled to be retried), running, failed and finished
    (within JOB_RESULT_TTL_S)."""
    return await run_in_threadpool(job_service.kind_counts, queue)


@router.post("/jobs/cleanup")
async def clean_up_jobs(queue: QueueDep, admin: SuperUser) -> CleanupResult:
    """Check for jobs whose worker died now, rather than at the worker's next maintenance
    (every minute): each is retried if it has retries left, otherwise moved to failed, and its
    claims and rate limit slots are freed."""
    return CleanupResult(abandoned=await run_in_threadpool(job_service.clean_up, queue))


@router.post("/jobs/{kind}/retry-failed")
async def retry_failed_jobs(kind: str, queue: QueueDep, admin: SuperUser) -> RetryResult:
    """Run every failed job of this kind (e.g. `weather`) again. Strava syncs go back through
    the one-sync-per-user rule. Full details jobs go back spaced out, within
    STRAVA_DETAILS_PER_DAY; any without a start time stay failed (`requeued` counts the rest)."""
    if kind not in {k for _, k in JOB_KINDS.values()}:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown kind of job")
    return RetryResult(requeued=await run_in_threadpool(job_service.retry_failed, queue, kind))


@router.post("/jobs/{kind}/clear-failed")
async def clear_failed_jobs(kind: str, queue: QueueDep, admin: SuperUser) -> ClearResult:
    """Delete every failed job of this kind, and its error (failed jobs are otherwise kept a
    year). Any kind `GET /admin/jobs` lists, including an old release's, which can't be
    retried; a kind with no failed jobs clears nothing."""
    cleared = await run_in_threadpool(job_service.clear_failed, queue, kind)
    log.info("admin.jobs_cleared", by=str(admin.id), kind=kind, count=cleared)
    return ClearResult(cleared=cleared)


@router.post("/details/backfill", status_code=status.HTTP_202_ACCEPTED)
async def backfill_details_for_everyone(
    body: DetailsBackfill, queue: QueueDep, admin: SuperUser
) -> LookupQueued:
    """Get full details for the newest `count` activities (at most 100) without them, among
    every linked user's, newest first whoever they belong to. Chooses from what's stored, never
    Strava; the details jobs start 20 seconds apart. One at a time (`already_queued`)."""
    queued = await run_in_threadpool(
        enqueue_once,
        queue,
        followups.backfill_key(None),
        followups.backfill_details,
        None,
        body.count,
    )
    log.info("admin.details_backfill", by=str(admin.id), count=body.count)
    return LookupQueued(
        job_id=queued.job_id, status=queued.status, already_queued=not queued.created
    )


@router.post("/conditions/lookup-missing", status_code=status.HTTP_202_ACCEPTED)
async def lookup_missing_for_everyone(queue: QueueDep, admin: SuperUser) -> LookupQueued:
    """Queue weather and air quality lookups for every user's recent outdoor activities that
    don't have them yet (only users who turned a source on). Never calls Strava."""
    queued = await run_in_threadpool(
        enqueue_once, queue, followups.missing_key(None), followups.lookup_missing, None
    )
    return LookupQueued(
        job_id=queued.job_id, status=queued.status, already_queued=not queued.created
    )
