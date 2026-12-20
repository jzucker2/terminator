"""Bug reports from the phone app (POST /bug-reports), for superusers to read on Admin.

The app redacts a report before sending it (no emails, tokens or health values); `redact` hides
secrets again here in case one slipped through. Reports are kept until a superuser deletes one,
or the account goes (a foreign key with ON DELETE CASCADE): nothing deletes them on a clock.
Never log a report's text or summary.
"""

import re
import uuid
from collections import Counter
from dataclasses import dataclass

import structlog
from fastapi.concurrency import run_in_threadpool
from redis import Redis
from sqlalchemy.dialects.postgresql import insert
from sqlmodel import col, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import BugReport, User
from app.models.bug_report import (
    SUMMARY_MAX,
    AdminBugReport,
    AdminBugReportDetail,
    BugReportCreate,
    BugReportSource,
)
from app.services import rate_limit

log = structlog.get_logger(__name__)

# Reports a user can have stored at once (until a superuser deletes them).
MAX_STORED = 20
# Reports a user can send a day (a fixed window from the first).
PER_DAY = 10
# The same for the ones the app sends on its own (`crash_report`), counted apart: a crash loop
# can't use up the room for the report the person then wants to write. Nothing is deleted to
# make room; when full, more are refused (409) until a superuser deletes some.
CRASH_MAX_STORED = 20
CRASH_PER_DAY = 10
DAY_S = 86400


@dataclass(frozen=True)
class Limits:
    max_stored: int
    per_day: int
    key: str  # in the daily count's Redis key
    noun: str  # in refusals


def limits(source: BugReportSource) -> Limits:
    """A source's limits (read when used, so tests can change them)."""
    if source == BugReportSource.crash_report:
        return Limits(CRASH_MAX_STORED, CRASH_PER_DAY, "crash", "crash reports")
    return Limits(MAX_STORED, PER_DAY, "user", "bug reports")


# What must never be stored, even if the phone missed it: the server's API keys, login tokens
# (JWTs), bearer headers and APNs device tokens (as the app's own `Redaction` does).
SECRETS = (
    (re.compile(r"tk_[0-9a-f]{12}_[A-Za-z0-9_-]{43}"), "<api key>"),
    (re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), "<token>"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer <token>"),
    (re.compile(r"\b[0-9a-fA-F]{64}\b"), "<push token>"),
)


def redact(text: str) -> str:
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text


def daily_limit(
    user_id: uuid.UUID, source: BugReportSource = BugReportSource.user
) -> rate_limit.Limit:
    of = limits(source)
    return rate_limit.Limit(f"bug-reports:{of.key}:{user_id}", of.per_day, DAY_S)


@dataclass
class BugReportError(Exception):
    """Refused: `rate` (over the source's reports a day; try again in `wait` seconds) or
    `full` (the source's most stored)."""

    kind: str
    wait: int = 0
    source: BugReportSource = BugReportSource.user

    def __str__(self) -> str:
        of = limits(self.source)
        if self.kind == "rate":
            hours = max(1, self.wait // 3600)
            return f"Too many {of.noun} today; try again in {hours} hour(s)."
        return f"You have {of.max_stored} {of.noun} waiting to be read; try again later."


async def _by_client_id(
    session: AsyncSession, user_id: uuid.UUID, client_id: str | None
) -> BugReport | None:
    if client_id is None:
        return None
    query = select(BugReport).where(BugReport.user_id == user_id, BugReport.client_id == client_id)
    return (await session.exec(query)).first()


async def create(
    session: AsyncSession, redis: Redis, user_id: uuid.UUID, new: BugReportCreate
) -> tuple[BugReport, bool]:
    """Store a report: the row, and whether it's new. With a `client_id` the user has stored
    already (a retry whose answer was lost), that report comes back as it is and nothing is
    stored or counted against the limits. Each source (a person's, the app's crash reports)
    has its own limits (`limits`). Raises BugReportError.

    A user's reports are stored one at a time, under a lock on the user (held until the
    transaction ends): a retry sent while the first copy is still being stored waits for it and
    gets it back rather than a refusal, and requests at once can't both find room under
    MAX_STORED."""
    lock = func.pg_advisory_xact_lock(func.hashtext(f"bug-reports:{user_id}"))
    await session.exec(select(lock))
    try:
        result = await _create_locked(session, redis, user_id, new)
    except BaseException:
        await session.rollback()
        raise
    await session.commit()  # lets go of the lock (nothing to write if it found one)
    return result


async def _create_locked(
    session: AsyncSession, redis: Redis, user_id: uuid.UUID, new: BugReportCreate
) -> tuple[BugReport, bool]:
    if found := await _by_client_id(session, user_id, new.client_id):
        return found, False
    source = new.source
    daily = [daily_limit(user_id, source)]
    if wait := await run_in_threadpool(rate_limit.hit, redis, daily):
        if found := await _by_client_id(session, user_id, new.client_id):
            return found, False
        raise BugReportError("rate", wait, source)
    count = (
        await session.exec(
            select(func.count()).where(
                col(BugReport.user_id) == user_id, col(BugReport.source) == source.value
            )
        )
    ).one()
    if count >= limits(source).max_stored:
        await run_in_threadpool(rate_limit.refund, redis, daily)
        # A copy sent at the same moment may be what's counted: a retry gets it back.
        if found := await _by_client_id(session, user_id, new.client_id):
            return found, False
        raise BugReportError("full", source=source)
    values = {
        "id": uuid.uuid4(),
        "user_id": user_id,
        # Redacting can lengthen it ("Bearer x" becomes "Bearer <token>"): cut it to fit again.
        "summary": redact(new.summary.strip())[:SUMMARY_MAX],
        "report": redact(new.report),
        "app_version": (new.app_version or "").strip() or None,
        "client_id": new.client_id,
        "source": source.value,
        "signature": new.signature,
    }
    # Two copies of one request at once: the unique (user_id, client_id) lets one in, and the
    # other finds it.
    insert_row = (
        insert(BugReport)
        .values(**values)
        .on_conflict_do_nothing(constraint="uq_bug_reports_client")
        .returning(col(BugReport.id))
    )
    inserted = (await session.exec(insert_row)).first()
    await session.commit()
    if inserted is None:
        await run_in_threadpool(rate_limit.refund, redis, daily)
        found = await _by_client_id(session, user_id, new.client_id)
        assert found is not None  # only a client id can clash
        return found, False
    report = await session.get(BugReport, inserted[0])
    assert report is not None
    log.info(
        "bug_report.received", report_id=str(report.id), size=len(report.report), source=source
    )
    return report, True


def _admin(report: BugReport, email: str, repeats: int = 1) -> AdminBugReport:
    return AdminBugReport.model_validate(
        report, update={"email": email, "size": len(report.report), "repeats": repeats}
    )


async def _repeats(session: AsyncSession, signature: str | None) -> int:
    if signature is None:
        return 1
    query = select(func.count()).where(col(BugReport.signature) == signature)
    return (await session.exec(query)).one()


async def list_reports(session: AsyncSession, signature: str | None = None) -> list[AdminBugReport]:
    """Every stored report, newest first, without its text (Admin), or only those with
    `signature` (the same crash). Each says how many stored share its signature (`repeats`),
    from every user: the same crash on many phones is one too."""
    query = (
        select(  # type: ignore[call-overload]
            col(BugReport.id),
            col(BugReport.created_at),
            col(BugReport.summary),
            col(BugReport.app_version),
            col(BugReport.client_id),
            col(BugReport.source),
            col(BugReport.signature),
            col(BugReport.user_id),
            col(User.email),
            func.length(col(BugReport.report)),
        )
        .join(User, col(User.id) == col(BugReport.user_id))
        .order_by(col(BugReport.created_at).desc())
    )
    if signature is not None:
        query = query.where(col(BugReport.signature) == signature)
    rows = list(await session.exec(query))
    # A small table (at most 40 a user): counted here rather than in SQL.
    counts = Counter(row[6] for row in rows if row[6] is not None)
    return [
        AdminBugReport(
            id=id_,
            created_at=created_at,
            summary=summary,
            app_version=app_version,
            client_id=client_id,
            source=source,
            signature=sig,
            user_id=user_id,
            email=email,
            size=size,
            repeats=counts[sig] if sig is not None else 1,
        )
        for (
            id_,
            created_at,
            summary,
            app_version,
            client_id,
            source,
            sig,
            user_id,
            email,
            size,
        ) in rows
    ]


async def get(session: AsyncSession, report_id: uuid.UUID) -> AdminBugReportDetail | None:
    """A report with its text (Admin), or None."""
    row = (
        await session.exec(
            select(BugReport, col(User.email))
            .join(User, col(User.id) == col(BugReport.user_id))
            .where(col(BugReport.id) == report_id)
        )
    ).first()
    if row is None:
        return None
    report, email = row
    repeats = await _repeats(session, report.signature)
    return AdminBugReportDetail(**_admin(report, email, repeats).model_dump(), report=report.report)


async def delete(session: AsyncSession, report_id: uuid.UUID) -> bool:
    """Delete a report (a superuser, once read). False if there was none."""
    report = await session.get(BugReport, report_id)
    if report is None:
        return False
    await session.delete(report)
    await session.commit()
    return True


async def delete_signature(session: AsyncSession, signature: str) -> int:
    """Delete every stored report of the same crash (a superuser, once dealt with). Returns how
    many went."""
    reports = await session.exec(select(BugReport).where(col(BugReport.signature) == signature))
    gone = 0
    for report in reports:
        await session.delete(report)
        gone += 1
    await session.commit()
    return gone


async def stored_count(session: AsyncSession) -> int:
    """Reports stored, for /metrics (a small table: at most MAX_STORED and CRASH_MAX_STORED a
    user)."""
    return (await session.exec(select(func.count()).select_from(BugReport))).one()
