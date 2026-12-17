"""Outbound webhooks: URLs a user sets, which get a signed POST for each of their new
activities (app/services/webhooks.py)."""

import uuid
from datetime import datetime

from sqlalchemy import Column, DateTime, ForeignKey, Integer, UniqueConstraint
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey

URL_MAX = 2000
CLIENT_ID_MAX = 100  # a client's own id for a webhook it adds (`client_id`), so a retry finds it


class Webhook(UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "webhooks"
    __table_args__ = (UniqueConstraint("user_id", "client_id", name="uq_webhooks_client"),)

    user_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    )
    url: str = Field(max_length=URL_MAX)
    description: str | None = Field(default=None, max_length=100)
    # Signs every request (HMAC-SHA256). Fernet-encrypted: it's needed again to sign, so it
    # can't be a hash. Shown to the user once, when the webhook is created.
    secret_enc: str
    # The last delivery attempt (retries included), for the user to see what's happening.
    last_attempt_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    last_status: int | None = None  # the HTTP status it answered; None: no answer
    last_error: str | None = Field(default=None, max_length=300)  # None if it succeeded
    last_success_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # Deliveries in a row that failed every attempt (retries included); a success resets it.
    # At services.webhooks.PAUSE_AFTER the webhook is paused: nothing more is queued or sent to
    # it until its owner resumes it.
    failed_deliveries: int = Field(
        default=0, sa_column=Column(Integer, nullable=False, server_default="0")
    )
    paused_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # The id a client gave it when adding it (POST /webhooks' `client_id`), so a retry of that
    # request finds it rather than adding another.
    client_id: str | None = Field(default=None, max_length=CLIENT_ID_MAX)


class WebhookCreate(SQLModel):
    # https (http only to a private address, where the server allows those)
    url: str = Field(min_length=1, max_length=URL_MAX)
    description: str | None = Field(default=None, max_length=100)
    # Your own id for this webhook, so sending the request again (its answer lost) gets the
    # same one back, with its secret for 10 minutes, rather than a second webhook.
    client_id: str | None = Field(default=None, min_length=1, max_length=CLIENT_ID_MAX)


class WebhookPublic(SQLModel):
    id: uuid.UUID
    url: str
    description: str | None
    created_at: datetime
    last_attempt_at: datetime | None
    last_status: int | None
    last_error: str | None
    last_success_at: datetime | None
    failed_deliveries: int  # in a row, each after all its retries
    paused_at: datetime | None  # set: paused after too many failed deliveries; resume it
    client_id: str | None = None  # as it was added with, if it was


class WebhookCreated(WebhookPublic):
    secret: str  # shown only in this response; store it now to check signatures
