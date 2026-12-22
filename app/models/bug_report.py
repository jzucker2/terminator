"""Bug reports the phone app sends (app/services/bug_reports.py): what the user wrote, the
report the app made (facts and logs, redacted on the phone), for superusers to read on Admin.
Deleted with the account, or by a superuser; never sent on and never in metrics."""

import datetime as dt
import re
import uuid
from enum import StrEnum

from pydantic import field_validator
from sqlalchemy import Column, DateTime, ForeignKey, Text, UniqueConstraint, func
from sqlmodel import Field, SQLModel

from app.models.base import UUIDPrimaryKey, utcnow

SUMMARY_MAX = 4000
# The whole report (facts and logs) as text, at most this many bytes in UTF-8. JSON escaping
# can at most double plain text (quotes, backslashes, slashes, newlines), so a request stays
# inside the reverse proxies' 1 MB limit (docs/deploy/reverse-proxy.md).
REPORT_MAX_BYTES = 400_000
APP_VERSION_MAX = 50
CLIENT_ID_MAX = 100  # as for injuries
# A crash's signature (a digest of where it happened, from the app): short, and only characters
# safe in a URL, since Admin links to its group by it.
SIGNATURE_MAX = 100
SIGNATURE_PATTERN = r"^[A-Za-z0-9._:-]+$"


class BugReportSource(StrEnum):
    """Who wrote a report: a person (`user`), or the app on its own, from a crash or hang iOS
    reported (`crash_report`, only when the user turned on "Send crash reports"). Each has its
    own limits (services/bug_reports.py)."""

    user = "user"
    crash_report = "crash_report"


class BugReport(UUIDPrimaryKey, table=True):
    __tablename__ = "bug_reports"
    # A report sent again with the same client id is the same one (a retry).
    __table_args__ = (UniqueConstraint("user_id", "client_id", name="uq_bug_reports_client"),)

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    summary: str = Field(default="", max_length=SUMMARY_MAX)  # what happened, in their words
    report: str = Field(sa_column=Column(Text, nullable=False))  # the app's report, as text
    app_version: str | None = Field(default=None, max_length=APP_VERSION_MAX)
    # The id the app gave it (POST /bug-reports' `client_id`), so a retry finds it.
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)
    source: str = Field(default=BugReportSource.user.value, max_length=20)  # BugReportSource
    # Which crash it is (POST /bug-reports' `signature`), so Admin can show repeats as one.
    signature: str | None = Field(default=None, max_length=SIGNATURE_MAX)
    created_at: dt.datetime = Field(
        default_factory=utcnow,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )


class BugReportCreate(SQLModel):
    # What happened and what was expected, as the user wrote it (may be empty).
    summary: str = Field(default="", max_length=SUMMARY_MAX)
    # The report the app made, as plain text: its facts and logs, redacted on the phone. At
    # most 400,000 bytes in UTF-8.
    report: str = Field(min_length=1, max_length=REPORT_MAX_BYTES)
    app_version: str | None = Field(default=None, max_length=APP_VERSION_MAX)  # "1.4.0 (12)"
    # Your own id for it, so it's safe to send again: a second send with it gets the first back.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)
    # Who wrote it: `user` (a person, the default) or `crash_report` (the app on its own, from a
    # crash or hang iOS reported). Each has its own limits.
    source: BugReportSource = BugReportSource.user
    # Which crash it is, for a crash report: a short digest of where it happened (the crashing
    # thread's top frames), the same each time that crash happens, so Admin shows repeats as
    # one with a count. Up to 100 letters, digits and `._:-`.
    signature: str | None = Field(default=None, min_length=1, max_length=SIGNATURE_MAX)

    @field_validator("summary", "report", "app_version", mode="before")
    @classmethod
    def _without_nul(cls, text: object) -> object:
        """Postgres can't store a NUL, and one in a log mustn't lose the report."""
        return text.replace("\0", "") if isinstance(text, str) else text

    @field_validator("signature")
    @classmethod
    def _url_safe(cls, signature: str | None) -> str | None:
        if signature is not None and not re.fullmatch(SIGNATURE_PATTERN, signature):
            raise ValueError("A signature is letters, digits and ._:- only.")
        return signature

    @field_validator("report")
    @classmethod
    def _fits(cls, report: str) -> str:
        # Characters can take up to 4 bytes each: what the proxies count is bytes.
        if len(report.encode()) > REPORT_MAX_BYTES:
            raise ValueError(f"A report can be at most {REPORT_MAX_BYTES:,} bytes (UTF-8).")
        return report


class BugReportPublic(SQLModel):
    """A report as its sender gets it back: not the report text they just sent."""

    id: uuid.UUID
    created_at: dt.datetime
    summary: str
    app_version: str | None
    client_id: str | None = None  # the client's id for it, if it sent one
    source: BugReportSource = BugReportSource.user
    signature: str | None = None  # which crash it is, if the app said


class AdminBugReport(BugReportPublic):
    """A report in Admin's list: who sent it and how long it is, without the text."""

    user_id: uuid.UUID
    email: str
    size: int  # characters in the report
    # Stored reports with the same signature, this one included (1 without a signature).
    repeats: int = 1


class AdminBugReportDetail(AdminBugReport):
    report: str


class BugReportsDeleted(SQLModel):
    deleted: int  # how many reports went
