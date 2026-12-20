"""Server-wide switches that superusers change at runtime (Admin page, /admin API), as opposed
to Settings, which come from the environment at startup. One row per key, the value as JSON;
a missing row means the default (see services/server_settings.py). Postgres, not Redis, so a
switch is kept like any other data and every API and worker process sees it.
"""

import uuid
from typing import Any, Literal

from sqlalchemy import Column, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps
from app.models.device import SampleKind


class ServerSetting(Timestamps, table=True):
    __tablename__ = "server_settings"

    key: str = Field(sa_column=Column(String(64), primary_key=True))
    value: Any = Field(sa_column=Column(JSONB, nullable=False))
    # Who last changed it (None once that account is gone).
    updated_by: uuid.UUID | None = Field(
        default=None, sa_column=Column(ForeignKey("users.id", ondelete="SET NULL"))
    )


class SourceSwitch(SQLModel):
    """One lookup source, server-wide."""

    configured: bool  # the server has its setting (NWS_USER_AGENT, AIRNOW_API_KEY, OPEN_METEO)
    enabled: bool  # a superuser's switch (on unless turned off)
    on: bool  # both: lookups happen, for users who turned them on


class ConditionsSwitches(SQLModel):
    """Weather and air quality lookups, server-wide (GET/PATCH /admin/conditions)."""

    weather: SourceSwitch  # NWS
    air_quality: SourceSwitch  # AirNow
    open_meteo: SourceSwitch  # Open-Meteo's weather and air quality


class ConditionsSwitchesUpdate(SQLModel):
    weather: bool | None = None
    air_quality: bool | None = None
    open_meteo: bool | None = None


class DetailsTrickle(SQLModel):
    """The nightly full details trickle (GET/PATCH /admin/details-trickle)."""

    # Activities a night, everyone's together, users taking turns; 0 (the default) is off.
    per_night: int = Field(ge=0, le=1000)


class SignupsState(SQLModel):
    """Who may sign up, server-wide (GET/PATCH /admin/signups)."""

    # What applies now: open (anyone), invite (with a code) or closed (nobody).
    signups: Literal["open", "invite", "closed"]
    # Where it comes from: a superuser's choice (admin), or the SIGNUPS setting (setting).
    source: Literal["admin", "setting"]
    setting: Literal["open", "invite", "closed"]  # SIGNUPS, what `null` goes back to


class SignupsUpdate(SQLModel):
    # A mode, or null to go back to the SIGNUPS setting.
    signups: Literal["open", "invite", "closed"] | None


class WebhooksSwitch(SQLModel):
    """Outbound webhook deliveries, server-wide (GET/PATCH /admin/webhooks)."""

    enabled: bool  # on by default; off: nothing is queued or sent, tests included


class PushSwitch(SQLModel):
    """Push notifications to the phone app, server-wide (GET/PATCH /admin/push)."""

    enabled: bool  # on by default; off: nothing is queued or sent, tests included


class ClientFeatures(SQLModel):
    """The phone app's features, on or off for everyone: defaults it reads at launch, so one
    can be turned off without a release (a phone's own Developer settings can still override
    them). GET /client-config, and superusers' GET/PATCH /admin/client-config."""

    health_sync: bool  # sends Apple Health data
    background_refresh: bool  # refreshes in the background
    notification_actions: bool  # offers actions on notifications (rename, shoes, presets)
    verbose_logging: bool  # logs in detail, for bug reports


class ClientFeaturesUpdate(SQLModel):
    """A change to the phone app's features; fields left out stay as they are."""

    health_sync: bool | None = None
    background_refresh: bool | None = None
    notification_actions: bool | None = None
    verbose_logging: bool | None = None


class ConditionsSource(SourceSwitch):
    """One weather or air quality source, as the phone app sees it: whether it's offered (the
    `on` of Admin's switch) and how far back it reaches."""

    # How old an activity may be for this source's lookups, in days: new outdoor activities are
    # looked up within FOLLOWUP_MAX_AGE_DAYS, and "Look up missing" reaches this far (further
    # with AIRNOW_HISTORY or OPEN_METEO_HISTORY).
    days_back: int


class ClientConditions(SQLModel):
    """Which weather and air quality sources this server offers, by the user's choice that
    turns each on: `weather` (NWS, `look_up_weather`), `air_quality` (AirNow,
    `look_up_air_quality`), `open_meteo` (Open-Meteo's of both, `look_up_open_meteo`). A
    source that isn't `on` does nothing, so its choice can be hidden (`configured` false) or
    said to be off for now (`enabled` false: a superuser turned it off)."""

    weather: ConditionsSource
    air_quality: ConditionsSource
    open_meteo: ConditionsSource


class ClientConfig(SQLModel):
    """What the phone app reads at launch (GET /client-config). New sections and features may
    be added: the app ignores what it doesn't know."""

    features: ClientFeatures
    # Whether this server has its web app (WEB_ENABLED): without it, the web app's pages answer
    # 404, so the phone app hides its "Open on the server" links.
    web_app: bool
    # Which weather and air quality sources it offers, and how far back (since 0.86.0).
    conditions: ClientConditions


class ApnsCheck(SQLModel):
    """A check that Apple takes the APNs key (POST /admin/push/check)."""

    sandbox: bool = False  # the sandbox (development builds) rather than production


class PushTest(SQLModel):
    """A test notification from a superuser (POST /admin/push/test)."""

    # One device, by its id (any user's, with a push token); every such device if left out.
    device_id: uuid.UUID | None = None
    # A sample of its owner's newest activity of this sport (as POST /devices/current/test-push
    # takes it); the plain test if left out.
    kind: SampleKind | None = None


class PushState(PushSwitch):
    configured: bool  # whether APNs is set up (the APNS_* settings); nothing is sent until it is
