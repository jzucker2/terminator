"""Bug reports from the phone app, kept for superusers to read (Admin)."""

from fastapi import APIRouter, HTTPException, Request, Response, status

from app.api.deps import CurrentUser, RedisDep, SessionDep
from app.core import bug_report_events
from app.models.bug_report import BugReportCreate, BugReportPublic
from app.services import bug_reports

router = APIRouter(prefix="/bug-reports", tags=["bug reports"])


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Sent before, with this `client_id`: that one, unchanged"}},
)
async def send_bug_report(
    body: BugReportCreate,
    request: Request,
    response: Response,
    session: SessionDep,
    redis: RedisDep,
    user: CurrentUser,
) -> BugReportPublic:
    """Send a bug report for this server's superusers to read: `summary` (what happened, in
    the user's words, up to 4000 characters), `report` (the app's report as plain text, facts
    and logs, redacted on the phone; up to 400,000 bytes in UTF-8) and `app_version`. Secrets
    that slipped through (API keys, login and push tokens) are hidden again before it's stored.

    It's kept until a superuser deletes it, or the account is deleted. At most 10 a day (429,
    with `Retry-After`) and 20 stored at once (409).

    `source` says who wrote it: `user` (a person, the default) or `crash_report` (the app on
    its own, from a crash or hang iOS reported, when the user turned on "Send crash reports").
    Crash reports have limits of their own (10 a day, 20 stored), so they never use up the
    room for a report a person writes.

    `client_id` (optional, up to 100 characters) makes it safe to send again: give each report
    its own, and send the same one on a retry. If you sent one with it already, that one is
    returned with 200 and nothing is stored, whatever the rest says."""
    try:
        report, new = await bug_reports.create(session, redis, user.id, body)
    except bug_reports.BugReportError as error:
        result = "rate_limited" if error.kind == "rate" else "full"
        bug_report_events.received(request, body.source, result)
        if error.kind == "rate":
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                str(error),
                headers={"Retry-After": str(error.wait)},
            ) from None
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from None
    bug_report_events.received(request, body.source, "stored" if new else "duplicate")
    if not new:
        response.status_code = status.HTTP_200_OK
    return BugReportPublic.model_validate(report)
