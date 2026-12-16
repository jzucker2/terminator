"""Bug reports the phone app sends (app/services/bug_reports.py): what the user wrote, the
report the app made (facts and logs, redacted on the phone), for superusers to read on Admin.
Deleted with the account, or by a superuser; never sent on and never in metrics."""

import datetime as dt
import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Text, UniqueConstraint, func
from sqlmodel import Field, SQLModel

from app.models.base import UUIDPrimaryKey, utcnow

SUMMARY_MAX = 4000
# The whole report (facts and logs) as text. Kept well inside the reverse proxies' 1 MB
# request limit (docs/deploy/reverse-proxy.md), JSON escaping included.
REPORT_MAX = 500_000
APP_VERSION_MAX = 50
CLIENT_ID_MAX = 100  # as for injuries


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
    created_at: dt.datetime = Field(
        default_factory=utcnow,
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={"server_default": func.now()},
    )


class BugReportCreate(SQLModel):
    # What happened and what was expected, as the user wrote it (may be empty).
    summary: str = Field(default="", max_length=SUMMARY_MAX)
    # The report the app made, as plain text: its facts and logs, redacted on the phone.
    report: str = Field(min_length=1, max_length=REPORT_MAX)
    app_version: str | None = Field(default=None, max_length=APP_VERSION_MAX)  # "1.4.0 (12)"
    # Your own id for it, so it's safe to send again: a second send with it gets the first back.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)


class BugReportPublic(SQLModel):
    """A report as its sender gets it back: not the report text they just sent."""

    id: uuid.UUID
    created_at: dt.datetime
    summary: str
    app_version: str | None
    client_id: str | None = None  # the client's id for it, if it sent one


class AdminBugReport(BugReportPublic):
    """A report in Admin's list: who sent it and how long it is, without the text."""

    user_id: uuid.UUID
    email: str
    size: int  # characters in the report


class AdminBugReportDetail(AdminBugReport):
    report: str
