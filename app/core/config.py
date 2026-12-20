import re
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from stravalib.protocol import Scope

# What STRAVA_WEBHOOK_VERIFY_TOKEN may be: it's a part of a URL path.
WEBHOOK_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,}")


class Settings(BaseSettings):
    """App settings, read from environment variables (and `.env` in local dev)."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # The log format, and whether this is a development server. local: coloured,
    # human-readable lines. production: one JSON object per line, for log collectors.
    # development: as production, for a server running unreleased changes beside it: the web
    # GUI says so on every page, and every response asks search engines not to index it
    # (X-Robots-Tag). test: for the test suite.
    environment: Literal["local", "test", "development", "production"] = "local"
    # The app's name, in the API docs' title and the web GUI.
    project_name: str = "terminator"
    # Where the JSON API is mounted. Clients and the Strava callback URL rely on /api/v1.
    api_v1_prefix: str = "/api/v1"
    # Log level for the API and the worker: DEBUG, INFO, WARNING or ERROR.
    log_level: str = "INFO"
    # Browser origins allowed to call the API from another site (CORS); none by default.
    cors_origins: list[str] = []
    # IANA zone (e.g. America/New_York) for query datetimes given without an offset.
    # Storage and responses stay UTC.
    timezone: ZoneInfo = ZoneInfo("UTC")

    # Auth
    # Signs login tokens and the GUI's cookies. Changing it logs everyone out.
    secret_key: SecretStr
    # How login tokens are signed.
    jwt_algorithm: str = "HS256"
    # How long an access token lasts. Keep it short in production.
    access_token_expire_minutes: int = 30
    # How long a refresh token (and the web GUI's login) lasts.
    refresh_token_expire_days: int = 14
    # Fernet key used to encrypt third-party OAuth tokens at rest.
    token_encryption_key: SecretStr

    # Infrastructure
    # Postgres, as a SQLAlchemy URL with the psycopg driver (the API and the worker share it).
    database_url: str = "postgresql+psycopg://app:app@db:5432/app"
    # Redis, for the job queue, rate limits, claims and the counts behind /metrics.
    redis_url: str = "redis://redis:6379/0"
    # The RQ queue that jobs go on and the worker takes them from.
    queue_name: str = "default"
    # How long RQ keeps finished jobs (RQ's default is 500 s). GET /jobs only sees retained jobs.
    # Every listing of jobs scans all of them, and full details jobs add up to
    # STRAVA_DETAILS_PER_DAY a day (about 2,100 kept at the default): lower it if that's slow.
    job_result_ttl_s: int = 7 * 24 * 3600
    # Strava syncs (link backfills and POST /strava/sync) queued to run or running at once,
    # across all users. Strava's rate limit is shared by the whole app; more syncs wait in
    # turn with status "rate_limited". Webhook events aren't limited.
    strava_sync_concurrency: int = Field(default=1, ge=1)

    # Accounts
    # Who may create an account (GUI, phone app and POST /auth/register), until a superuser
    # chooses on Admin > Sign-ups (or `python -m app.cli signups`), which then wins, with no
    # restart. open: anyone. invite: only with a one-time code from a superuser (Admin page,
    # or POST /admin/invites). closed: no one; superusers or `python -m app.cli create-user`
    # add accounts.
    signups: Literal["open", "invite", "closed"] = "open"
    # Failed logins allowed per email address, and per client IP, in each window, before
    # logins are refused with 429 until the window ends.
    login_max_failures_per_email: int = Field(default=10, ge=1)
    login_max_failures_per_ip: int = Field(default=50, ge=1)
    login_window_s: int = Field(default=15 * 60, ge=1)
    # Sign-ups allowed per client IP each hour, before they're refused with 429.
    signups_per_ip_per_hour: int = Field(default=20, ge=1)

    # Web GUI
    # The web GUI at / (login, activities, totals, gear, account, settings). The JSON API
    # works either way. Its login cookie lasts refresh_token_expire_days.
    web_enabled: bool = True
    # Mark the GUI's cookies Secure, so browsers send them only over HTTPS. Turn on once the
    # site is served over HTTPS; leave off for plain http:// (then anyone on the network
    # path can read the login cookie).
    secure_cookies: bool = False
    # Where "Report a bug" in the GUI opens a new issue (a GitHub repository URL).
    repo_url: str = "https://github.com/jzucker2/terminator"
    # The docs site the GUI links to (its footer, Settings), with pages at <url><page>/.
    docs_url: str = "https://jzucker2.github.io/terminator/"
    # How users reach whoever runs this server about their data (an email address or a URL),
    # shown on the privacy page (/privacy). Strava's API Policy asks for a privacy policy.
    privacy_contact: str | None = None
    # Set at image build time (see Dockerfile); shown on the GUI's settings page.
    build_sha: str | None = None
    build_date: str | None = None

    # Metrics
    # Prometheus metrics at GET /metrics (API only; the worker and migrations never load
    # them). Scrapes need an API key with the metrics scope: `make api-key`.
    metrics_enabled: bool = True

    # Strava
    # Your Strava API app's id and secret (https://www.strava.com/settings/api).
    strava_client_id: int
    strava_client_secret: SecretStr
    # Where Strava sends the browser back after linking: this server's
    # /api/v1/strava/callback. Its host must be the app's Authorization Callback Domain.
    strava_redirect_uri: str = "http://localhost:8847/api/v1/strava/callback"
    # What linking asks Strava for. activity:write is asked for only when a user first edits.
    strava_scopes: list[Scope] = ["read", "activity:read_all"]
    # Where to send the browser after the OAuth callback. If unset, the callback returns JSON.
    strava_post_connect_redirect: str | None = None

    # Follow-ups
    # Weather at the start of new outdoor activities, from the National Weather Service
    # (api.weather.gov), for users who turn it on in Settings (their start locations go there;
    # US only). Off until set: there's no key, but every request must name the app and a
    # contact, e.g. "(terminator, you@example.com)".
    nws_user_agent: str | None = None
    # Air quality at the start of new outdoor activities, from the EPA's AirNow, for users who
    # turn it on in Settings (US only). Off until set: a free key from docs.airnowapi.org.
    airnow_api_key: SecretStr | None = None

    # Weather and air quality from Open-Meteo too (worldwide, from weather and CAMS models),
    # stored and shown beside NWS's and AirNow's, for users who also tick its own checkbox in
    # Settings. Off until set: it's one more service activities' start locations go to. No key
    # needed: its free API is for non-commercial use (no ads or subscriptions).
    open_meteo: bool = False
    # A key for Open-Meteo's paid API (commercial use): requests then go to its customer
    # servers. It travels in the request URL, like AirNow's.
    open_meteo_api_key: SecretStr | None = None

    @field_validator("nws_user_agent", "airnow_api_key", "open_meteo_api_key", mode="before")
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # `AIRNOW_API_KEY=` in .env would otherwise turn the source on with an empty key.
        return None if isinstance(value, str) and not value.strip() else value

    # Only activities that started this recently get follow-ups (NWS keeps about a week of
    # observations); older ones, such as a full sync's history, are skipped.
    followup_max_age_days: int = Field(default=3, ge=1, le=6)
    # "Look up missing" also looks up air quality for older activities, up to AIRNOW_HISTORY_DAYS
    # back (AirNow keeps years of daily readings; weather stays within FOLLOWUP_MAX_AGE_DAYS,
    # as NWS keeps about a week). Off by default: each older activity is one AirNow request on
    # the server's one key, so a user with a year of runs could spend hundreds. Only "Look up
    # missing" uses it (a user's own, or Admin's for everyone): a sync's history never does.
    airnow_history: bool = False
    # How far back AIRNOW_HISTORY reaches, in days (365: a year).
    airnow_history_days: int = Field(default=365, ge=7, le=3650)
    # At most this many older activities' lookups are queued each hour (UTC), for everyone
    # together; the rest wait for "Look up missing" to be pressed again. AirNow allows about
    # 500 requests an hour per key, and new activities' lookups need some of it.
    airnow_history_per_hour: int = Field(default=200, ge=1, le=450)
    # "Look up missing" also looks up Open-Meteo's weather and air quality for older
    # activities, up to OPEN_METEO_HISTORY_DAYS back (its weather goes back to 1940, its air
    # quality to 2023). Off by default, like AIRNOW_HISTORY: each is one request, and its free
    # API allows 10,000 a day and 5,000 an hour for the whole server.
    open_meteo_history: bool = False
    # How far back OPEN_METEO_HISTORY reaches, in days (365: a year).
    open_meteo_history_days: int = Field(default=365, ge=7, le=30000)
    # At most this many older activities' Open-Meteo lookups (weather and air quality each
    # count) are queued each hour (UTC), for everyone together; the rest wait for a later
    # press. 400 an hour all day is 9,600, under its free API's 10,000 a day.
    open_meteo_history_per_hour: int = Field(default=200, ge=1, le=400)
    # Full details fetched in the background for older activities (backfills, the API's
    # details-job, retried details jobs), at most this many a day (UTC, like Strava's daily
    # limit of about 1,000 reads for the whole app), so syncs keep most of it. New activities'
    # details don't count.
    strava_details_per_day: int = Field(default=300, ge=1, le=100_000)
    # Those details jobs ask Strava only while its own count of today's reads (from its
    # answers' headers, whoever made the call) is more than this many short of its daily
    # limit; otherwise they move to a start time after midnight UTC. Keeps that many reads a
    # day for syncs, renames and everything else, whatever our own count missed. Keep it well
    # below Strava's daily read limit (about 1,000): at or above it, none of them ever runs.
    strava_details_read_margin: int = Field(default=150, ge=0, le=100_000)
    # The nightly trickle may take at most this percentage of a day's STRAVA_DETAILS_PER_DAY
    # (67: 201 of 300); the rest is kept for people's own backfills and details requests.
    strava_details_trickle_percent: int = Field(default=67, ge=0, le=100)
    # Outbound webhooks (users' own URLs for their new activities) may go to private addresses:
    # localhost, 10.x, 192.168.x, 100.64.x (Tailscale), the Compose services. Off, so a user
    # can't use one to reach the server's own network. Turn on only if every user is trusted.
    webhooks_allow_private: bool = False

    # Push notifications
    # Notifications to the phone app through Apple's push service (APNs), from a key made in
    # your Apple developer account (Certificates, Identifiers & Profiles > Keys, with Apple
    # Push Notifications service on). Nothing is sent until all four are set. This one is the
    # key itself: the .p8 file's contents, its line breaks as they are or written as \n.
    apns_key: SecretStr | None = None
    # The key's id: 10 letters and digits, shown beside the key.
    apns_key_id: str | None = None
    # Your Apple developer team id: 10 letters and digits (Membership details).
    apns_team_id: str | None = None
    # The phone app's bundle id, e.g. com.example.terminator: what APNs calls the topic.
    apns_topic: str | None = None

    @field_validator("apns_key", "apns_key_id", "apns_team_id", "apns_topic", mode="before")
    @classmethod
    def _blank_apns_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def push_configured(self) -> bool:
        """Whether every APNs setting is set, so notifications can be sent."""
        return all((self.apns_key, self.apns_key_id, self.apns_team_id, self.apns_topic))

    # Strava webhook
    # Take Strava's push events (a webhook subscription). Off by default; polling via
    # /strava/sync works without it.
    strava_webhook_enabled: bool = False
    # A random string, needed when the webhook is on: the last part of its address (so only
    # Strava, which has the address, can send events), and what Strava echoes back when the
    # subscription is created. At least 16 letters, digits, - or _.
    strava_webhook_verify_token: SecretStr | None = None
    # Printed by `make strava-subscribe`. When set, events for other subscriptions are refused.
    strava_webhook_subscription_id: int | None = None
    # Every sync marks the activities Strava no longer lists among those it covered (a full
    # sync, any; an incremental one, those in its window), and a job then asks Strava about each
    # (one call each) and deletes those it confirms are gone (deleted on Strava), with anything
    # tied to them (local names, weather). Off by default.
    # Without the webhook, Strava's API Policy needs it (with STRAVA_NIGHTLY_SYNCS).
    strava_forget_unlisted: bool = False
    # When Strava refuses a sync as if our access was revoked, ask Strava, and if it confirms,
    # unlink the account and delete what came from Strava, as Unlink does. Off by default.
    # Without the webhook, Strava's API Policy needs it.
    strava_unlink_if_revoked: bool = False
    # While the webhook is off: a full sync of every linked account each night (after 2am in
    # TIMEZONE), which is how activities deleted on Strava, and access revoked from Strava's
    # side, are noticed in the time Strava's API Policy allows. Off by default: each one costs
    # Strava requests from the quota every user shares. Ignored while the webhook is on.
    strava_nightly_syncs: bool = False

    @field_validator("strava_webhook_verify_token", mode="before")
    @classmethod
    def _blank_token_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def nightly_syncs_run(self) -> bool:
        """Whether the nightly full syncs run: turned on, and the Strava webhook off (with it on
        they're not needed, so STRAVA_NIGHTLY_SYNCS is ignored)."""
        return self.strava_nightly_syncs and not self.strava_webhook_enabled

    @model_validator(mode="after")
    def _webhook_needs_token(self) -> "Settings":
        if self.strava_webhook_enabled:
            token = self.strava_webhook_verify_token
            if token is None or not WEBHOOK_TOKEN.fullmatch(token.get_secret_value()):
                raise ValueError(
                    "STRAVA_WEBHOOK_ENABLED needs STRAVA_WEBHOOK_VERIFY_TOKEN: at least 16 "
                    "letters, digits, - or _ (e.g. `openssl rand -hex 16`)"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
