"""The web GUI: server-rendered pages (Jinja2) with HTMX for partial updates.

Pages read the same services as the JSON API; nothing here calls Strava except linking,
unlinking and queueing syncs, which go through the same helpers the API uses.

Every POST checks the CSRF token (see `session.py`) and answers with a redirect
("post/redirect/get"), carrying a `msg` code that the next page shows from MESSAGES. Codes,
never free text, so a link can't make the page say something we didn't write.
"""

import functools
import hashlib
import platform
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from enum import StrEnum
from itertools import zip_longest
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit

import structlog
from fastapi import APIRouter, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from jinja2.runtime import Context
from markupsafe import Markup
from pydantic import BaseModel, Field, ValidationError
from rq import Queue
from rq.exceptions import NoSuchJobError
from rq.job import Job
from sqlmodel import select
from starlette.concurrency import run_in_threadpool

from app.api.deps import QueueDep, RedisDep, SessionDep, client_ip
from app.api.routes.auth import check_login
from app.api.routes.strava import RETURN_COOKIE, RETURN_COOKIE_MAX_AGE_S
from app.core import auth_events
from app.core import time as server_time
from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import create_token
from app.core.version import get_version
from app.models import Device, StravaAccount, StravaActivity, User
from app.models import apple_health as health_model
from app.models import injury as injury_model
from app.models import routine as routine_model
from app.models import workout as workout_model
from app.models.api_key import SUPERUSER_SCOPES, ApiKeyScope
from app.models.apple_health import MeasurementCreate, MeasurementGoal, MeasurementKind
from app.models.bug_report import SIGNATURE_MAX, SIGNATURE_PATTERN
from app.models.device import SampleKind
from app.models.exercise import (
    DESCRIPTION_MAX,
    HOLD_MAX_S,
    LINE_MAX,
    Equipment,
    ExerciseCategory,
    ExerciseCreate,
    ExerciseKind,
    ExerciseLevel,
    ExercisePublic,
    ExerciseSource,
    ExerciseUpdate,
    Muscle,
)
from app.models.exercise import NAME_MAX as EXERCISE_NAME_MAX
from app.models.home import HomeWeek
from app.models.injury import (
    CheckInCreate,
    Feeling,
    Injury,
    InjuryCreate,
    InjuryUpdate,
    Side,
)
from app.models.rotation import RotationRules
from app.models.routine import (
    RoutineCreate,
    RoutineEntryIn,
    RoutinePublic,
    RoutineSource,
    RoutineUpdate,
)
from app.models.server_setting import SourceSwitch
from app.models.strava import (
    WORKOUT_TYPES,
    ActivitySums,
    GearBulkUpdate,
    GearKind,
    GearUpdate,
    Period,
    garmin_attribution,
    is_generic_name,
)
from app.models.user import (
    STEP_GOAL_MAX,
    STRETCH_WINDOW_MAX_H,
    TIME_ZONE_MAX,
    ActivityColumn,
    GearColumn,
    Preferences,
    TimeFormat,
    Units,
    UserCreate,
    WeekStart,
    activity_columns,
    gear_columns,
)
from app.models.webhook import URL_MAX
from app.models.workout import (
    ExerciseBest,
    ExerciseProgress,
    WorkoutCreate,
    WorkoutEntryIn,
    WorkoutEntryPublic,
    WorkoutPublic,
    WorkoutSet,
    WorkoutUpdate,
)
from app.services import (
    activities,
    api_keys,
    apns,
    app_links,
    apple_health,
    breakdowns,
    bug_reports,
    client_config,
    conditions,
    config_view,
    devices,
    exercise_library,
    exercises,
    gear,
    injuries,
    labels,
    names,
    open_meteo,
    pairing,
    presets,
    push,
    rate_limit,
    rotation,
    routines,
    server_settings,
    strava,
    users,
    webhooks,
    workout_progress,
    workouts,
)
from app.services import home as home_service
from app.services import jobs as job_service
from app.services.activities import NO_GEAR, ActivityFilters
from app.services.gear import GearFilters
from app.services.jobs import JobFilters
from app.services.sports import SPORT_GROUPS, sport_types_for
from app.web import charts, columns, icons
from app.web.session import (
    CSRF_FIELD,
    CSRF_HEADER,
    CSRFChecked,
    OptionalUser,
    WebSuperuser,
    WebUser,
    csrf_token,
    end_session,
    safe_next,
    set_csrf_cookie,
    start_session,
)
from app.worker import followups, jobs
from app.worker.queue import ACTIVE_STATUSES, enqueue_once

log = structlog.get_logger(__name__)

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
templates = Jinja2Templates(directory=WEB_DIR / "templates")

router = APIRouter(include_in_schema=False)

PAGE_SIZE = 50
STRAVA_ACTIVITY_URL = "https://www.strava.com/activities/{}"

# What `?msg=` codes say: (kind, text). kind is "ok" or "error".
MESSAGES: dict[str, tuple[str, str]] = {
    "welcome": ("ok", "Welcome! Link your Strava account to start syncing."),
    "logged_out": ("ok", "You're logged out."),
    "logged_out_everywhere": ("ok", "You're logged out everywhere: every browser and app."),
    "strava_linked": ("ok", "Strava is linked. Your first sync is queued."),
    "strava_relinked": ("ok", "Strava access is updated, and a sync is catching up."),
    "strava_denied": ("error", "Strava access was declined, so nothing was linked."),
    "strava_scope": (
        "error",
        "Strava didn't grant access to your activities. Connect again and leave that "
        "permission checked.",
    ),
    "strava_expired": ("error", "That Strava link took too long. Please try again."),
    "strava_taken": ("error", "That Strava athlete is already linked to another account."),
    "strava_failed": ("error", "Linking with Strava failed. Please try again."),
    "strava_unlinked": (
        "ok",
        "Strava is unlinked, and everything synced from it is deleted: your activities, their "
        "weather and air quality, and your gear.",
    ),
    "unlink_failed": ("error", "Couldn't revoke access at Strava. Please try again."),
    "account_deleted": ("ok", "Your account and all its data are deleted."),
    "delete_failed": (
        "error",
        "Couldn't revoke access at Strava, so nothing was deleted. Please try again.",
    ),
    "not_linked": ("error", "Link your Strava account first."),
    "sync_queued": ("ok", "Sync queued."),
    "sync_full_superusers": (
        "error",
        "Only the server's admins can start a full sync. Nothing was queued.",
    ),
    "gear_refresh_queued": (
        "ok",
        "Fetching your gear from Strava again: its distances update in a moment (Recent jobs, "
        "on Integrations, shows how it went).",
    ),
    "gear_refresh_none": ("ok", "No gear to fetch yet: it comes with your first sync."),
    "sync_running": ("ok", "A sync is already queued or running; showing that one."),
    "profile_saved": ("ok", "Profile saved."),
    "password_changed": ("ok", "Password changed. Your other logins have ended."),
    "key_revoked": ("ok", "API key revoked."),
    "webhook_deleted": ("ok", "Webhook removed."),
    "webhook_test_queued": ("ok", "Test sent in the background; its result shows below shortly."),
    "webhook_test_running": ("ok", "A test for that webhook is already on its way."),
    "webhook_resumed": ("ok", "Webhook resumed: new activities go to it again."),
    "user_updated": ("ok", "User updated."),
    "user_logged_out": ("ok", "That user's logins have all ended."),
    "invite_withdrawn": ("ok", "Invite withdrawn."),
    "bug_report_deleted": ("ok", "Bug report deleted."),
    "bug_reports_of_crash_deleted": ("ok", "Every report of that crash deleted."),
    "device_removed": ("ok", "Device removed. It's logged out."),
    "renamed": ("ok", "Renamed on Strava and here."),
    "details_fetched": ("ok", "Got its full details from Strava."),
    "details_queued": (
        "ok",
        "Strava's rate limit is used up, so its full details will be fetched in the "
        "background when it allows.",
    ),
    "details_backfill_queued": ("ok", "Getting full details in the background."),
    "details_backfill_running": ("ok", "Full details are already being queued."),
    "presets_saved": ("ok", "Name presets saved."),
    "preferences_saved": ("ok", "Preferences saved."),
    "measurement_goals_saved": ("ok", "Measurement goals saved."),
    "measurement_goals_invalid": ("error", "That isn't a goal: pick lose, gain, keep or none."),
    "step_goal_invalid": ("error", "The step goal is a whole number of steps, up to 100,000."),
    "time_zone_invalid": ("error", "That time zone isn't one this server knows. Nothing changed."),
    "day_deleted": ("ok", "That day's totals were deleted."),
    "steps_home_saved": ("ok", "Steps on Home saved."),
    "conditions_saved": ("ok", "Weather and air quality switches saved."),
    "webhooks_saved": ("ok", "Webhooks switch saved."),
    "signups_saved": ("ok", "Sign-ups saved."),
    "push_saved": ("ok", "Push notifications switch saved."),
    "client_config_saved": (
        "ok",
        "Phone app features saved: phones see them when the app next opens.",
    ),
    "push_test_queued": ("ok", "Test notification queued: its answer shows beside the phone."),
    "push_sample_queued": ("ok", "Sample notification queued: its answer shows beside the phone."),
    "push_sample_no_activity": (
        "error",
        "No sample sent: that phone's owner has no activity of that sport to send one of.",
    ),
    "apns_check_queued": ("ok", "Checking with Apple: the answer shows under the button."),
    "apns_check_unconfigured": (
        "error",
        "Set APNS_KEY, APNS_KEY_ID, APNS_TEAM_ID and APNS_TOPIC first.",
    ),
    "push_test_off": ("error", "This server isn't sending notifications, so no test was sent."),
    "push_test_no_device": (
        "error",
        "That device can't get notifications (no push token, or its owner is deactivated).",
    ),
    "notifications_saved": ("ok", "Notifications saved."),
    "trickle_saved": ("ok", "Nightly full details saved."),
    "lookups_queued": ("ok", "Looking up missing weather and air quality in the background."),
    "notify_queued": ("ok", "Notification on its way to your phones."),
    "notify_pending": ("ok", "That notification is already on its way."),
    "notify_sport": ("error", "This sport gets no notifications."),
    "notify_no_presets": (
        "error",
        "Nothing to offer: you have no name presets for this sport type (Settings).",
    ),
    "notify_off": ("error", "This server isn't sending notifications right now."),
    "notify_no_device": (
        "error",
        "None of your phones can get notifications: log in on the phone app with them allowed.",
    ),
    "lookups_running": ("ok", "Missing weather and air quality are already being looked up."),
    "jobs_retried": ("ok", "Failed jobs queued again."),
    "details_retried_some": (
        "ok",
        "Some failed jobs are queued again. The rest stay failed: full details' start times "
        "(STRAVA_DETAILS_PER_DAY) are taken for the next two days.",
    ),
    "details_retried_none": (
        "error",
        "No failed jobs could be queued again: full details' start times "
        "(STRAVA_DETAILS_PER_DAY) are taken for the next two days. Try again later.",
    ),
    "jobs_cleared": ("ok", "Failed jobs cleared."),
    "jobs_checked": (
        "ok",
        "Checked for stuck jobs: any whose worker had died were retried or failed.",
    ),
    "columns_saved": ("ok", "Columns saved."),
    "gear_updated": ("ok", "Gear updated."),
    "gear_none_selected": ("error", "Check some gear first, then pick what to do with it."),
    "local_default_set": (
        "ok",
        "Local default set: this app now uses it as the default of its kind. Strava's own "
        "default hasn't changed.",
    ),
    "local_default_cleared": (
        "ok",
        "Local default cleared: Strava's default is the default here again.",
    ),
    "presets_reset": ("ok", "Name presets are back to the defaults."),
    "rotation_saved": ("ok", "Rotation saved."),
    "rotation_removed": ("ok", "Rotation removed."),
    "routines_saved": ("ok", "Saved."),
    "injury_added": ("ok", "Injury added. Check in on it below whenever you like."),
    "injury_saved": ("ok", "Injury saved."),
    "injury_over": ("ok", "Marked as over today. Hope it stays that way."),
    "injury_deleted": ("ok", "Injury deleted, with its check-ins."),
    "exercise_added": ("ok", "Added."),
    "exercise_saved": ("ok", "Saved."),
    "exercise_deleted": ("ok", "Deleted."),
    "workout_added": ("ok", "Logged. Now add what you did."),
    "workout_from_routine": ("ok", "Logged as planned. Now change what went differently."),
    "routine_added": ("ok", "Added. Now add its exercises and poses."),
    "routine_from_workout": ("ok", "Saved as a routine. Change what to aim for, if you like."),
    "routine_copied": ("ok", "This copy is yours: change what you like."),
    "routine_saved": ("ok", "Routine saved."),
    "routine_deleted": ("ok", "Routine deleted."),
    "routine_entry_refused": ("error", "That couldn't be added to this routine."),
    "routine_entry_gone": ("error", "That exercise isn't in this routine any more."),
    "workout_saved": ("ok", "Workout saved."),
    "workout_deleted": ("ok", "Workout deleted."),
    "workout_entry_refused": ("error", "That couldn't be added to this workout."),
    "workout_entry_gone": (
        "error",
        "That exercise isn't in this workout any more.",
    ),
    "exercise_reset": ("ok", "Back to how it came: your changes to it are gone."),
    "check_in_added": ("ok", "Check-in saved."),
    "check_in_deleted": ("ok", "Check-in deleted."),
    "measurement_added": ("ok", "Measurement added."),
    "measurement_deleted": ("ok", "Measurement deleted."),
    "health_key_revoked": ("ok", "Key revoked: anything using it can't send samples any more."),
    "renamed_here": ("ok", "Renamed here only. Strava keeps its name."),
    "edit_scope": (
        "error",
        "Strava hasn't allowed edits yet. Allow editing on the Integrations page, then try again.",
    ),
    "edit_refused": (
        "error",
        "Strava refused the change. Allow editing on the Integrations page again, then retry.",
    ),
    "edit_not_found": ("error", "Strava doesn't have that activity any more."),
    "edit_rate_limited": ("error", "Strava's rate limit is used up. Try again in a while."),
    "strava_revoked": (
        "error",
        "Strava no longer allows this app access. Link Strava again on the Integrations page.",
    ),
    "edit_failed": ("error", "Changing it on Strava failed. Nothing changed; please try again."),
    "edited": ("ok", "Changed on Strava and here."),
}

# Totals chart: metric -> (label, totals bucket field).
METRICS: dict[str, tuple[str, str]] = {
    "distance": ("Distance", "distance_m"),
    "time": ("Moving time", "moving_time_s"),
    "elevation": ("Elevation gain", "total_elevation_gain_m"),
    "count": ("Activities", "count"),
}
# How far back the totals chart goes by default, per period.
DEFAULT_SPAN = {Period.week: timedelta(weeks=52), Period.month: timedelta(days=3 * 365)}


@pass_context
def _local(ctx: Context, value: datetime | None) -> str:
    """An aware datetime in the viewer's time zone (or the server's TIMEZONE), on their clock
    (24h or 12h)."""
    if value is None:
        return charts.DASH
    zone = ctx.get("zone") or get_settings().timezone
    return charts.when(value.astimezone(zone), ctx.get("time_format", "24h"))


@pass_context
def _when(ctx: Context, value: datetime | None) -> str:
    """A datetime as it is (such as an activity's local start), on the viewer's clock."""
    return charts.when(value, ctx.get("time_format", "24h"))


def _metric_fmt(metric: str, value: float, units: str) -> str:
    if metric == "distance":
        return charts.distance(value, 0 if value >= 100_000 else 1, units)
    if metric == "time":
        return charts.hours(value)
    if metric == "elevation":
        return charts.elevation(value, units)
    return f"{value:,.0f}"


# Distances follow the viewer's Units preference, which render() puts in every page's context.
@pass_context
def _distance(ctx: Context, metres: float | None, digits: int = 2) -> str:
    return charts.distance(metres, digits, ctx.get("units", Units.metric))


@pass_context
def _elevation(ctx: Context, metres: float | None) -> str:
    return charts.elevation(metres, ctx.get("units", Units.metric))


@pass_context
def _temperature(ctx: Context, celsius: float | None) -> str:
    return charts.temperature(celsius, ctx.get("units", Units.metric))


@pass_context
def _wind(ctx: Context, mps: float | None, degrees: float | None = None) -> str:
    return charts.wind(mps, degrees, ctx.get("units", Units.metric))


@pass_context
def _pace_or_speed(
    ctx: Context, sport: str | None, distance_m: float | None, moving_s: int | None
) -> str:
    return charts.pace_or_speed(sport, distance_m, moving_s, ctx.get("units", Units.metric))


@pass_context
def _measurement(ctx: Context, value: float | None, kind: str) -> str:
    """A stored measurement of `kind`, in the viewer's units (72.5 kg, 159.8 lb, 18.5%)."""
    units = ctx.get("units", Units.metric)
    quantity = health_model.KINDS[health_model.MeasurementKind(kind)].quantity
    factor = health_model.UNITS[quantity][charts.measurement_unit(quantity, units)]
    return charts.measurement(value, quantity, factor, units)


@pass_context
def _measurement_change(ctx: Context, change: apple_health.Change, kind: str) -> str:
    """A measurement's change since the one before, in the viewer's units (▼ 0.4 kg · 0.5%)."""
    units = ctx.get("units", Units.metric)
    quantity = health_model.KINDS[health_model.MeasurementKind(kind)].quantity
    factor = health_model.UNITS[quantity][charts.measurement_unit(quantity, units)]
    return charts.measurement_change(change.amount, change.percent, quantity, factor, units)


@pass_context
def _load(ctx: Context, weight_kg: float | None, digits: int = 2) -> str:
    """A lifted weight in the viewer's unit, without it (62.5, 135)."""
    return charts.load(weight_kg, ctx.get("units", Units.metric), digits)


@pass_context
def _volume(ctx: Context, kg: float) -> str:
    return charts.volume(kg, ctx.get("units", Units.metric))


@pass_context
def _set_words(ctx: Context, one: WorkoutSet | ExerciseBest) -> str:
    """One set as shown: its reps by its weight, just its reps, "45 s"."""
    units = ctx.get("units", Units.metric)
    parts = []
    weight = f"{charts.load(one.weight_kg, units)} {charts.measurement_unit('mass', units)}"
    if one.reps:
        parts.append(f"{one.reps} \u00d7 {weight}" if one.weight_kg is not None else str(one.reps))
    elif one.weight_kg is not None:
        parts.append(weight)
    if one.duration_s:
        parts.append(
            f"{one.duration_s} s" if one.duration_s < 60 else charts.duration(one.duration_s)
        )
    return ", ".join(parts)


templates.env.filters.update(
    measurement=_measurement,
    load=_load,
    set_words=_set_words,
    volume=_volume,
    measurement_change=_measurement_change,
    distance=_distance,
    duration=charts.duration,
    hours=charts.hours,
    elevation=_elevation,
    temperature=_temperature,
    wind=_wind,
    when=_when,
    local=_local,
    preset_key=presets.key,
)


@functools.lru_cache(maxsize=64)
def _fingerprint(path: Path, mtime_ns: int) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:10]


def static_url(name: str) -> str:
    """/static/<name> with a short hash of the file's contents, so browsers fetch it again
    whenever it changes (even within a version) and may cache it otherwise. Rehashed only
    when the file's modification time changes."""
    path = STATIC_DIR / name
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        return f"/static/{name}"
    return f"/static/{name}?v={_fingerprint(path, mtime_ns)}"


def docs_url(page: str = "", anchor: str = "") -> str:
    """A page of the docs site (DOCS_URL), as its path under docs/ without `.md`
    (`docs_url("webhooks", "checking-the-signature")`). tests/test_web.py checks that every
    page and anchor templates name exists."""
    url = get_settings().docs_url.rstrip("/") + "/"
    if page:
        url += page.strip("/") + "/"
    return f"{url}#{anchor}" if anchor else url


def _sport_icon(sport_type: str | None) -> Markup:
    """The icon for a sport type (generic if it has none), for templates."""
    return icons.icon_svg(static_url("icons.svg"), icons.sport_icon(sport_type))


def _gear_icon(kind: str | None) -> Markup:
    """The icon for a gear kind (shoe, bike, other), for templates."""
    return icons.icon_svg(static_url("icons.svg"), icons.gear_icon(kind))


def _exercise_icon(kind: str) -> Markup:
    """The icon for an exercise or a yoga pose, for templates."""
    return icons.icon_svg(static_url("icons.svg"), labels.EXERCISE_ICONS[kind])


def _injury_where(injury: Any) -> str:
    """Where an injury is, as shown: "Knee (left)", "Knee", "Left side", or ""."""
    side = injury.side.value if injury.side else None
    if injury.body_part:
        return f"{injury.body_part} ({side})" if side else injury.body_part
    if side:
        return "Both sides" if side == "both" else f"{side.capitalize()} side"
    return ""


def _initials(user: User) -> str:
    """The letters on someone's avatar: the first and last of their name's words ("Ada
    Lovelace" is AL), or their email's first letter without a name."""
    words = (user.full_name or "").split()
    if not words:
        return user.email[:1].upper()
    return (words[0][:1] + (words[-1][:1] if len(words) > 1 else "")).upper()


def _preset_icon(name: str | None) -> Markup:
    """The icon for a name preset, or nothing: only the default presets have one."""
    symbol = icons.preset_icon(name)
    return icons.icon_svg(static_url("icons.svg"), symbol) if symbol else Markup("")


def _new_client_id() -> str:
    """A fresh id for a form that adds something (its hidden `client_id`), so sending the form
    twice (a double click, a reload) adds one."""
    return str(uuid.uuid4())


# What a form that added something already, longer ago than its secret is shown again, gets.
WEBHOOK_SENT_TWICE = (
    "This form added a webhook over 10 minutes ago, and its secret isn't shown again: it's in "
    "the list below. Remove it and add another if you need the secret."
)
INVITE_SENT_TWICE = (
    "This form made an invite over 10 minutes ago, and its code isn't shown again: it's in the "
    "list below. Withdraw it and make another if you need the code."
)
KEY_SENT_TWICE = (
    "This form made a key over 10 minutes ago, and it isn't shown again: it's in the list "
    "below. Revoke it and make another if you need the key."
)

templates.env.globals.update(
    new_client_id=_new_client_id,
    static_url=static_url,
    docs_url=docs_url,
    sport_icon=_sport_icon,
    gear_icon=_gear_icon,
    preset_icon=_preset_icon,
    exercise_icon=_exercise_icon,
    exercise_label=labels.exercise_label,
    exercise_kind_labels=labels.EXERCISE_KIND_LABELS,
    poses_url=exercise_library.POSES_URL,
    poses_license_url=exercise_library.LICENSE_URL,
    injury_where=_injury_where,
    garmin_attribution=garmin_attribution,
    initials=_initials,
    is_generic_name=is_generic_name,
    workout_types=WORKOUT_TYPES,
    pace_or_speed=_pace_or_speed,
    sport_label=charts.sport_label,
    gear_labels=labels.GEAR_LABELS,
    csrf_field=CSRF_FIELD,
    csrf_header=CSRF_HEADER,
    strava_activity_url=STRAVA_ACTIVITY_URL.format,
    column_info=columns.COLUMNS,
    column_hints=columns.HINTS,
    gear_column_info=columns.GEAR_COLUMNS,
    gear_column_hints=columns.GEAR_HINTS,
)

# Pages only load what we serve: no inline scripts, no other sites. htmx is configured (in
# base.html) not to inject its own style element or to evaluate code.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
        "frame-ancestors 'none'; form-action 'self' https://www.strava.com; base-uri 'none'"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


# Request headers that decide between a page and a fragment (see _is_htmx).
FRAGMENT_HEADERS = ("HX-Request", "HX-Boosted", "HX-History-Restore-Request")


def _is_htmx(request: Request) -> bool:
    """A request HTMX made for a fragment. Not a boosted navigation, and not a history
    restore (HTMX asks for the whole page when its history cache misses)."""
    headers = request.headers
    return (
        bool(headers.get("HX-Request"))
        and not headers.get("HX-Boosted")
        and not headers.get("HX-History-Restore-Request")
    )


def render(
    request: Request,
    template: str,
    user: User | None,
    status_code: int = status.HTTP_200_OK,
    **context: Any,
) -> HTMLResponse:
    token, new = csrf_token(request)
    settings = get_settings()
    msg = MESSAGES.get(request.query_params.get("msg", ""))
    response = templates.TemplateResponse(
        request,
        template,
        {
            "user": user,
            "units": Units(user.units) if user else Units.metric,
            "time_format": TimeFormat(user.time_format) if user else TimeFormat.h24,
            # For _activity_rows.html.
            "activity_columns": activity_columns(user.activity_columns if user else None),
            "gear_columns": gear_columns(user.gear_columns if user else None),
            "gear_names": {},
            # In the user's time zone (or TIMEZONE); activity lists mark the rows whose local
            # start date is today.
            "today": server_time.today(user.time_zone if user else None),
            # Times are shown in it (the `local` filter).
            "zone": server_time.zone(user.time_zone if user else None),
            "csrf": token,
            "msg": msg,
            "project_name": settings.project_name,
            # A development server (ENVIRONMENT=development): base.html says so on every page.
            "development": settings.environment == "development",
            "version": get_version(),
            **context,
        },
        status_code=status_code,
    )
    if new:
        set_csrf_cookie(response, token)
    response.headers.update(SECURITY_HEADERS)
    # The same URL answers with a page or a fragment; caches must keep them apart.
    response.headers["Vary"] = ", ".join(FRAGMENT_HEADERS)
    return response


def redirect(
    path: str, msg: str | None = None, _anchor: str | None = None, **params: str
) -> RedirectResponse:
    """A 303 to `path`, which may already have a query (an earlier `msg` in it is replaced)."""
    parts = urlsplit(path)
    kept = [(k, v) for k, v in parse_qsl(parts.query) if k != "msg"]
    query = kept + list(params.items()) + ([("msg", msg)] if msg else [])
    target = f"{parts.path}?{urlencode(query)}" if query else parts.path
    if _anchor:
        target += f"#{_anchor}"
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


# --- Login, registration ------------------------------------------------------------


@router.get("/apple-touch-icon.png")
@router.get("/apple-touch-icon-precomposed.png")
async def apple_touch_icon() -> RedirectResponse:
    """iOS asks for these at the root even when pages name one."""
    return RedirectResponse(
        "/static/apple-touch-icon.png", status_code=status.HTTP_301_MOVED_PERMANENTLY
    )


@router.get("/favicon.ico")
async def favicon() -> RedirectResponse:
    """Browsers ask for this even when pages name another icon."""
    return RedirectResponse("/static/favicon.svg", status_code=status.HTTP_301_MOVED_PERMANENTLY)


@dataclass(frozen=True)
class WeekCard:
    """A sport's (or a group's: runs together) week on Home, against the week before."""

    sport_type: str
    count: int
    moving_time_s: int
    distance_m: float
    total_elevation_gain_m: float
    versus: str  # charts.versus: its distance (or, without any, its time) against the week before


def _measure(*sums: ActivitySums) -> str:
    """What a sport's weeks are compared by: distance if it has any, else time."""
    return "distance" if any(s.distance_m for s in sums) else "time"


def _week_card(
    name: str, sums: ActivitySums, before: ActivitySums | None, before_label: str, units: str
) -> WeekCard:
    before = before or ActivitySums(
        count=0, distance_m=0, moving_time_s=0, elapsed_time_s=0, total_elevation_gain_m=0
    )
    measure = _measure(sums, before)
    field = "distance_m" if measure == "distance" else "moving_time_s"
    return WeekCard(
        sport_type=name,
        count=sums.count,
        moving_time_s=sums.moving_time_s,
        distance_m=sums.distance_m,
        total_elevation_gain_m=sums.total_elevation_gain_m,
        versus=charts.versus(
            getattr(sums, field), getattr(before, field), before.count, measure, before_label, units
        ),
    )


TREND_SPORTS = 3  # at most this many small charts on Home, so it stays calm


def _week_trend(weeks: list[HomeWeek], units: str) -> list[dict[str, Any]]:
    """Home's small charts: the sports (runs together) with the most activities over `weeks`,
    at most TREND_SPORTS, each by its distance (or, without any, its time) a week."""
    grouped = [home_service.by_group(w) for w in weeks]
    counts: dict[str, int] = {}
    for g in grouped:
        for name, week_sums in g.items():
            counts[name] = counts.get(name, 0) + week_sums.count
    ranked = sorted(counts, key=lambda name: (-counts[name], name))[:TREND_SPORTS]
    found = []
    for name in ranked:
        sums = [g.get(name) for g in grouped]
        measure = _measure(*(s for s in sums if s is not None))
        values = [
            0.0 if s is None else float(s.distance_m if measure == "distance" else s.moving_time_s)
            for s in sums
        ]

        def shown(value: float, measure: str = measure) -> str:
            if measure == "distance":
                return charts.distance(value, 1, units)
            return charts.duration(value)

        titles = [
            f"Week of {w.week_start.strftime('%-d %b')}: {shown(v)}"
            for w, v in zip(weeks, values, strict=True)
        ]
        found.append(
            {
                "sport": name,
                "measure": "Distance" if measure == "distance" else "Time",
                "chart": charts.mini_bars(values, titles, len(values) - 1),
                "value": shown(values[-1]),
                "titles": titles,
            }
        )
    return found


@router.get("/")
async def home(
    request: Request,
    session: SessionDep,
    user: OptionalUser,
    week: str | None = None,
) -> Response:
    """The main page: one week's totals per sport type, and its activities. `week` is any
    day of the week to show (yyyy-mm-dd). Weeks start on the user's chosen day (Monday by
    default), in their time zone (or TIMEZONE)."""
    if user is None:
        return redirect("/login")
    first_day = WeekStart(user.week_start).weekday
    zone = server_time.zone(user.time_zone)
    # The user's week (or the server's), as apple_health.StepDays has it for the steps card.
    this_week = server_time.week_start(server_time.today(user.time_zone), first_day)
    start = this_week
    if week:
        try:
            day = date.fromisoformat(week)
            start = min(charts.period_start(day, "week", first_day), this_week)
        except ValueError:
            start = this_week
    end = start + timedelta(weeks=1)
    filters = ActivityFilters(
        after=datetime.combine(start, datetime.min.time(), zone),
        before=datetime.combine(end, datetime.min.time(), zone),
    )
    # The shown week and the 7 before it: its cards (runs together) each against the week
    # before, and the small chart of the last weeks.
    weeks = await home_service.recent_weeks(session, user, start, zone)
    shown_week, week_before = weeks[-1], weeks[-2]
    before_label = "last week" if start == this_week else "the week before"
    before_groups = home_service.by_group(week_before)
    sports = [
        _week_card(name, sums, before_groups.get(name), before_label, user.units)
        for name, sums in home_service.by_group(shown_week).items()
    ]
    total = shown_week.total
    listed = await activities.list_activities(
        session, user.id, limit=100, offset=0, filters=filters
    )
    week_url = f"/?week={start.isoformat()}"
    context: dict[str, Any] = {
        "start": start,
        "last_day": end - timedelta(days=1),
        "is_current": start == this_week,
        "prev_week": (start - timedelta(weeks=1)).isoformat(),
        "next_week": end.isoformat() if start < this_week else None,
        "sports": sports,
        "total": total,
        "total_before": week_before.total,
        "before_label": before_label,
        "trend": _week_trend(weeks, user.units),
        "trend_garmin_devices": await home_service.recent_garmin_devices(
            session, user, start, zone
        ),
        "garmin_devices": await activities.garmin_devices(
            session, user.id, activities.conditions(user.id, filters)
        ),
        # For _activity_rows.html: one page, and Rename returns to this week.
        "result": listed,
        "page": 1,
        "pages": 1,
        "page_url": lambda _n: week_url,
        "gear_names": await _gear_names(session, user),
        "linked": await _account(session, user) is not None,
        "steps": await _home_steps(session, user, start, end, start == this_week),
    }
    if _is_htmx(request):
        return render(request, "_week.html", user, **context)
    rules = rotation.rules(user)
    if rules.days and rules.show_on_home:
        context["rotation"] = await rotation.status(session, user)
    context["current_injuries"] = await injuries.current(session, user.id)
    return render(request, "home.html", user, **context)


# What the service worker (/sw.js) caches when it installs, besides the offline page.
PRECACHE_STATIC = (
    "app.css",
    "app.js",
    "htmx.min.js",
    "favicon.svg",
    "icons.svg",
    "manifest.webmanifest",
    "strava-powered-by.svg",  # in every page's footer
    "strava-powered-by-dark.svg",
)
OFFLINE_URL = "/offline"


@router.get("/sw.js")
async def service_worker() -> Response:
    """The service worker, at the root so it controls every page. Its cache list carries the
    files' content hashes, so the script changes, and browsers install it again, whenever one
    of them does. Never cached by HTTP: browsers check it on each visit (at most daily anyway)."""
    precache = [static_url(name) for name in PRECACHE_STATIC]
    cache_key = hashlib.sha256("\n".join(precache).encode()).hexdigest()[:10]
    script = templates.get_template("sw.js").render(
        cache_key=cache_key, offline_url=OFFLINE_URL, precache=[*precache, OFFLINE_URL]
    )
    return Response(
        script,
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache", **SECURITY_HEADERS},
    )


@router.get(OFFLINE_URL)
async def offline_page(request: Request) -> Response:
    """What the service worker shows when a page can't be loaded. Cached as it is when the
    worker installs, so it shows no one's data (and needs no login)."""
    return render(request, "offline.html", None)


@router.get("/privacy")
async def privacy_page(request: Request, user: OptionalUser) -> Response:
    """The privacy policy: what this server keeps and sends, and how to have it deleted. Public,
    so anyone can read it before signing up."""
    policy = config_view.strava_policy(get_settings())
    return render(
        request,
        "privacy.html",
        user,
        contact=get_settings().privacy_contact,
        strava_deletes=policy.deletes,
        strava_revokes=policy.revokes,
        weather=conditions.weather_configured(),
        air_quality=conditions.air_quality_configured(),
        open_meteo=open_meteo.configured(),
        push=apns.configured(),
    )


async def _signups(session: SessionDep) -> str:
    mode, _ = await users.signups(session)
    return mode


@router.get("/login")
async def login_page(
    request: Request, session: SessionDep, user: OptionalUser, next: str | None = None
) -> Response:
    if user is not None:
        return redirect(safe_next(next))
    signups = await _signups(session)
    return render(request, "login.html", None, next=safe_next(next), signups=signups)


@router.post("/login", dependencies=[CSRFChecked])
async def login(
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    next: Annotated[str | None, Form()] = None,
) -> Response:
    try:
        user = await check_login(request, session, redis, email, password, "web")
    except HTTPException as exc:
        error = {
            401: "Incorrect email or password.",
            403: "This account is disabled.",
            429: "Too many failed logins. Wait a few minutes, then try again.",
        }.get(exc.status_code, "Couldn't log in.")
        page = render(
            request,
            "login.html",
            None,
            status_code=400 if exc.status_code in (401, 403) else exc.status_code,
            error=error,
            email=email,
            next=safe_next(next),
            signups=await _signups(session),
        )
        if exc.headers and "Retry-After" in exc.headers:
            page.headers["Retry-After"] = exc.headers["Retry-After"]
        return page
    response = redirect(safe_next(next))
    start_session(response, user)
    return response


@router.get("/register")
async def register_page(request: Request, session: SessionDep, user: OptionalUser) -> Response:
    if user is not None:
        return redirect("/")
    return render(request, "register.html", None, signups=await _signups(session))


@router.post("/register", dependencies=[CSRFChecked])
async def register(
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    confirm: Annotated[str, Form()],
    full_name: Annotated[str | None, Form()] = None,
    invite_code: Annotated[str | None, Form()] = None,
) -> Response:
    limits = [rate_limit.signup_limit(client_ip(request))]
    if wait := await run_in_threadpool(rate_limit.hit, redis, limits):
        auth_events.signup(request, "rate_limited")
        page = render(
            request,
            "register.html",
            None,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            errors=["Too many sign-ups from your address. Try again later."],
            signups=await _signups(session),
        )
        page.headers["Retry-After"] = str(wait)
        return page
    errors: list[str] = []
    body: UserCreate | None = None
    try:
        body = UserCreate(
            email=email.strip().lower(),
            full_name=(full_name or "").strip() or None,
            password=password,
        )
    except ValidationError as exc:
        errors = [_field_error(e) for e in exc.errors()]
    if password != confirm:
        errors.append("The passwords don't match.")
    user = None
    if body is not None and not errors:
        try:
            user = await users.sign_up(
                session, body.email, body.password, body.full_name, invite_code
            )
        except users.SignupError as error:
            errors.append(str(error))
    if user is None:
        auth_events.signup(request, "rejected")
        return render(
            request,
            "register.html",
            None,
            status_code=status.HTTP_400_BAD_REQUEST,
            errors=errors,
            email=email,
            full_name=full_name,
            invite_code=invite_code,
            signups=await _signups(session),
        )
    auth_events.signup(request, "success")
    log.info("web.registered", user_id=str(user.id))
    response = redirect("/integrations", "welcome")
    start_session(response, user)
    return response


def _field_error(error: Any) -> str:
    field = str(error["loc"][0]) if error.get("loc") else ""
    if field == "email":
        return "Enter a valid email address."
    if field == "password":
        return "The password must be 8 to 128 characters."
    if field == "full_name":
        return "The name is too long."
    return str(error.get("msg", "Invalid value."))


@router.post("/logout", dependencies=[CSRFChecked])
async def logout() -> Response:
    response = redirect("/login", "logged_out")
    end_session(response)
    return response


# --- Activities ---------------------------------------------------------------------


def _parse_day(value: str | None, zone: tzinfo) -> datetime | None:
    """A yyyy-mm-dd from a date input, as midnight in `zone` (the user's), or None."""
    if not value:
        return None
    try:
        return datetime.combine(date.fromisoformat(value), datetime.min.time(), zone)
    except ValueError:
        return None


async def _gear_names(session: SessionDep, user: User) -> dict[str, str]:
    """Gear names by id, for activity lists showing the gear column (none needed otherwise)."""
    if ActivityColumn.gear not in activity_columns(user.activity_columns):
        return {}
    return {g.strava_id: g.name for g in await gear.list_gear(session, user.id) if g.name}


@router.post("/activities/columns", dependencies=[CSRFChecked])
async def save_activity_columns(
    session: SessionDep,
    user: WebUser,
    column: Annotated[list[ActivityColumn] | None, Form()] = None,
    reset: Annotated[bool, Form()] = False,
    next: Annotated[str | None, Form()] = None,
) -> Response:
    """The activity lists' columns, from the picker's checkboxes (in the order shown). None
    checked, or `reset`, restores the defaults."""
    chosen = [] if reset else column or []
    await users.set_preferences(session, user, Preferences(activity_columns=chosen))
    return redirect(safe_next(next, "/activities"), "columns_saved")


def _group_counts(by_sport_type: dict[str, int], chosen: str | None) -> dict[str, int]:
    """Each sport group (sports.SPORT_GROUPS) the user has activities of, with how many: a
    choice of its own in a sport filter ("Running", all runs), when it has more than one type,
    or is the one `chosen` (Home's cards link to a group whatever its types)."""
    found: dict[str, int] = {}
    for group, types in SPORT_GROUPS.items():
        present = [t for t in types if by_sport_type.get(t)]
        if len(present) > 1 or group == chosen:
            found[group] = sum(by_sport_type[t] for t in present)
    return found


@router.get("/activities")
async def activities_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    sport: str | None = None,
    gear_id: Annotated[str | None, Query(alias="gear")] = None,
    after: str | None = None,
    before: str | None = None,
    named: Annotated[str | None, Query(pattern="^(generic|renamed)?$")] = None,
    details: Annotated[str | None, Query(pattern="^(stored|missing)?$")] = None,
    page: Annotated[int, Query(ge=1)] = 1,
) -> Response:
    zone = server_time.zone(user.time_zone)
    before_day = _parse_day(before, zone)
    filters = ActivityFilters(
        sport_types=sport_types_for(sport) if sport else (),
        gear_ids=(gear_id,) if gear_id else (),
        after=_parse_day(after, zone),
        # The form's "to" date is inclusive; the filter's `before` isn't.
        before=before_day + timedelta(days=1) if before_day else None,
        generic_name={"generic": True, "renamed": False}.get(named or ""),
        details={"stored": True, "missing": False}.get(details or ""),
    )
    result = await activities.list_activities(
        session, user.id, limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE, filters=filters
    )
    pages = max(1, -(-result.total // PAGE_SIZE))
    query = {
        k: v
        for k, v in {
            "sport": sport,
            "gear": gear_id,
            "after": after,
            "before": before,
            "named": named,
            "details": details,
        }.items()
        if v
    }
    context: dict[str, Any] = {
        "result": result,
        "page": page,
        "pages": pages,
        "query": query,
        "page_url": lambda n: "/activities?" + urlencode({**query, "page": n}),
        "gear_names": await _gear_names(session, user),
    }
    if _is_htmx(request):
        return render(request, "_activities_partial.html", user, **context)
    sports = await activities.count_activities(session, user.id)
    return render(
        request,
        "activities.html",
        user,
        sports=sports.by_sport_type,
        sport_groups=_group_counts(sports.by_sport_type, sport),
        gear_list=await gear.list_gear(session, user.id),
        no_gear=NO_GEAR,
        filters={
            "sport": sport,
            "gear": gear_id,
            "after": after,
            "before": before,
            "named": named,
            "details": details,
        },
        linked=await _account(session, user) is not None,
        **context,
    )


@router.get("/records")
async def records_page(
    session: SessionDep,
    user: WebUser,
    request: Request,
    year: Annotated[int | None, Query(ge=breakdowns.YEAR_MIN, le=breakdowns.YEAR_MAX)] = None,
) -> Response:
    """Your fastest best efforts per distance: all time, or one year (in your time zone)."""
    zone = server_time.zone(user.time_zone)
    filters = ActivityFilters()
    if year is not None:
        filters = ActivityFilters(
            after=datetime(year, 1, 1, tzinfo=zone), before=datetime(year + 1, 1, 1, tzinfo=zone)
        )
    records = await breakdowns.records(session, user.id, zone, filters)
    missing = {"sport": "Running", "details": "missing"}
    if year is not None:
        missing |= {"after": f"{year}-01-01", "before": f"{year}-12-31"}
    return render(
        request,
        "records.html",
        user,
        records=records,
        year=year,
        missing_url="/activities?" + urlencode(missing),
        linked=await _account(session, user) is not None,
        app_link=await app_links.for_user(session, request, user.id, app_links.Page.records),
    )


@router.get("/activities/{activity_id}")
async def activity_page(
    request: Request, session: SessionDep, user: WebUser, queue: QueueDep, activity_id: uuid.UUID
) -> Response:
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    used = await gear.get_gear(session, user.id, activity.gear_id) if activity.gear_id else None
    weather, air_quality = await conditions.for_activity(session, activity.id)
    return render(
        request,
        "activity.html",
        user,
        activity=activity,
        app_link=await app_links.for_user(
            session, request, user.id, app_links.Page.activity, activity.id
        ),
        weather_sources=weather,
        air_quality_sources=air_quality,
        description=activity.raw.get("description"),
        route=charts.route_shape(activity.summary_polyline),
        gear_item=used,
        linked=await _account(session, user) is not None,
        details_pending=await run_in_threadpool(followups.details_pending, queue, activity.id),
        details_outdated=activity.details_fetched_at is not None and strava.needs_details(activity),
        # "Send notification": for a sport that gets them, while the server sends them.
        can_notify=push.sport_for(activity.sport_type) is not None and await push.aenabled(session),
        laps=breakdowns.laps(activity.raw),
        splits=breakdowns.splits(activity.raw, user.units == Units.imperial),
        best_efforts=await breakdowns.for_activity(session, activity.id),
        workout=await workouts.for_activity(session, user.id, activity.id),
    )


@router.post("/activities/{activity_id}/notify", dependencies=[CSRFChecked])
async def notify_again(
    session: SessionDep, user: WebUser, queue: QueueDep, activity_id: uuid.UUID
) -> Response:
    """Send the activity's notifications to the user's phones again (as the API's
    POST /activities/{id}/notify)."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    page = f"/activities/{activity.id}"
    if refusal := await push.resend_refusal(session, user, activity):
        return redirect(page, f"notify_{refusal}")
    job = await run_in_threadpool(followups.queue_push_again, queue, activity.id, user.id)
    return redirect(page, "notify_queued" if job.created else "notify_pending")


@router.post("/activities/{activity_id}/details", dependencies=[CSRFChecked])
async def fetch_details(
    session: SessionDep, user: WebUser, queue: QueueDep, activity_id: uuid.UUID
) -> Response:
    """Get an activity's full details from Strava (calories, temperature, perceived exertion,
    description, laps, splits, ...) and store them. If Strava's rate limit is used up, a
    details job fetches them later instead."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    page = f"/activities/{activity.id}"
    try:
        await run_in_threadpool(strava.fetch_details_now, user.id, activity.strava_id)
    except strava.EditError as error:
        if error.code == "edit_rate_limited":
            followups.pause_details(queue.connection)  # the job waits instead of asking again
            try:
                await run_in_threadpool(followups.request_details, queue, activity.id, user.id)
            except followups.NoDetailsSlotError:
                return redirect(page, error.code)
            return redirect(page, "details_queued")
        return redirect(page, error.code)
    return redirect(page, "details_fetched")


NAME_MAX = presets.NAME_MAX
BACKFILL_MAX = followups.BACKFILL_MAX
# The choices Settings and Admin > Jobs offer for "the last N".
BACKFILL_COUNTS = (10, 50, BACKFILL_MAX)


@router.get("/activities/{activity_id}/rename")
async def rename_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    activity_id: uuid.UUID,
    next: str | None = None,
) -> Response:
    """The rename form: a dialog for HTMX, or a page of its own without JavaScript.
    Afterwards the browser goes to `next` (such as the activities list it came from), or
    the activity's page."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    account = await _account(session, user)
    template = "_rename_dialog.html" if _is_htmx(request) else "rename.html"
    return render(
        request,
        template,
        user,
        activity=activity,
        linked=account is not None,
        can_write=account is not None and strava.can_write(account),
        name_max=NAME_MAX,
        quick_names=presets.for_sport(user, activity.sport_type),
        next=safe_next(next, f"/activities/{activity.id}"),
    )


@router.post("/activities/{activity_id}/rename", dependencies=[CSRFChecked])
async def rename(
    request: Request,
    session: SessionDep,
    user: WebUser,
    activity_id: uuid.UUID,
    name: Annotated[str, Form()] = "",
    preset: Annotated[str | None, Form()] = None,
    where: Annotated[str, Form(pattern="^(strava|local)$")] = "strava",
    next: Annotated[str | None, Form()] = None,
) -> Response:
    """Rename on Strava and here (the default), or here only. A `preset` button's name wins
    over the text field."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    # A preset button links the activity to that preset (when it still is one).
    linked_preset = presets.find(user, preset) if preset else None
    name = linked_preset or names.tidy(preset or name)
    page = safe_next(next, f"/activities/{activity.id}")
    if not name or len(name) > NAME_MAX:
        account = await _account(session, user)
        return render(
            request,
            "rename.html",
            user,
            status_code=status.HTTP_400_BAD_REQUEST,
            activity=activity,
            linked=account is not None,
            can_write=account is not None and strava.can_write(account),
            name_max=NAME_MAX,
            quick_names=presets.for_sport(user, activity.sport_type),
            next=page,
            error=f"The name must be 1 to {NAME_MAX} characters.",
        )
    is_preset = linked_preset is not None
    if where == "local":
        await activities.rename_locally(session, activity, name, is_preset)
        return redirect(page, "renamed_here")

    try:
        await run_in_threadpool(
            strava.rename_activity_now, user.id, activity.strava_id, name, is_preset
        )
    except strava.EditError as error:
        return redirect(page, error.code)
    return redirect(page, "renamed")


async def _edit_context(
    session: SessionDep, user: User, activity: StravaActivity, next: str | None
) -> dict[str, Any]:
    """What the edit form needs. The description comes from Strava when we haven't stored it
    (syncs store summaries, which have none); if Strava can't be asked, the form leaves the
    description out and the edit keeps it."""
    account = await _account(session, user)
    can_write = account is not None and strava.can_write(account)
    description: str | None = None
    description_known = "description" in activity.raw
    if description_known:
        description = activity.raw.get("description")
    elif can_write:
        try:
            description = await run_in_threadpool(
                strava.fetch_description_now, user.id, activity.strava_id
            )
            description_known = True
        except strava.EditError:
            pass
    return {
        "activity": activity,
        "linked": account is not None,
        "can_write": can_write,
        "sport_types": strava.SPORT_TYPES,
        "gear_list": await gear.for_edit(session, user.id, activity),
        "no_gear": strava.NO_GEAR,
        "description": strava.without_note(description),
        "description_known": description_known,
        "next": safe_next(next, f"/activities/{activity.id}"),
    }


@router.get("/activities/{activity_id}/edit")
async def edit_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    activity_id: uuid.UUID,
    next: str | None = None,
) -> Response:
    """The edit form (sport type, gear, description, flags): a dialog for HTMX, or a page of
    its own without JavaScript."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    template = "_edit_dialog.html" if _is_htmx(request) else "edit.html"
    return render(request, template, user, **await _edit_context(session, user, activity, next))


@router.post("/activities/{activity_id}/edit", dependencies=[CSRFChecked])
async def edit(
    request: Request,
    session: SessionDep,
    user: WebUser,
    queue: QueueDep,
    activity_id: uuid.UUID,
    sport_type: Annotated[str, Form()] = "",
    gear_id: Annotated[str, Form()] = "",  # "" keeps the gear; only NO_GEAR removes it
    description: Annotated[str, Form()] = "",
    has_description: Annotated[bool, Form()] = False,
    commute: Annotated[bool, Form()] = False,
    trainer: Annotated[bool, Form()] = False,
    next: Annotated[str | None, Form()] = None,
) -> Response:
    """Send the form's values to Strava. Unchanged fields aren't sent (see edit_activity).
    The description only counts when the form showed it (`has_description`)."""
    activity = await activities.get_activity(session, user.id, activity_id)
    if activity is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
    changes = strava.ActivityChanges(
        sport_type=sport_type or None,  # none chosen: an activity with an unknown sport
        gear_id=None if gear_id in ("", activity.gear_id) else gear_id,  # unchanged: keep
        description=description.replace("\r\n", "\n") if has_description else None,
        commute=commute,
        trainer=trainer,
    )
    page = safe_next(next, f"/activities/{activity.id}")
    if problem := await activities.check_changes(session, user, changes):
        context = await _edit_context(session, user, activity, next)
        return render(
            request,
            "edit.html",
            user,
            status_code=status.HTTP_400_BAD_REQUEST,
            **{**context, "error": problem},
        )
    try:
        moved = await run_in_threadpool(
            strava.edit_activity_now, user.id, activity.strava_id, changes
        )
    except strava.EditError as error:
        return redirect(page, error.code)
    if moved:
        await run_in_threadpool(followups.queue_gear, user.id, moved, queue)
    return redirect(page, "edited")


# --- Totals -------------------------------------------------------------------------


@router.get("/totals")
async def totals_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    period: Period = Period.month,
    metric: str | None = None,
    sport: str | None = None,
    split: Annotated[str, Query(pattern="^(sport|preset)$")] = "sport",
    preset: str | None = None,
    span: Annotated[str, Query(pattern="^(default|all)$")] = "default",
) -> Response:
    # Preset workouts mostly have no distance: time says more about them.
    default_metric = "time" if split == "preset" else "distance"
    if metric not in METRICS:
        metric = default_metric
    # Anything not as the page starts: Reset goes back to that.
    changed = bool(
        sport
        or preset
        or split != "sport"
        or span != "default"
        or period != Period.month
        or metric != default_metric
    )
    zone = server_time.zone(user.time_zone)
    today = server_time.today(user.time_zone)
    window = DEFAULT_SPAN.get(period) if span == "default" else None
    after = datetime.combine(today - window, datetime.min.time(), zone) if window else None
    all_presets = presets.ordered(user)
    # By preset, only activities that are one count, in the chart and in the sums alike.
    if preset:
        chosen: tuple[str, ...] | None = (preset,)
    elif split == "preset":
        chosen = tuple(all_presets)  # none at all: nothing counts
    else:
        chosen = None
    filters = ActivityFilters(
        sport_types=sport_types_for(sport) if sport else (), after=after, presets=chosen
    )
    totals = await activities.activity_totals(
        session, user.id, period, filters=filters, week_start=user.week_start, tz=zone
    )
    label, field = METRICS[metric]
    values = {b.start: float(getattr(b, field)) for b in totals.buckets}
    sports = await activities.count_activities(session, user.id)
    chart = stacked = None
    legend: list[tuple[str, str, Markup]] = []  # CSS class, name, icon
    by_sport_rows: list[tuple[date, list[float], float]] = []
    if values:
        first = after.date() if after else min(values)
        first_day = WeekStart(user.week_start).weekday
        points = charts.fill_periods(values, period.value, first, today, first_day)

        def fmt(v: float) -> str:
            return _metric_fmt(metric, v, user.units)

        if preset or (sport and split == "sport"):
            chart = charts.bar_chart(points, period.value, fmt, bar_width=_bar_width(period))
        else:
            # Each bar split by sport or by preset. A sport's colour follows its all-time
            # activity count, a preset's its place among your presets, so either keeps its
            # colour whatever the period or metric. The rest share "Other".
            if split == "preset":
                ranked = all_presets[: charts.SERIES_SLOTS]
                names = [*ranked, charts.OTHER]
                icons_shown = [_preset_icon(name) for name in ranked] + [Markup("")]
            else:
                ranked = [s for s in sports.by_sport_type if s != activities.UNKNOWN_SPORT]
                ranked = ranked[: charts.SERIES_SLOTS]
                names = [charts.sport_label(s) for s in ranked] + [charts.OTHER]
                icons_shown = [_sport_icon(s) for s in ranked] + [_sport_icon(None)]
            split_totals = await activities.activity_totals(
                session,
                user.id,
                period,
                by_sport=split == "sport",
                by_preset=all_presets if split == "preset" else None,
                filters=filters,
                week_start=user.week_start,
                tz=zone,
            )
            per: dict[date, list[float]] = {}
            for b in split_totals.buckets:
                group = b.preset if split == "preset" else b.sport_type
                n = ranked.index(group) if group in ranked else len(ranked)
                per.setdefault(b.start, [0.0] * len(names))[n] += float(getattr(b, field))
            series_points = [(d, per.get(d, [0.0] * len(names))) for d, _ in points]
            stacked = charts.stacked_bar_chart(
                series_points, names, period.value, fmt, bar_width=_bar_width(period)
            )
            present = [any(v[n] for v in per.values()) for n in range(len(names))]
            legend = [
                (charts.series_class(n, len(names)), name, icons_shown[n])
                for n, name in enumerate(names)
                if present[n]
            ]
            # The chart as a table (newest first), for exact values and for readers who
            # can't tell the colours apart.
            by_sport_rows = [
                (d, [v[n] for n in range(len(names)) if present[n]], sum(v))
                for d, v in sorted(per.items(), reverse=True)
            ]
    context: dict[str, Any] = {
        "totals": totals,
        "chart": chart,
        "stacked": stacked,
        "legend": legend,
        "by_sport_rows": by_sport_rows,
        "metric_fmt": lambda v: _metric_fmt(metric, v, user.units),
        "metric": metric,
        "metric_label": label,
        "metrics": {k: v[0] for k, v in METRICS.items()},
        "period": period.value,
        "periods": [p.value for p in Period],
        "sport": sport,
        "sports": sports.by_sport_type,
        "sport_groups": _group_counts(sports.by_sport_type, sport),
        "split": split,
        "preset": preset,
        "all_presets": all_presets,
        "span": span,
        "changed": changed,
        "rows": list(reversed(totals.buckets)),
    }
    if _is_htmx(request):
        return render(request, "_totals_partial.html", user, **context)
    app_link = await app_links.for_user(session, request, user.id, app_links.Page.totals)
    return render(request, "totals.html", user, app_link=app_link, **context)


def _bar_width(period: Period) -> float:
    return {Period.week: 10.0, Period.month: 18.0, Period.year: 36.0}.get(period, 18.0)


# --- Gear ---------------------------------------------------------------------------


async def _rotation_page(
    request: Request,
    session: SessionDep,
    user: User,
    chosen: dict[str, str] | None = None,
    show_on_home: bool | None = None,
    error: str | None = None,
    paused: list[str] | None = None,
    picked: dict[str, str] | None = None,
) -> Response:
    """The rotation page: yesterday, today and tomorrow, then a day and a routine for each name
    preset (`chosen`, workout -> day number, `paused`, and `picked`, workout -> routine id, as
    given on an error; a workout not in `picked` has the routine it has now)."""
    rules = await rotation.rules_with_routines(session, user)
    links = {presets.key(name): str(link) for name, link in (rules.routines or {}).items()}
    if chosen is None:
        chosen = {w: str(n) for n, day in enumerate(rules.days, 1) for w in day}
    if paused is None:
        paused = rules.paused
    return render(
        request,
        "rotation.html",
        user,
        app_link=await app_links.for_user(session, request, user.id, app_links.Page.rotation),
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        rotation=await rotation.status(session, user),
        rules=rules,
        choices=rotation.choices(user),
        routines=await routines.choices(session, user.id),
        picked=links | {presets.key(name): link for name, link in (picked or {}).items()},
        keep_routine=KEEP_ROUTINE,
        # By key: a preset may be spelled otherwise now than in its day, or on the page sent.
        chosen={presets.key(name): number for name, number in chosen.items()},
        paused={presets.key(name) for name in paused},
        show_on_home=rules.show_on_home if show_on_home is None else show_on_home,
        day_numbers=range(1, rotation.MAX_DAYS + 1),
        rotation_error=error,
    )


# Sent in place of a routine for a workout that can't be given one (no longer a preset), so it
# isn't taken for one cleared.
KEEP_ROUTINE = "keep"


@router.get("/rotation")
async def rotation_page(request: Request, session: SessionDep, user: WebUser) -> Response:
    return await _rotation_page(request, session, user)


@router.post("/rotation", dependencies=[CSRFChecked])
async def save_rotation(
    request: Request,
    session: SessionDep,
    user: WebUser,
    workout: Annotated[list[str] | None, Form()] = None,
    day: Annotated[list[str] | None, Form()] = None,
    show_on_home: Annotated[bool, Form()] = False,
    paused: Annotated[list[str] | None, Form()] = None,
    routine: Annotated[list[str] | None, Form()] = None,
) -> Response:
    """Replace the rotation: a `day` number and a `routine` ("" for none, KEEP_ROUTINE to leave
    it) for each `workout`, in the same order, and the workouts `paused` for now. Workouts it
    doesn't list, and all of them when it has no routines (a page opened before an update),
    keep their routines."""
    workouts, numbers = workout or [], day or []
    had_days = bool(rotation.rules(user).days)
    picked: dict[str, str] = {}
    try:
        if len(numbers) != len(workouts) or len(routine or workouts) != len(workouts):
            raise rotation.RotationError("Part of the form was missing: try again.")
        given = zip(workouts, routine or [], strict=False)  # none, or one each
        picked = {name: link for name, link in given if link != KEEP_ROUTINE}
        new: dict[str, Any] = {
            "days": rotation.days_from_choices(workouts, numbers),
            "show_on_home": show_on_home,
            "paused": paused or [],
        }
        if routine is not None:
            new["routines"] = {name: link for name, link in picked.items() if link}
        saved = await rotation.set_rules(
            session, user, RotationRules.model_validate(new), offered=picked
        )
    except (ValidationError, rotation.RotationError) as error:
        wrong = "Pick each routine from the list." if isinstance(error, ValidationError) else error
        chosen = dict(zip(workouts, numbers, strict=False))
        return await _rotation_page(
            request, session, user, chosen, show_on_home, str(wrong), paused or [], picked
        )
    if saved.days:
        return redirect("/rotation", "rotation_saved")
    return redirect("/rotation", "rotation_removed" if had_days else "routines_saved")


@router.post("/rotation/clear", dependencies=[CSRFChecked])
async def clear_rotation(session: SessionDep, user: WebUser) -> Response:
    await rotation.clear(session, user)
    return redirect("/rotation", "rotation_removed")


# --- Exercises and yoga poses -------------------------------------------------------


EXERCISES_PER_PAGE = 50
# What the form has for each kind; what it leaves out isn't changed by saving it.
_FORM_FIELDS = (
    "name", "alt_names", "category", "level", "muscles", "secondary_muscles", "description",
    "cues", "hold_s",
)  # fmt: skip
EXERCISE_FORM_FIELDS = {
    ExerciseKind.exercise: (*_FORM_FIELDS, "equipment", "mechanic", "force"),
    ExerciseKind.pose: (*_FORM_FIELDS, "sanskrit", "modifications", "avoid_if", "breath", "gaze"),
}
EXERCISE_CHOICES: dict[str, Any] = {
    "exercise_words": labels.exercise_labels(),
    "exercise_name_max": EXERCISE_NAME_MAX,
    "line_max": LINE_MAX,
    "description_max": DESCRIPTION_MAX,
    "hold_max": HOLD_MAX_S,
}


class ExerciseForm(BaseModel):
    """The form as sent: a list of lines comes as one text, and nothing picked as ""."""

    kind: ExerciseKind = ExerciseKind.exercise
    client_id: str = ""
    name: str = ""
    alt_names: str = ""
    sanskrit: str = ""
    category: str = ""
    level: str = ""
    equipment: str = ""
    mechanic: str = ""
    force: str = ""
    muscles: list[str] = Field(default_factory=list)
    secondary_muscles: list[str] = Field(default_factory=list)
    description: str = ""
    cues: str = ""
    modifications: str = ""
    avoid_if: str = ""
    breath: str = ""
    gaze: str = ""
    hold_s: str = ""

    def values(self, kind: ExerciseKind, item: ExercisePublic | None = None) -> dict[str, Any]:
        """What it says, as the API takes it. `item`: the one it changes, whose muscles keep
        their order if the same ones are checked (checkboxes come in the page's order)."""
        given: dict[str, Any] = {}
        for field in EXERCISE_FORM_FIELDS[kind]:
            value = getattr(self, field)
            if field in exercises.LINE_FIELDS:
                value = [line for line in value.splitlines() if line.strip()]
            elif field in exercises.MUSCLE_FIELDS and item:
                current = getattr(item, field)
                value = current if set(value) == set(current) else value
            elif field == "description":  # browsers send CRLF, which would count twice
                value = value.replace("\r\n", "\n")
            given[field] = value if value or field == "name" else None
        return given


def _exercise_error(exc: ValidationError) -> str:
    """A form's validation error, as one message naming the field."""
    error = exc.errors()[0]
    field = str(error["loc"][0]) if error["loc"] else ""
    what = "Usually held" if field == "hold_s" else labels.exercise_label(field)
    return f"{what}: {error['msg']}"


def _picked[E: StrEnum](choices: type[E], value: str) -> E | None:
    """A filter from the address, or None if it's empty or not one of ours."""
    return choices(value) if value in choices else None


@router.get("/exercises")
async def exercises_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    q: Annotated[str, Query(max_length=100)] = "",
    kind: str = "",
    category: str = "",
    muscle: str = "",
    equipment: str = "",
    level: str = "",
    source: str = "",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    """The library of exercises and yoga poses with the user's own, searched and filtered."""
    filters = exercises.ExerciseFilters(
        q=q.strip(),
        kind=_picked(ExerciseKind, kind),
        category=_picked(ExerciseCategory, category),
        muscle=_picked(Muscle, muscle),
        equipment=_picked(Equipment, equipment),
        level=_picked(ExerciseLevel, level),
        source=_picked(ExerciseSource, source),
    )
    query = {name: str(value) for name, value in vars(filters).items() if value}
    size = EXERCISES_PER_PAGE
    offset = (page - 1) * size
    result = await exercises.find(session, user.id, filters, size, offset, last_page=True)
    page = min(page, max(1, -(-result.total // size)))  # the one it gave, for an old link
    return render(
        request,
        "_exercises_partial.html" if _is_htmx(request) else "exercises.html",
        user,
        result=result,
        filters=filters,
        query=query,
        page=page,
        per_page=size,
        page_url=lambda n: "/exercises?" + urlencode({**query, "page": n}),
        **EXERCISE_CHOICES,
    )


def _new_exercise_page(
    request: Request, user: User, kind: ExerciseKind, error: str = "", form: Any = None
) -> Response:
    return render(
        request,
        "exercise_new.html",
        user,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        kind=kind,
        error=error,
        form=form,
        **EXERCISE_CHOICES,
    )


@router.get("/exercises/new")
async def new_exercise(request: Request, user: WebUser, kind: str = "") -> Response:
    picked = _picked(ExerciseKind, kind) or ExerciseKind.exercise
    return _new_exercise_page(request, user, picked)


@router.post("/exercises", dependencies=[CSRFChecked])
async def add_exercise(
    request: Request, session: SessionDep, user: WebUser, form: Annotated[ExerciseForm, Form()]
) -> Response:
    try:
        values = form.values(form.kind) | {"kind": form.kind, "client_id": form.client_id or None}
        item, _ = await exercises.create(session, user.id, ExerciseCreate.model_validate(values))
    except ValidationError as exc:
        return _new_exercise_page(request, user, form.kind, _exercise_error(exc), form)
    except exercises.ExerciseError as exc:
        return _new_exercise_page(request, user, form.kind, str(exc), form)
    return redirect(f"/exercises/{item.id}", "exercise_added")


async def _exercise(session: SessionDep, user: User, exercise_id: uuid.UUID) -> ExercisePublic:
    item = await exercises.get(session, user.id, exercise_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Exercise not found")
    return item


LATELY = 5  # the last workouts with an exercise, on its page


def _progress_chart(progress: ExerciseProgress, units: str) -> tuple[str, charts.LineChart] | None:
    """What to follow an exercise by, and its line: the estimated one-rep max if it's done with
    a weight, else the heaviest, the longest, or the most reps, whichever most days have."""

    def weight(kg: float, digits: int = 2) -> str:
        return f"{charts.load(kg, units, digits)} {charts.measurement_unit('mass', units)}"

    choices: list[tuple[str, str, Callable[[float], str]]] = [
        ("Estimated one-rep max", "one_rep_max_kg", lambda kg: weight(kg, 1)),
        ("Heaviest set", "heaviest_kg", weight),
        ("Longest set", "longest_s", charts.duration),
        ("Most reps in a set", "most_reps", lambda reps: f"{reps:.0f}"),
    ]
    found = []
    for title, field, fmt in choices:
        points = [
            (datetime.combine(d.done_on, datetime.min.time(), UTC), float(value))
            for d in progress.days
            if (value := getattr(d, field)) is not None
        ]
        found.append((title, points, fmt))
    title, points, fmt = max(found, key=lambda one: len(one[1]))  # the first of equals
    if len(points) < 2:
        return None  # a line needs two days
    chart = charts.line_chart(points, fmt, lambda t: t.strftime("%-d %b %Y"))
    return (title, chart) if chart else None


async def _exercise_page(
    request: Request,
    session: SessionDep,
    user: User,
    item: ExercisePublic,
    error: str = "",
    form: Any = None,
) -> Response:
    done = await workouts.find(
        session, user.id, workouts.WorkoutFilters(exercise_id=item.id), LATELY
    )
    progress = await workout_progress.progress(session, user.id, item.id) if done.total else None
    return render(
        request,
        "exercise.html",
        user,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        item=item,
        kind=item.kind,
        done=done,
        progress=progress,
        progress_chart=_progress_chart(progress, user.units) if progress else None,
        error=error,
        form=form,
        **EXERCISE_CHOICES,
    )


@router.get("/exercises/{exercise_id}")
async def exercise_page(
    request: Request, session: SessionDep, user: WebUser, exercise_id: uuid.UUID
) -> Response:
    item = await _exercise(session, user, exercise_id)
    return await _exercise_page(request, session, user, item)


@router.post("/exercises/{exercise_id}", dependencies=[CSRFChecked])
async def save_exercise(
    request: Request,
    session: SessionDep,
    user: WebUser,
    exercise_id: uuid.UUID,
    form: Annotated[ExerciseForm, Form()],
) -> Response:
    """Change one: a library item becomes the user's version of it."""
    item = await _exercise(session, user, exercise_id)
    try:
        changes = ExerciseUpdate.model_validate(form.values(item.kind, item))
        await exercises.update(session, user.id, exercise_id, changes)
    except ValidationError as exc:
        return await _exercise_page(request, session, user, item, _exercise_error(exc), form)
    except exercises.ExerciseError as exc:
        return await _exercise_page(request, session, user, item, str(exc), form)
    return redirect(f"/exercises/{exercise_id}", "exercise_saved")


@router.post("/exercises/{exercise_id}/delete", dependencies=[CSRFChecked])
async def delete_exercise(session: SessionDep, user: WebUser, exercise_id: uuid.UUID) -> Response:
    """Delete one of theirs, or their changes to a library item."""
    item = await _exercise(session, user, exercise_id)
    await exercises.delete(session, user.id, exercise_id)
    if item.source == ExerciseSource.own:
        return redirect("/exercises", "exercise_deleted")
    return redirect(f"/exercises/{exercise_id}", "exercise_reset")


# --- Workouts logged by hand --------------------------------------------------------


WORKOUTS_PER_PAGE = 20
FOUND_PER_PAGE = 20  # exercises to pick from, on the page that adds one
SPARE_SETS = 3  # empty rows under an entry's sets, to add more
WORKOUT_LIMITS = {
    "workout_name_max": workout_model.NAME_MAX,
    "note_max": workout_model.NOTE_MAX,
    "entry_note_max": workout_model.ENTRY_NOTE_MAX,
    "reps_max": workout_model.REPS_MAX,
    "duration_max": workout_model.DURATION_MAX_S,
    "spare_sets": SPARE_SETS,
    "sets_max": workout_model.SETS_MAX,
}


class WorkoutForm(BaseModel):
    name: str = ""
    done_on: str = ""
    note: str = ""
    activity_id: str = ""  # only when it's added, as is the next
    routine_id: str = ""
    client_id: str = ""

    def values(self) -> dict[str, Any]:
        """What it says, as the API takes it. Browsers send CRLF, which would count twice."""
        return {
            "name": self.name,
            "done_on": self.done_on.strip() or None,
            "note": self.note.replace("\r\n", "\n"),
        }


class EntryForm(BaseModel):
    """An entry's sets, a row each (three lists as long as each other), and its note."""

    reps: list[str] = Field(default_factory=list)
    weight: list[str] = Field(default_factory=list)  # in `units`
    duration_s: list[str] = Field(default_factory=list)
    note: str = ""
    units: str = ""  # what the form showed its weights in: the user's may have changed since

    def typed_in(self, units: str) -> str:
        """The units its weights are in (`units` if it doesn't say)."""
        return self.units if self.units in set(Units) else units

    def rows(self) -> list[tuple[str, str, str]]:
        return [
            (reps.strip(), weight.strip(), duration.strip())
            for reps, weight, duration in zip_longest(
                self.reps, self.weight, self.duration_s, fillvalue=""
            )
        ]

    def entry(self, now: WorkoutEntryPublic, units: str) -> WorkoutEntryIn:
        """What it says, leaving out empty rows. A weight that's still as it was shown stays
        exactly what it was (`now`): what's shown is rounded, and may be in pounds. Raises
        WorkoutError."""
        sets = []
        for place, (reps, weight, duration) in enumerate(self.rows()):
            if not (reps or weight or duration):
                continue
            was = now.sets[place].weight_kg if place < len(now.sets) else None
            try:
                kg = None
                if weight:
                    same = was is not None and weight == charts.load(was, units)
                    kg = was if same else charts.stored_load(float(weight), units)
                sets.append(
                    WorkoutSet.model_validate(
                        {"reps": reps or None, "weight_kg": kg, "duration_s": duration or None}
                    )
                )
            except ValidationError as exc:
                raise workouts.WorkoutError(
                    f"Set {place + 1}: {_workout_error(exc, units)}"
                ) from None
            except ValueError:
                raise workouts.WorkoutError(
                    f"Set {place + 1}: the weight isn't a number."
                ) from None
        try:
            return WorkoutEntryIn.model_validate(
                {
                    "exercise_id": now.exercise_id,
                    "sets": sets,
                    "note": self.note.replace("\r\n", "\n"),
                }
            )
        except ValidationError as exc:
            raise workouts.WorkoutError(_workout_error(exc, units)) from None


def _workout_error(exc: ValidationError, units: str = "") -> str:
    """A form's validation error, as one message naming the field."""
    error = exc.errors()[0]
    field = str(error["loc"][0]) if error["loc"] else ""
    if field == "weight_kg":  # its message would be in kg, whatever was typed
        most = charts.load(workout_model.WEIGHT_MAX_KG, units)
        return f"the weight is from 0 to {most} {charts.measurement_unit('mass', units)}."
    words = {
        "done_on": "Date: ",
        "routine_id": "Routine: ",
        "workout_id": "Workout: ",
        "duration_s": "seconds: ",
        "reps": "reps: ",
    }
    what = words.get(field, f"{field.capitalize()}: " if field else "")
    return what + str(error["msg"]).removeprefix("Value error, ")


@router.get("/workouts")
async def workouts_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    exercise: str = "",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    """The user's workouts, latest first; with `exercise`, those with it in."""
    only = None
    if exercise:
        try:
            only = await exercises.get(session, user.id, uuid.UUID(exercise))
        except ValueError:
            only = None
    filters = workouts.WorkoutFilters(exercise_id=only.id if only else None)
    size = WORKOUTS_PER_PAGE
    result = await workouts.find(session, user.id, filters, size, (page - 1) * size, last_page=True)
    query = {"exercise": str(only.id)} if only else {}
    pages = max(1, -(-result.total // size))
    return render(
        request,
        "workouts.html",
        user,
        result=result,
        only=only,
        page=min(page, pages),
        pages=pages,
        page_url=lambda n: "/workouts?" + urlencode({**query, "page": n}),
    )


WORKOUT_METRICS = {
    "volume": ("Volume", "volume_kg"),
    "sets": ("Sets", "sets"),
    "reps": ("Reps", "reps"),
    "time": ("Time", "duration_s"),
    "workouts": ("Workouts", "workouts"),
}
MOST_BARS = 260  # on a workout totals chart: a mistyped year could ask for thousands


@router.get("/workouts/totals")
async def workout_totals_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    period: str = "",
    metric: str = "",
    muscle: str = "",
    exercise: str = "",
    span: str = "",
) -> Response:
    """What logged workouts add up to, by period, muscle and exercise. Anything that isn't a
    choice is as if it were left out."""
    per = _picked(Period, period) or Period.week
    metric = metric if metric in WORKOUT_METRICS else "volume"
    worked = _picked(Muscle, muscle)
    today = server_time.today(user.time_zone)
    window = DEFAULT_SPAN.get(per) if span != "all" else None
    first = today - window if window else None
    only = None
    try:
        only = uuid.UUID(exercise) if exercise else None
    except ValueError:
        only = None
    item = await exercises.get(session, user.id, only) if only else None
    only_name = item.name if item else ""
    if only and item is None:  # deleted, if it was ever logged: else it's no choice
        filters = workouts.WorkoutFilters(exercise_id=only)
        past = (await workouts.find(session, user.id, filters, 1)).items
        only_name = next(
            (e.name for w in past for e in reversed(w.entries) if e.exercise_id == only), ""
        )
        only = only if past else None
    totals = await workout_progress.totals(
        session,
        user.id,
        per,
        workout_progress.TotalsFilters(first=first, exercise_id=only, muscle=worked),
        user.week_start,
    )
    label, field = WORKOUT_METRICS[metric]

    def fmt(value: float) -> str:
        if metric == "volume":
            return charts.volume(value, user.units)
        return charts.duration(int(value)) if metric == "time" else f"{value:,.0f}"

    chart = chart_from = None
    values = {b.start: float(getattr(b, field)) for b in totals.buckets if getattr(b, field)}
    if values:
        days = {Period.week: 7, Period.month: 30, Period.year: 365}[per]
        window = timedelta(days=days * MOST_BARS)
        # To today, or to the last there was: if that's further back than the chart goes, or
        # after today (logged before the user moved to a time zone that's behind).
        latest = max(values)
        until = max(today, latest) if latest >= today - window else latest
        since = max(min(values), until - window) if until - date.min > window else min(values)
        chart_from = since if since > min(values) else None
        first_day = WeekStart(user.week_start).weekday
        points = charts.fill_periods(values, per.value, since, until, first_day)
        chart = charts.bar_chart(points, per.value, fmt, bar_width=_bar_width(per))
    return render(
        request,
        "workout_totals.html",
        user,
        totals=totals,
        chart=chart,
        fmt=fmt,
        metric=metric,
        metric_label=label,
        metrics={key: name for key, (name, _) in WORKOUT_METRICS.items()},
        period=per.value,
        periods=[p.value for p in Period],
        muscles=list(Muscle),
        muscle=worked,
        only=only,
        only_name=only_name,
        chart_from=chart_from,
        only_there=item is not None,
        only_attribution=item.attribution if item else None,
        span="all" if span == "all" else "default",
        total_url=lambda **changes: (
            "/workouts/totals?"
            + urlencode(
                {
                    key: value
                    for key, value in {
                        "period": per.value,
                        "metric": metric,
                        "muscle": worked.value if worked else "",
                        "exercise": str(only) if only else "",
                        "span": "all" if span == "all" else "",
                        **changes,
                    }.items()
                    if value
                }
            )
        ),
    )


async def _new_workout_page(
    request: Request,
    session: SessionDep,
    user: User,
    activity_id: str,
    error: str = "",
    form: WorkoutForm | None = None,
    routine_id: str = "",
) -> Response:
    """The form to log one, for an activity if there's one with this id. On an error the form
    comes back as it was given, whatever became of the activity."""
    activity = logged = None
    if activity_id:
        try:
            activity = await activities.get_activity(session, user.id, uuid.UUID(activity_id))
        except ValueError:
            activity = None
        if activity is None and not error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Activity not found")
        if activity is None:
            error = "That activity isn't here any more. You can log this on its own."
        else:
            logged = await workouts.for_activity(session, user.id, activity.id)
            if logged and not error:
                return redirect(f"/workouts/{logged.id}")  # that's the one to change
    if activity and not routine_id:  # the one for the preset it was renamed with
        routine_id = str(await rotation.routine_for(session, user, activity) or "")
    day = await workouts.activity_day(session, user.id, activity) if activity else None
    today = server_time.today(user.time_zone)
    return render(
        request,
        "workout_new.html",
        user,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        activity=activity,
        logged=logged,
        routines=await routines.choices(session, user.id),
        routine_id=routine_id,
        day=min(day or today, today),
        today=today,
        error=error,
        form=form,
        **WORKOUT_LIMITS,
    )


@router.get("/workouts/new")
async def new_workout(
    request: Request,
    session: SessionDep,
    user: WebUser,
    activity_id: str = "",
    routine_id: str = "",
) -> Response:
    """To log one. `routine_id`: a routine to have picked already."""
    return await _new_workout_page(request, session, user, activity_id, routine_id=routine_id)


@router.post("/workouts", dependencies=[CSRFChecked])
async def add_workout(
    request: Request, session: SessionDep, user: WebUser, form: Annotated[WorkoutForm, Form()]
) -> Response:
    try:
        values = form.values() | {
            "activity_id": form.activity_id or None,
            "routine_id": form.routine_id or None,
            "client_id": form.client_id or None,
        }
        workout, _ = await workouts.create(session, user.id, WorkoutCreate.model_validate(values))
    except (ValidationError, workouts.WorkoutError) as exc:
        error = _workout_error(exc) if isinstance(exc, ValidationError) else str(exc)
        return await _new_workout_page(request, session, user, form.activity_id, error, form)
    done = "workout_from_routine" if form.routine_id and workout.entries else "workout_added"
    return redirect(f"/workouts/{workout.id}", done)


async def _workout(session: SessionDep, user: User, workout_id: uuid.UUID) -> WorkoutPublic:
    workout = await workouts.get(session, user.id, workout_id)
    if workout is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")
    return workout


async def _workout_page(
    request: Request,
    session: SessionDep,
    user: User,
    workout: WorkoutPublic,
    error: str = "",
    form: WorkoutForm | None = None,
    entry_error: tuple[uuid.UUID, str, EntryForm] | None = None,
) -> Response:
    """A workout and its entries, each with a form for its sets. On an error: the details'
    `form` as given, or an entry's (its id, the error and its form)."""
    activity = None
    if workout.activity_id:
        activity = await activities.get_activity(session, user.id, workout.activity_id)
    return render(
        request,
        "workout.html",
        user,
        status_code=(status.HTTP_400_BAD_REQUEST if error or entry_error else status.HTTP_200_OK),
        workout=workout,
        activity=activity,
        today=server_time.today(user.time_zone),
        error=error,
        form=form,
        entry_error=entry_error,
        **WORKOUT_LIMITS,
    )


@router.get("/workouts/{workout_id}")
async def workout_page(
    request: Request, session: SessionDep, user: WebUser, workout_id: uuid.UUID
) -> Response:
    return await _workout_page(request, session, user, await _workout(session, user, workout_id))


@router.post("/workouts/{workout_id}", dependencies=[CSRFChecked])
async def save_workout(
    request: Request,
    session: SessionDep,
    user: WebUser,
    workout_id: uuid.UUID,
    form: Annotated[WorkoutForm, Form()],
) -> Response:
    """Its name, date and note."""
    workout = await _workout(session, user, workout_id)
    try:
        await workouts.update(
            session, user.id, workout_id, WorkoutUpdate.model_validate(form.values())
        )
    except (ValidationError, workouts.WorkoutError) as exc:
        error = _workout_error(exc) if isinstance(exc, ValidationError) else str(exc)
        return await _workout_page(request, session, user, workout, error, form)
    return redirect(f"/workouts/{workout_id}", "workout_saved")


@router.post("/workouts/{workout_id}/delete", dependencies=[CSRFChecked])
async def delete_workout(session: SessionDep, user: WebUser, workout_id: uuid.UUID) -> Response:
    if not await workouts.remove(session, user.id, workout_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")
    return redirect("/workouts", "workout_deleted")


async def _pick_page(
    request: Request,
    session: SessionDep,
    user: User,
    base: str,
    owner_name: str,
    q: str,
    kind: str,
    page: int,
) -> Response:
    """Find an exercise or a pose to add to the workout or routine at `base`."""
    filters = exercises.ExerciseFilters(q=q.strip(), kind=_picked(ExerciseKind, kind))
    size = FOUND_PER_PAGE
    result = await exercises.find(
        session, user.id, filters, size, (page - 1) * size, last_page=True
    )
    query = {name: str(value) for name, value in vars(filters).items() if value}
    pages = max(1, -(-result.total // size))
    return render(
        request,
        "_workout_pick.html" if _is_htmx(request) else "workout_add.html",
        user,
        base=base,
        owner_name=owner_name,
        result=result,
        filters=filters,
        page=min(page, pages),
        pages=pages,
        page_url=lambda n: f"{base}/add?" + urlencode({**query, "page": n}),
        exercise_words=labels.exercise_labels(),
    )


@router.get("/workouts/{workout_id}/add")
async def pick_exercise(
    request: Request,
    session: SessionDep,
    user: WebUser,
    workout_id: uuid.UUID,
    q: Annotated[str, Query(max_length=100)] = "",
    kind: str = "",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    """Find an exercise or a pose to add to a workout."""
    name = (await _workout(session, user, workout_id)).name or "Workout"
    base = f"/workouts/{workout_id}"
    return await _pick_page(request, session, user, base, name, q, kind, page)


@router.post("/workouts/{workout_id}/entries", dependencies=[CSRFChecked])
async def add_entry(
    session: SessionDep,
    user: WebUser,
    workout_id: uuid.UUID,
    exercise_id: Annotated[uuid.UUID, Form()],
    entry_id: Annotated[uuid.UUID, Form()],
) -> Response:
    """Add an exercise at the end. `entry_id`, new for each page, makes a second click add
    nothing."""
    page = f"/workouts/{workout_id}"
    try:
        new = WorkoutEntryIn(exercise_id=exercise_id)
        added = await workouts.add_entry(session, user.id, workout_id, new, entry_id)
    except workouts.WorkoutError:
        return redirect(page, "workout_entry_refused")
    if not added:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")
    return redirect(page, _anchor=f"entry-{entry_id}")


@router.post("/workouts/{workout_id}/entries/{entry_id}", dependencies=[CSRFChecked])
async def save_entry(
    request: Request,
    session: SessionDep,
    user: WebUser,
    workout_id: uuid.UUID,
    entry_id: uuid.UUID,
    form: Annotated[EntryForm, Form()],
) -> Response:
    """Its sets and note, as the form has them."""
    workout = await _workout(session, user, workout_id)
    entry = next((e for e in workout.entries if e.id == entry_id), None)
    if entry is None:
        return redirect(f"/workouts/{workout_id}", "workout_entry_gone")
    try:
        given = form.entry(entry, form.typed_in(user.units))
    except workouts.WorkoutError as error:
        return await _workout_page(
            request, session, user, workout, entry_error=(entry_id, str(error), form)
        )
    if not await workouts.change_entry(
        session, user.id, workout_id, entry_id, sets=given.sets, note=given.note
    ):
        return redirect(f"/workouts/{workout_id}", "workout_entry_gone")
    return redirect(f"/workouts/{workout_id}", "workout_saved", _anchor=f"entry-{entry_id}")


@router.post("/workouts/{workout_id}/entries/{entry_id}/{change}", dependencies=[CSRFChecked])
async def move_or_remove_entry(
    session: SessionDep,
    user: WebUser,
    workout_id: uuid.UUID,
    entry_id: uuid.UUID,
    change: Literal["up", "delete"],
) -> Response:
    done = await workouts.change_entry(
        session, user.id, workout_id, entry_id, up=change == "up", drop=change == "delete"
    )
    if not done:
        await _workout(session, user, workout_id)  # a 404 if it's the workout that isn't there
        return redirect(f"/workouts/{workout_id}", "workout_entry_gone")
    anchor = f"entry-{entry_id}" if change == "up" else None
    return redirect(f"/workouts/{workout_id}", _anchor=anchor)


# --- Routines -----------------------------------------------------------------------


ROUTINE_LIMITS = WORKOUT_LIMITS | {"sets_max": routine_model.SETS_MAX}


class RoutineForm(BaseModel):
    name: str = ""
    note: str = ""
    client_id: str = ""  # only when it's added, as is the next
    workout_id: str = ""

    def values(self) -> dict[str, Any]:
        """What it says, as the API takes it. Browsers send CRLF, which would count twice."""
        return {"name": self.name, "note": self.note.replace("\r\n", "\n")}


def _routine_error(exc: ValidationError | routines.RoutineError) -> str:
    return _workout_error(exc) if isinstance(exc, ValidationError) else str(exc)


@router.get("/routines")
async def routines_page(request: Request, session: SessionDep, user: WebUser) -> Response:
    found = await routines.find(session, user.id)
    return render(
        request,
        "routines.html",
        user,
        own=[r for r in found if r.source is RoutineSource.own],
        library=[r for r in found if r.source is RoutineSource.library],
    )


async def _new_routine_page(
    request: Request,
    session: SessionDep,
    user: User,
    workout_id: str,
    error: str = "",
    form: RoutineForm | None = None,
) -> Response:
    """The form to add one, from a workout if there's one with this id. On an error the form
    comes back as it was given, whatever became of the workout."""
    workout = None
    if workout_id:
        try:
            workout = await workouts.get(session, user.id, uuid.UUID(workout_id))
        except ValueError:
            workout = None
        if workout is None and not error:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Workout not found")
        if workout is None:
            error = "That workout isn't here any more. You can add a routine without it."
    return render(
        request,
        "routine_new.html",
        user,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        workout=workout,
        error=error,
        form=form,
        **ROUTINE_LIMITS,
    )


@router.get("/routines/new")
async def new_routine(
    request: Request, session: SessionDep, user: WebUser, workout_id: str = ""
) -> Response:
    """To add one. `workout_id`: a workout to save as one."""
    return await _new_routine_page(request, session, user, workout_id)


@router.post("/routines", dependencies=[CSRFChecked])
async def add_routine(
    request: Request, session: SessionDep, user: WebUser, form: Annotated[RoutineForm, Form()]
) -> Response:
    try:
        values = form.values() | {
            "client_id": form.client_id or None,
            "workout_id": form.workout_id or None,
        }
        routine, _ = await routines.create(session, user.id, RoutineCreate.model_validate(values))
    except (ValidationError, routines.RoutineError) as exc:
        error = _routine_error(exc)
        return await _new_routine_page(request, session, user, form.workout_id, error, form)
    done = "routine_from_workout" if form.workout_id else "routine_added"
    return redirect(f"/routines/{routine.id}", done)


async def _routine(session: SessionDep, user: User, routine_id: uuid.UUID) -> RoutinePublic:
    routine = await routines.get(session, user.id, routine_id)
    if routine is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Routine not found")
    return routine


async def _own_routine(session: SessionDep, user: User, routine_id: uuid.UUID) -> RoutinePublic:
    """One that can be changed: the pages offer it only for these."""
    routine = await _routine(session, user, routine_id)
    if routine.source is RoutineSource.library:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, routines.BUILT_IN)
    return routine


async def _routine_page(
    request: Request,
    session: SessionDep,
    user: User,
    routine: RoutinePublic,
    error: str = "",
    form: RoutineForm | None = None,
    entry_error: tuple[uuid.UUID, str, EntryForm] | None = None,
) -> Response:
    """As `_workout_page`, for a routine."""
    return render(
        request,
        "routine.html",
        user,
        status_code=(status.HTTP_400_BAD_REQUEST if error or entry_error else status.HTTP_200_OK),
        routine=routine,
        error=error,
        form=form,
        entry_error=entry_error,
        **ROUTINE_LIMITS,
    )


@router.get("/routines/{routine_id}")
async def routine_page(
    request: Request, session: SessionDep, user: WebUser, routine_id: uuid.UUID
) -> Response:
    return await _routine_page(request, session, user, await _routine(session, user, routine_id))


@router.post("/routines/{routine_id}", dependencies=[CSRFChecked])
async def save_routine(
    request: Request,
    session: SessionDep,
    user: WebUser,
    routine_id: uuid.UUID,
    form: Annotated[RoutineForm, Form()],
) -> Response:
    """Its name and note."""
    routine = await _own_routine(session, user, routine_id)
    try:
        saved = await routines.update(
            session, user.id, routine_id, RoutineUpdate.model_validate(form.values())
        )
    except (ValidationError, routines.RoutineError) as exc:
        return await _routine_page(request, session, user, routine, _routine_error(exc), form)
    if saved is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Routine not found")
    return redirect(f"/routines/{routine_id}", "routine_saved")


@router.post("/routines/{routine_id}/copy", dependencies=[CSRFChecked])
async def copy_routine(
    session: SessionDep,
    user: WebUser,
    routine_id: uuid.UUID,
    client_id: Annotated[str, Form(min_length=1, max_length=workout_model.CLIENT_ID_MAX)],
) -> Response:
    """The user's own copy of a built-in one, to change."""
    routine = await _routine(session, user, routine_id)
    try:
        new = RoutineCreate.model_validate(routine.model_dump() | {"client_id": client_id})
        copy, _ = await routines.create(session, user.id, new)
    except routines.RoutineError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    return redirect(f"/routines/{copy.id}", "routine_copied")


@router.post("/routines/{routine_id}/delete", dependencies=[CSRFChecked])
async def delete_routine(session: SessionDep, user: WebUser, routine_id: uuid.UUID) -> Response:
    await _own_routine(session, user, routine_id)
    if not await routines.remove(session, user.id, routine_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Routine not found")
    return redirect("/routines", "routine_deleted")


@router.get("/routines/{routine_id}/add")
async def pick_routine_exercise(
    request: Request,
    session: SessionDep,
    user: WebUser,
    routine_id: uuid.UUID,
    q: Annotated[str, Query(max_length=100)] = "",
    kind: str = "",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> Response:
    """Find an exercise or a pose to add to a routine."""
    name = (await _own_routine(session, user, routine_id)).name
    base = f"/routines/{routine_id}"
    return await _pick_page(request, session, user, base, name, q, kind, page)


@router.post("/routines/{routine_id}/entries", dependencies=[CSRFChecked])
async def add_routine_entry(
    session: SessionDep,
    user: WebUser,
    routine_id: uuid.UUID,
    exercise_id: Annotated[uuid.UUID, Form()],
    entry_id: Annotated[uuid.UUID, Form()],
) -> Response:
    """Add an exercise at the end. `entry_id`, new for each page, makes a second click add
    nothing."""
    page = f"/routines/{routine_id}"
    try:
        new = RoutineEntryIn(exercise_id=exercise_id)
        added = await routines.add_entry(session, user.id, routine_id, new, entry_id)
    except routines.RoutineError:
        return redirect(page, "routine_entry_refused")
    if not added:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Routine not found")
    return redirect(page, _anchor=f"entry-{entry_id}")


@router.post("/routines/{routine_id}/entries/{entry_id}", dependencies=[CSRFChecked])
async def save_routine_entry(
    request: Request,
    session: SessionDep,
    user: WebUser,
    routine_id: uuid.UUID,
    entry_id: uuid.UUID,
    form: Annotated[EntryForm, Form()],
) -> Response:
    """Its sets and note, as the form has them."""
    page = f"/routines/{routine_id}"
    routine = await _own_routine(session, user, routine_id)
    entry = next((e for e in routine.entries if e.id == entry_id), None)
    if entry is None:
        return redirect(page, "routine_entry_gone")
    try:
        given = form.entry(entry, form.typed_in(user.units))
        if len(given.sets) > routine_model.SETS_MAX:
            raise workouts.WorkoutError(f"At most {routine_model.SETS_MAX} sets.")
    except workouts.WorkoutError as error:
        return await _routine_page(
            request, session, user, routine, entry_error=(entry_id, str(error), form)
        )
    if not await routines.change_entry(
        session, user.id, routine_id, entry_id, sets=given.sets, note=given.note
    ):
        return redirect(page, "routine_entry_gone")
    return redirect(page, "routine_saved", _anchor=f"entry-{entry_id}")


@router.post("/routines/{routine_id}/entries/{entry_id}/{change}", dependencies=[CSRFChecked])
async def move_or_remove_routine_entry(
    session: SessionDep,
    user: WebUser,
    routine_id: uuid.UUID,
    entry_id: uuid.UUID,
    change: Literal["up", "delete"],
) -> Response:
    await _own_routine(session, user, routine_id)
    done = await routines.change_entry(
        session, user.id, routine_id, entry_id, up=change == "up", drop=change == "delete"
    )
    if not done:
        return redirect(f"/routines/{routine_id}", "routine_entry_gone")
    anchor = f"entry-{entry_id}" if change == "up" else None
    return redirect(f"/routines/{routine_id}", _anchor=anchor)


# --- Injuries -----------------------------------------------------------------------


# Suggestions for "where"; anything else can be typed.
BODY_PARTS = (
    "Ankle", "Achilles", "Back", "Calf", "Elbow", "Foot", "Groin", "Hamstring", "Hip", "Knee",
    "Neck", "Quad", "Shin", "Shoulder", "Wrist",
)  # fmt: skip
INJURY_LIMITS = {
    "injury_name_max": injury_model.NAME_MAX,
    "body_part_max": injury_model.BODY_PART_MAX,
    "note_max": injury_model.NOTE_MAX,
    "pain_max": injury_model.PAIN_MAX,
    "feelings": list(Feeling),
    "sides": list(Side),
    "body_parts": BODY_PARTS,
}


def _form_date(value: str, what: str) -> date | None:
    """A date field ("" for none). Raises InjuryError."""
    if not value.strip():
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise injuries.InjuryError(f"{what} isn't a date (yyyy-mm-dd).") from None


def _invalid(exc: ValidationError) -> injuries.InjuryError:
    """A form's validation error, as one message."""
    msg = str(exc.errors()[0].get("msg", "Invalid value."))
    return injuries.InjuryError(msg.removeprefix("Value error, "))


async def _owned_injury(session: SessionDep, user: User, injury_id: uuid.UUID) -> Injury:
    injury = await injuries.get(session, user.id, injury_id)
    if injury is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Injury not found")
    return injury


async def _injuries_page(
    request: Request,
    session: SessionDep,
    user: User,
    error: str | None = None,
    form: dict[str, str] | None = None,
) -> Response:
    """Your injuries, current ones first, and a form to add one (`form`: as given on an error)."""
    return render(
        request,
        "injuries.html",
        user,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        injuries=await injuries.list_injuries(session, user.id),
        injury_max=injuries.MAX_PER_USER,
        injury_error=error,
        form=form or {},
        **INJURY_LIMITS,
    )


@router.get("/injuries")
async def injuries_page(request: Request, session: SessionDep, user: WebUser) -> Response:
    return await _injuries_page(request, session, user)


@router.post("/injuries", dependencies=[CSRFChecked])
async def add_injury(
    request: Request,
    session: SessionDep,
    user: WebUser,
    name: Annotated[str, Form()] = "",
    body_part: Annotated[str, Form()] = "",
    side: Annotated[str, Form()] = "",
    started_on: Annotated[str, Form()] = "",
    ended_on: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
) -> Response:
    form = {"name": name, "body_part": body_part, "side": side, "started_on": started_on,
            "ended_on": ended_on, "note": note}  # fmt: skip
    try:
        start = _form_date(started_on, "The start")
        try:
            body = InjuryCreate.model_validate(
                {
                    "name": name,
                    "body_part": body_part or None,
                    "side": side or None,
                    "started_on": start or server_time.today(user.time_zone),
                    "ended_on": _form_date(ended_on, "The end"),
                    "note": note or None,
                }
            )
        except ValidationError as exc:
            raise _invalid(exc) from None
        injury, _ = await injuries.create(session, user.id, body)
    except injuries.InjuryError as error:
        return await _injuries_page(request, session, user, str(error), form)
    return redirect(f"/injuries/{injury.id}", "injury_added")


async def _injury_page(
    request: Request,
    session: SessionDep,
    user: User,
    injury: Injury,
    error: str | None = None,
    check_in_error: str | None = None,
    form: dict[str, str] | None = None,
    sport: str = "",
    preset: str = "",
) -> Response:
    """An injury: its course (check-ins beside each day's activities, which `sport` and
    `preset` narrow), a check-in form, and its details to edit (`form`: as given on an
    error)."""
    details = await injuries.detail(session, injury)
    activities_from, _ = injuries.activities_from(
        injury, injuries.last_check_in(details), server_time.today(user.time_zone)
    )
    return render(
        request,
        "injury.html",
        user,
        app_link=await app_links.for_user(
            session, request, user.id, app_links.Page.injury, injury.id
        ),
        status_code=status.HTTP_400_BAD_REQUEST if error or check_in_error else status.HTTP_200_OK,
        injury=details,
        course=await injuries.course(
            session,
            injury,
            (sport,) if sport else (),
            (preset,) if preset else None,
            details=details,
        ),
        course_sports=await injuries.course_sports(session, injury, details),
        course_presets=presets.ordered(user),
        course_filters={"sport": sport, "preset": preset},
        course_days=injuries.COURSE_DAYS,
        # Set when the course leaves out activities from the injury's first days.
        activities_from=activities_from if activities_from > injury.started_on else None,
        has_rotation=bool(rotation.rules(user).days),
        injury_error=error,
        check_in_error=check_in_error,
        form=form or {},
        **INJURY_LIMITS,
    )


@router.get("/injuries/{injury_id}")
async def injury_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    injury_id: uuid.UUID,
    sport: str = "",
    preset: str = "",
) -> Response:
    """`sport` and `preset` narrow the activities its course shows (check-ins all stay)."""
    injury = await _owned_injury(session, user, injury_id)
    return await _injury_page(request, session, user, injury, sport=sport, preset=preset)


@router.post("/injuries/{injury_id}", dependencies=[CSRFChecked])
async def save_injury(
    request: Request,
    session: SessionDep,
    user: WebUser,
    injury_id: uuid.UUID,
    name: Annotated[str, Form()] = "",
    body_part: Annotated[str, Form()] = "",
    side: Annotated[str, Form()] = "",
    started_on: Annotated[str, Form()] = "",
    ended_on: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
) -> Response:
    """Replace its details (a blank end: it's still going)."""
    injury = await _owned_injury(session, user, injury_id)
    form = {"name": name, "body_part": body_part, "side": side, "started_on": started_on,
            "ended_on": ended_on, "note": note}  # fmt: skip
    try:
        start = _form_date(started_on, "The start")
        if start is None:
            raise injuries.InjuryError("Say when it started.")
        try:
            changes = InjuryUpdate.model_validate(
                {
                    "name": name,
                    "body_part": body_part,
                    "side": side or None,
                    "started_on": start,
                    "ended_on": _form_date(ended_on, "The end"),
                    "note": note,
                }
            )
        except ValidationError as exc:
            raise _invalid(exc) from None
        await injuries.update(session, injury, changes)
    except injuries.InjuryError as error:
        await session.refresh(injury)
        return await _injury_page(request, session, user, injury, error=str(error), form=form)
    return redirect(f"/injuries/{injury.id}", "injury_saved")


@router.post("/injuries/{injury_id}/over", dependencies=[CSRFChecked])
async def injury_over(session: SessionDep, user: WebUser, injury_id: uuid.UUID) -> Response:
    """It's over today."""
    injury = await _owned_injury(session, user, injury_id)
    await injuries.update(session, injury, InjuryUpdate(ended_on=server_time.today(user.time_zone)))
    return redirect(f"/injuries/{injury.id}", "injury_over")


@router.post("/injuries/{injury_id}/delete", dependencies=[CSRFChecked])
async def delete_injury(session: SessionDep, user: WebUser, injury_id: uuid.UUID) -> Response:
    await injuries.delete(session, await _owned_injury(session, user, injury_id))
    return redirect("/injuries", "injury_deleted")


@router.post("/injuries/{injury_id}/check-ins", dependencies=[CSRFChecked])
async def add_check_in(
    request: Request,
    session: SessionDep,
    user: WebUser,
    injury_id: uuid.UUID,
    checked_on: Annotated[str, Form()] = "",
    pain: Annotated[str, Form()] = "",
    feeling: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
) -> Response:
    injury = await _owned_injury(session, user, injury_id)
    form = {"checked_on": checked_on, "pain": pain, "feeling": feeling, "check_in_note": note}
    try:
        on = _form_date(checked_on, "The date")
        try:
            body = CheckInCreate.model_validate(
                {
                    "checked_on": on,
                    "pain": pain or None,
                    "feeling": feeling or None,
                    "note": note,
                }
            )
        except ValidationError as exc:
            raise _invalid(exc) from None
        await injuries.add_check_in(session, injury, body)
    except injuries.InjuryError as error:
        return await _injury_page(
            request, session, user, injury, check_in_error=str(error), form=form
        )
    return redirect(f"/injuries/{injury.id}", "check_in_added", _anchor="course")


@router.post("/injuries/{injury_id}/check-ins/{check_in_id}/delete", dependencies=[CSRFChecked])
async def delete_check_in(
    session: SessionDep, user: WebUser, injury_id: uuid.UUID, check_in_id: uuid.UUID
) -> Response:
    injury = await _owned_injury(session, user, injury_id)
    if not await injuries.delete_check_in(session, injury, check_in_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Check-in not found")
    return redirect(f"/injuries/{injury.id}", "check_in_deleted", _anchor="course")


GEAR_SHOW = {"active": True, "inactive": False, "all": None}
YES_NO = {"yes": True, "no": False}
# The bulk buttons on the Gear page.
GEAR_BULK = {
    "inactive": {"is_active": False},
    "active": {"is_active": True},
    "running": {"is_running": True},
    "not_running": {"is_running": False},
}


@router.get("/gear")
async def gear_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    show: Annotated[str, Query(pattern="^(active|inactive|all)$")] = "active",
    running: Annotated[str | None, Query(pattern="^(yes|no)?$")] = None,
    default: Annotated[str | None, Query(pattern="^(yes)?$")] = None,
) -> Response:
    """Gear by kind, active gear only unless asked (old shoes pile up)."""
    filters = GearFilters(
        active=GEAR_SHOW[show],
        running=YES_NO.get(running or ""),
        default=True if default else None,
    )
    items = await gear.list_gear(session, user.id, filters)
    every = await gear.list_gear(session, user.id)
    query = {
        k: v
        for k, v in {
            "show": None if show == "active" else show,
            "running": running,
            "default": default,
        }.items()
        if v
    }
    return render(
        request,
        "gear.html",
        user,
        bikes=[g for g in items if g.kind == GearKind.bike],
        shoes=[g for g in items if g.kind == GearKind.shoe],
        other=[g for g in items if g.kind == GearKind.other],
        total=len(every),
        hidden=sum(not g.active for g in every) if show == "active" else 0,
        local_defaults=[g for g in every if g.local_default],
        # Per kind, for the confirmations of the rows' Make and Clear default buttons.
        current_defaults={g.kind: g for g in every if g.default},
        strava_defaults={g.kind: g for g in every if g.primary},
        filters={"show": show, "running": running, "default": default},
        here="/gear?" + urlencode(query) if query else "/gear",
    )


@router.post("/gear/columns", dependencies=[CSRFChecked])
async def save_gear_columns(
    session: SessionDep,
    user: WebUser,
    column: Annotated[list[GearColumn] | None, Form()] = None,
    reset: Annotated[bool, Form()] = False,
    next: Annotated[str | None, Form()] = None,
) -> Response:
    """The gear tables' columns, as for the activity lists."""
    chosen = [] if reset else column or []
    await users.set_preferences(session, user, Preferences(gear_columns=chosen))
    return redirect(safe_next(next, "/gear"), "columns_saved")


@router.post("/gear/bulk", dependencies=[CSRFChecked])
async def gear_bulk(
    session: SessionDep,
    user: WebUser,
    action: Annotated[str, Form(pattern="^(inactive|active|running|not_running)$")],
    gear_id: Annotated[list[str] | None, Form()] = None,
    next: Annotated[str | None, Form()] = None,
) -> Response:
    """One change to the gear checked on the Gear page."""
    back = safe_next(next, "/gear")
    if not gear_id:
        return redirect(back, "gear_none_selected")
    changes = GearBulkUpdate.model_validate({"gear_ids": gear_id, **GEAR_BULK[action]})
    await gear.update_many(session, user.id, changes)
    return redirect(back, "gear_updated")


@router.post("/gear/refresh", dependencies=[CSRFChecked])
async def gear_refresh_all(session: SessionDep, user: WebUser, queue: QueueDep) -> Response:
    """Fetch all the user's gear from Strava again (a gear job each)."""
    return await _refresh_gear(session, user, queue, "/gear")


@router.post("/gear/{gear_id}/refresh", dependencies=[CSRFChecked])
async def gear_refresh_one(
    session: SessionDep, user: WebUser, queue: QueueDep, gear_id: str
) -> Response:
    """Fetch one item of gear from Strava again (a gear job)."""
    return await _refresh_gear(session, user, queue, f"/gear/{gear_id}", gear_id)


@router.post("/gear/{gear_id}/settings", dependencies=[CSRFChecked])
async def gear_settings(
    session: SessionDep,
    user: WebUser,
    gear_id: str,
    is_active: Annotated[str, Form(pattern="^(follow|yes|no)$")] = "follow",
    is_running: Annotated[str, Form(pattern="^(auto|yes|no)$")] = "auto",
) -> Response:
    changes = GearUpdate(is_active=YES_NO.get(is_active), is_running=YES_NO.get(is_running))
    if await gear.update_gear(session, user.id, gear_id, changes) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    return redirect(f"/gear/{gear_id}", "gear_updated")


@router.post("/gear/{gear_id}/default", dependencies=[CSRFChecked])
async def gear_local_default(
    session: SessionDep,
    user: WebUser,
    gear_id: str,
    make: Annotated[bool, Form()] = True,
    next: Annotated[str | None, Form()] = None,
) -> Response:
    """Make this the local default of its kind (or stop it being one). Here only: Strava's
    API can't change Strava's default. From the item's page, or a Gear page row (`next`)."""
    item = await gear.update_gear(session, user.id, gear_id, GearUpdate(local_default=make))
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    msg = "local_default_set" if make else "local_default_cleared"
    return redirect(safe_next(next, f"/gear/{gear_id}"), msg)


@router.get("/gear/{gear_id}")
async def gear_item_page(
    request: Request, session: SessionDep, user: WebUser, gear_id: str
) -> Response:
    item = await gear.get_gear(session, user.id, gear_id)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    recent = await activities.list_activities(
        session, user.id, limit=20, offset=0, filters=ActivityFilters(gear_ids=(gear_id,))
    )
    same_kind = await gear.list_gear(session, user.id, GearFilters(kind=GearKind(item.kind)))
    # The other gear of its kind that's the default here, if this one isn't, and Strava's
    # default (the default here again once a local default is cleared).
    current_default = next(
        (g for g in same_kind if g.default and g.strava_id != item.strava_id), None
    )
    strava_default = next((g for g in same_kind if g.primary), None)
    return render(
        request,
        "gear_item.html",
        user,
        item=item,
        app_link=await app_links.for_user(
            session, request, user.id, app_links.Page.gear, item.strava_id
        ),
        recent=recent,
        current_default=current_default,
        strava_default=strava_default,
    )


# --- Measurements (Apple Health) -----------------------------------------------------

# How far back a measurement's chart goes: the choices, in days (0: everything).
MEASUREMENT_SPANS = (30, 90, 365, 0)
MEASUREMENT_LIST = 100  # rows listed under the chart


# Daily totals: what the chart can show (walking steps worked out), each a DayPublic field.
DAILY_SERIES: dict[str, tuple[str, str]] = {
    "steps": ("Steps", "steps"),
    "running_steps": ("Running steps", "running_steps"),
    "walking_steps": ("Walking steps", "walking_steps"),
    "walking_running_distance": ("Walking + running distance", "walking_running_distance_m"),
    "flights_climbed": ("Flights climbed", "flights_climbed"),
    "active_energy": ("Active energy", "active_energy_kcal"),
}
DAILY_SPANS = (30, 90, 365)
DAILY_LIST = 100  # days listed under the chart


def _daily_format(series: str, units: str) -> Callable[[float], str]:
    if series == "walking_running_distance":
        return lambda v: charts.distance(v, 1, units)
    if series == "active_energy":
        return lambda v: f"{v:,.0f} kcal"
    return lambda v: f"{round(v):,}"


async def _daily_context(session: SessionDep, user: User, series: str, span: int) -> dict[str, Any]:
    """The daily totals card: the chosen series' bars over the last `span` days (with the
    step goal's line on steps), a few figures, and the days, newest first."""
    series = series if series in DAILY_SERIES else "steps"
    span = span if span in DAILY_SPANS else 30
    # The span ends on the phone's today, which may already be the server's tomorrow; "This
    # week" is the server's (apple_health.StepDays, shared with Home).
    step_days = await apple_health.step_days(session, user)
    last = step_days.today
    first = last - timedelta(days=span - 1)
    found = await apple_health.days(session, user.id, since=first, until=last, limit=span)
    label, field = DAILY_SERIES[series]
    by_day = {d.day: getattr(d, field) for d in found}
    points = [
        (day, None if (v := by_day.get(day)) is None else float(v))
        for day in (first + timedelta(days=i) for i in range(span))
    ]
    fmt = _daily_format(series, user.units)
    goal = user.daily_step_goal if series == "steps" else None
    counted = [v for v in by_day.values() if v is not None]
    chart = (
        charts.bar_chart(
            points, "day", fmt, bar_width=max(2.0, min(18.0, 760 / (span * 1.25))), goal=goal
        )
        if counted
        else None
    )
    in_week = [v or 0 for d, v in by_day.items() if step_days.week_start <= d < step_days.week_end]
    return {
        "daily_series": DAILY_SERIES,
        "daily": series,
        "daily_label": label,
        "daily_span": span,
        "daily_spans": DAILY_SPANS,
        "daily_chart": chart,
        "daily_days": found[:DAILY_LIST],
        "daily_list_max": DAILY_LIST,
        "daily_stats": {
            "week": fmt(sum(in_week)),
            "average": fmt(sum(counted) / len(counted)) if counted else None,
            "best": fmt(max(counted)) if counted else None,
            "counted": len(counted),
            "met": sum(1 for v in counted if goal and v >= goal) if goal else None,
        },
        "step_goal": user.daily_step_goal,
        "step_days": step_days,
    }


async def _home_steps(
    session: SessionDep, user: User, start: date, end: date, current: bool
) -> dict[str, Any] | None:
    """Home's steps card for the week from `start` to `end` (not included): each day's
    steps, the week's, today's (in the phone's calendar) and the step goal's days. On the
    `current` week, today's always shows, even when the phone's already in the next week
    (Home's weeks are the server's). None when the user turned it off, or there are no steps
    to show."""
    if not user.show_steps_on_home:
        return None
    found = await apple_health.days(
        session, user.id, since=start, until=end - timedelta(days=1), limit=7
    )
    by_day = {d.day: d.steps for d in found if d.steps is not None}
    total = sum(by_day.values())
    step_days = await apple_health.step_days(session, user)
    today = step_days.today
    today_steps: int | None = None
    if current and start <= today:
        if today < end:
            today_steps = by_day.get(today)
        else:  # the phone's already in next week
            ahead = await apple_health.days(session, user.id, since=today, until=today, limit=1)
            today_steps = ahead[0].steps if ahead else None
    if total <= 0 and not today_steps:
        return None
    goal = user.daily_step_goal
    week = [start + timedelta(days=i) for i in range((end - start).days)]
    return {
        "total": total,
        "today": today_steps,
        "average": round(total / len(by_day)) if by_day else 0,
        "days": [(day, by_day.get(day), day == today) for day in week],
        "goal": goal,
        "met": sum(1 for v in by_day.values() if v >= goal) if goal else None,
        "counted": len(by_day),
        "step_days": step_days,
    }


async def _measurements_page(
    request: Request,
    session: SessionDep,
    user: User,
    kind: MeasurementKind | None = None,
    days: int = 365,
    error: str | None = None,
    form: dict[str, str] | None = None,
    daily: str = "steps",
    daily_days: int = 30,
) -> Response:
    """The latest of each kind, the chosen `kind`'s chart and list over the last `days`, and
    a form to add one (`form`: as given on an error)."""
    latest = await apple_health.latest(session, user.id)
    if kind is None:
        kind = next(iter(latest), MeasurementKind.weight)
    tz = server_time.zone(user.time_zone)
    # Each latest one's change since the one before, and against about a week and a month
    # ago; the same for each listed one (all judged by the kind's goal).
    latest_changes = {
        k: (await apple_health.changes(session, user, k, [m]))[0] for k, m in latest.items()
    }
    latest_over = {
        k: (await apple_health.changes_over(session, user, k, [m], tz))[0]
        for k, m in latest.items()
    }
    days = days if days in MEASUREMENT_SPANS else 365
    since = server_time.now() - timedelta(days=days) if days else None
    points = await apple_health.series(session, user.id, kind, since)
    quantity = health_model.KINDS[kind].quantity
    units = user.units
    form_units = (form or {}).get("units", units)  # what its value is in, on an error
    factor = health_model.UNITS[quantity][charts.measurement_unit(quantity, units)]
    rows = await apple_health.list_measurements(
        session, user.id, kind, after=since, limit=MEASUREMENT_LIST
    )
    chart = charts.line_chart(
        points,
        lambda v: charts.measurement(v, quantity, factor, units),
        lambda t: t.astimezone(tz).strftime("%-d %b %Y"),
    )
    return render(
        request,
        "measurements.html",
        user,
        app_link=await app_links.for_user(session, request, user.id, app_links.Page.measurements),
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        kinds=health_model.KINDS,
        kind=kind,
        latest=latest,
        chart=chart,
        days=days,
        spans=MEASUREMENT_SPANS,
        rows=rows,
        row_changes=await apple_health.changes(session, user, kind, rows),
        row_over=await apple_health.changes_over(session, user, kind, rows, tz),
        latest_changes=latest_changes,
        latest_over=latest_over,
        lookbacks={name: back.days for name, back in apple_health.LOOKBACKS.items()},
        goals=user.measurement_goals or {},
        list_max=MEASUREMENT_LIST,
        form_units=form_units,
        shown_units={
            k: charts.measurement_unit(info.quantity, form_units)
            for k, info in health_model.KINDS.items()
        },
        # The form's time is read in it, as every time in the GUI is shown in it.
        timezone=str(tz),
        measurement_error=error,
        form=form or {},
        **await _daily_context(session, user, daily, daily_days),
    )


@router.get("/measurements")
async def measurements_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    kind: MeasurementKind | None = None,
    days: int = 365,
    daily: str = "steps",
    daily_days: int = 30,
) -> Response:
    """`kind` picks the chart (the first kind with measurements if left out); `days` how far
    back it goes (30, 90, 365, or 0 for everything). `daily` picks the daily totals' chart
    (steps, running_steps, walking_steps, ...), `daily_days` its span (30, 90 or 365)."""
    return await _measurements_page(
        request, session, user, kind, days, daily=daily, daily_days=daily_days
    )


@router.post("/measurements/daily/{day}/delete", dependencies=[CSRFChecked])
async def delete_daily(session: SessionDep, user: WebUser, day: date) -> Response:
    """Delete a day's totals (they come back if Apple Health sends them again)."""
    await apple_health.delete_day(session, user.id, day)
    return redirect("/measurements", "day_deleted", _anchor="daily")


@router.post("/measurements", dependencies=[CSRFChecked])
async def add_measurement(
    request: Request,
    session: SessionDep,
    user: WebUser,
    kind: Annotated[str, Form()] = "",
    value: Annotated[str, Form()] = "",
    measured_at: Annotated[str, Form()] = "",
    units: Annotated[str, Form()] = "",
) -> Response:
    """Add a measurement by hand, typed in the `units` the form showed (the user's may have
    changed since), at `measured_at` (a local
    yyyy-mm-ddThh:mm; now if blank)."""
    typed_in = units if units in set(Units) else user.units
    form = {"kind": kind, "value": value, "measured_at": measured_at, "units": typed_in}
    chosen = health_model.kind_for(kind)
    try:
        if chosen is None:
            raise apple_health.MeasurementError("Pick what you measured.")
        try:
            number = float(value.strip().replace(",", "."))
        except ValueError:
            raise apple_health.MeasurementError("The value isn't a number.") from None
        when = None
        if measured_at.strip():
            try:
                when = datetime.fromisoformat(measured_at.strip())
            except ValueError:
                raise apple_health.MeasurementError(
                    "The time isn't a date and time (yyyy-mm-dd hh:mm)."
                ) from None
        try:
            body = MeasurementCreate(
                kind=chosen,
                value=number,
                unit=charts.measurement_unit(health_model.KINDS[chosen].quantity, typed_in),
                measured_at=when,
            )
        except ValidationError as exc:
            raise apple_health.MeasurementError(
                str(exc.errors()[0].get("msg", "Invalid value.")).removeprefix("Value error, ")
            ) from None
        await apple_health.add(session, user.id, body, server_time.zone(user.time_zone))
    except apple_health.MeasurementError as error:
        return await _measurements_page(request, session, user, chosen, error=str(error), form=form)
    assert chosen is not None
    return redirect("/measurements", "measurement_added", kind=chosen.value)


@router.post("/measurements/{measurement_id}/delete", dependencies=[CSRFChecked])
async def delete_measurement(
    session: SessionDep, user: WebUser, measurement_id: uuid.UUID
) -> Response:
    row = await apple_health.get(session, user.id, measurement_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Measurement not found")
    kind = row.kind
    await apple_health.delete_one(session, row)
    return redirect("/measurements", "measurement_deleted", kind=kind)


# --- Integrations (Strava) and sync -------------------------------------------------


async def _account(session: SessionDep, user: User) -> StravaAccount | None:
    return (
        await session.exec(select(StravaAccount).where(StravaAccount.user_id == user.id))
    ).first()


@router.get("/account")
async def old_account(request: Request) -> RedirectResponse:
    """Integrations was Account until 0.34.0: old bookmarks and links go there (a browser that
    went to Strava from the old page comes back to /account)."""
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(f"/integrations{query}", status_code=status.HTTP_303_SEE_OTHER)


async def _integrations_page(
    request: Request,
    session: SessionDep,
    user: User,
    queue: Queue,
    job: str | None = None,
    status_code: int = status.HTTP_200_OK,
    **extra: Any,
) -> Response:
    account = await _account(session, user)
    summary = await run_in_threadpool(job_service.summarize, queue, JobFilters(user_id=user.id), 10)
    return render(
        request,
        "integrations.html",
        user,
        status_code=status_code,
        account=account,
        can_write=account is not None and strava.can_write(account),
        summary=summary,
        titles=JOB_TITLES,
        job=_own_job(queue, job, user) if job else None,
        health_keys=await api_keys.list_own(session, user, ApiKeyScope.apple_health),
        health_key_max=api_keys.OWN_MAX,
        health_url=f"{str(request.base_url).rstrip('/')}"
        f"{get_settings().api_v1_prefix}/apple-health/samples",
        **extra,
    )


@router.get("/integrations")
async def integrations_page(
    request: Request,
    session: SessionDep,
    user: WebUser,
    queue: QueueDep,
    job: str | None = None,
) -> Response:
    return await _integrations_page(request, session, user, queue, job)


@router.post("/integrations/apple-health/keys", dependencies=[CSRFChecked])
async def create_health_key(
    request: Request,
    session: SessionDep,
    user: WebUser,
    queue: QueueDep,
    redis: RedisDep,
    name: Annotated[str, Form()] = "",
    client_id: Annotated[str | None, Form()] = None,
) -> Response:
    """A key that can only send Apple Health samples as this user, shown once (and to the same
    form sent again, its client_id, for 10 minutes)."""
    name = name.strip()
    error = key = None
    if not name or len(name) > 100 or len(client_id or "") > 100:
        error = "The name must be 1 to 100 characters."
    else:
        try:
            row, key, new = await api_keys.create_own(
                session, redis, user, name, ApiKeyScope.apple_health, client_id or None
            )
        except api_keys.ApiKeyError as exc:
            error = str(exc)
        except api_keys.KeyShownAlready:
            error = KEY_SENT_TWICE
        else:
            if new:
                log.info("web.health_key_created", user_id=str(user.id), prefix=row.prefix)
    # The new key is shown in this response only, never again (no redirect).
    response = await _integrations_page(
        request,
        session,
        user,
        queue,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        health_key_error=error,
        new_health_key=key,
        new_health_key_name=name,
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/integrations/apple-health/home", dependencies=[CSRFChecked])
async def save_steps_on_home(
    session: SessionDep,
    user: WebUser,
    show_steps_on_home: Annotated[bool, Form()] = False,
) -> Response:
    """Whether Home shows the week's steps (when it has any)."""
    await users.set_preferences(session, user, Preferences(show_steps_on_home=show_steps_on_home))
    return redirect("/integrations", "steps_home_saved", _anchor="apple-health")


@router.post("/integrations/apple-health/keys/{key_id}/revoke", dependencies=[CSRFChecked])
async def revoke_health_key(session: SessionDep, user: WebUser, key_id: uuid.UUID) -> Response:
    if not await api_keys.revoke_own(session, user, key_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Key not found")
    log.info("web.health_key_revoked", user_id=str(user.id), key_id=str(key_id))
    return redirect("/integrations", "health_key_revoked", _anchor="apple-health")


@router.get("/integrations/strava/connect")
async def strava_connect(user: WebUser, write: bool = False, next: str | None = None) -> Response:
    """Send the browser to Strava's consent page. `write` also asks to edit activities.
    Afterwards the browser returns to `next` (a path here), or Integrations."""
    state = create_token(user.id, "strava_state", timedelta(seconds=RETURN_COOKIE_MAX_AGE_S))
    response = RedirectResponse(
        strava.authorization_url(state, write=write), status_code=status.HTTP_303_SEE_OTHER
    )
    # The callback (an API route) sends the browser back here when it's done.
    response.set_cookie(
        RETURN_COOKIE,
        safe_next(next, "/integrations"),
        max_age=RETURN_COOKIE_MAX_AGE_S,
        httponly=True,
        secure=get_settings().secure_cookies,
        samesite="lax",
    )
    return response


@router.post("/integrations/strava/sync", dependencies=[CSRFChecked])
async def strava_sync(
    session: SessionDep,
    user: WebUser,
    queue: QueueDep,
    full: Annotated[bool, Form()] = False,
) -> Response:
    if full and not user.is_superuser:  # hours of Strava's shared rate limit
        return redirect("/integrations", "sync_full_superusers")
    if await _account(session, user) is None:
        return redirect("/integrations", "not_linked")
    queued = enqueue_once(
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
    msg = "sync_queued" if queued.created else "sync_running"
    return redirect("/integrations", msg, job=queued.job_id)


async def _refresh_gear(
    session: SessionDep, user: User, queue: Queue, page: str, gear_id: str | None = None
) -> Response:
    """Queue gear jobs (`gear.queue_refresh`) and go back to `page` saying so."""
    if await _account(session, user) is None:
        return redirect(page, "not_linked")
    result = await gear.queue_refresh(session, queue, user.id, gear_id)
    if result is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Gear not found")
    asked = result.queued + result.already_queued
    return redirect(page, "gear_refresh_queued" if asked else "gear_refresh_none")


@router.post("/integrations/strava/gear", dependencies=[CSRFChecked])
async def strava_refresh_gear(session: SessionDep, user: WebUser, queue: QueueDep) -> Response:
    """Fetch all the user's gear from Strava again (a gear job each)."""
    return await _refresh_gear(session, user, queue, "/integrations")


def _own_job(queue: QueueDep, job_id: str, user: User) -> dict[str, Any] | None:
    """The job's status and outcome, if it's this user's."""
    try:
        job = Job.fetch(job_id, connection=queue.connection, serializer=queue.serializer)
    except (NoSuchJobError, ValueError):  # ValueError: not an id a job can have
        return None
    if job.meta.get("user_id") != str(user.id):
        return None
    state = job.get_status()
    result = job.return_value() if state.value == "finished" else None
    return {
        "id": job.id,
        "status": state.value,
        "active": state in ACTIVE_STATUSES,
        "result": result if isinstance(result, dict) else None,
        "error": job_service.error_line(job) if state.value == "failed" else None,
    }


@router.get("/integrations/jobs/{job_id}")
async def job_fragment(request: Request, user: WebUser, queue: QueueDep, job_id: str) -> Response:
    """The job status box. HTMX polls it while the job is active."""
    found = await run_in_threadpool(_own_job, queue, job_id, user)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    return render(request, "_job.html", user, job=found)


@router.post("/integrations/strava/unlink", dependencies=[CSRFChecked])
async def strava_unlink(session: SessionDep, user: WebUser) -> Response:
    if await _account(session, user) is None:
        return redirect("/integrations", "not_linked")

    def _revoke() -> bool:
        with sync_session() as sync:
            return strava.revoke_and_unlink(sync, user.id)

    try:
        await run_in_threadpool(_revoke)
    except Exception:
        log.warning("strava.deauthorize_failed", user_id=str(user.id), exc_info=True)
        return redirect("/integrations", "unlink_failed")
    return redirect("/integrations", "strava_unlinked")


# --- Settings -----------------------------------------------------------------------


def bug_report_url() -> str:
    """A new GitHub issue from .github/ISSUE_TEMPLATE/bug_report.yml, with the version and
    commit filled in (issue forms take field values as query parameters, by field id)."""
    settings = get_settings()
    params = {"template": "bug_report.yml", "version": get_version()}
    if settings.build_sha:
        params["commit"] = settings.build_sha
    return f"{settings.repo_url.rstrip('/')}/issues/new?{urlencode(params)}"


def _switch_state(source: SourceSwitch) -> str:
    if not source.configured:
        return "off (not set up)"
    return "on" if source.enabled else "off (turned off by an admin)"


# Each kind of push notification on Settings: its switch and last-sent columns (push.KIND_*)
# and what it's called there.
NOTIFICATION_KINDS = [
    (push.KIND_SWITCHES[c], push.KIND_SENT[c], push.KIND_LABELS[c])
    for c in (
        push.Category.run_shoes,
        push.Category.run_rename,
        push.Category.workout,
        push.Category.yoga,
    )
]


def _hours(user: User) -> list[tuple[int, str]]:
    """Each hour of the day, for a select, as the user's clock shows it (19:00, or 7 PM)."""
    if user.time_format == TimeFormat.h12:
        return [(h, f"{(h - 1) % 12 + 1} {'AM' if h < 12 else 'PM'}") for h in range(24)]
    return [(h, f"{h:02d}:00") for h in range(24)]


async def _settings_context(session: SessionDep, user: User) -> dict[str, Any]:
    settings = get_settings()
    switches = await conditions.aswitches(session)
    webhooks_on = await webhooks.aenabled(session)
    push_switch = await push.aswitch(session)
    account = await _account(session, user)
    return {
        "server": {
            "Environment": settings.environment,
            "Time zone": settings.timezone.key,
            "Strava syncs at once (all users)": settings.strava_sync_concurrency,
            "Strava webhook": "on" if settings.strava_webhook_enabled else "off",
            "Prometheus metrics": "on" if settings.metrics_enabled else "off",
            "Finished jobs kept": f"{settings.job_result_ttl_s // 86400} days",
            "Weather (NWS)": _switch_state(switches.weather),
            "Air quality (AirNow)": _switch_state(switches.air_quality),
            "Webhooks": "on" if webhooks_on else "off (turned off by an admin)",
            "Push notifications (APNs)": "off (not set up)"
            if not apns.configured()
            else ("on" if push_switch else "off (turned off by an admin)"),
            "Webhooks to private addresses": "allowed"
            if settings.webhooks_allow_private
            else "refused",
        },
        "switches": switches,
        "followup_max_age_days": settings.followup_max_age_days,
        # AIRNOW_HISTORY: "Look up missing" reaches this far back for air quality (None: off).
        "air_quality_history_days": conditions.air_quality_days()
        if settings.airnow_history and switches.air_quality.on
        else None,
        # OPEN_METEO_HISTORY likewise, for Open-Meteo's weather and air quality.
        "open_meteo_history_days": conditions.open_meteo_days()
        if settings.open_meteo_history and switches.open_meteo.on
        else None,
        "linked": account is not None,
        # Picking a run's shoes changes it on Strava: without write access none are offered.
        "strava_can_write": account is not None and strava.can_write(account),
        "notification_kinds": NOTIFICATION_KINDS,
        "kind_labels": {
            "sync_done": push.KIND_LABELS[push.Category.sync_done],
            "check_in": push.KIND_LABELS[push.Category.injury_check_in],
        },
        # The check-in reminder's hour is in the user's time zone (or the server's).
        "user_time_zone": str(server_time.zone(user.time_zone)),
        "server_time_zone": settings.timezone.key,
        "time_zones": sorted(server_time.known_zones()),
        "stretch_windows": range(1, STRETCH_WINDOW_MAX_H + 1),
        "check_in_hours": _hours(user),
        "measurement_kinds": health_model.KINDS,
        "measurement_goals": user.measurement_goals or {},
        "missing_details": await activities.count_missing_details(session, user.id),
        "backfill_counts": BACKFILL_COUNTS,
        "details_spacing_s": followups.DETAILS_SPACING_S,
        "details_per_day": settings.strava_details_per_day,
        "build": {
            "Version": get_version(),
            "Commit": settings.build_sha or "unknown",
            "Built": settings.build_date or "unknown",
            "Python": platform.python_version(),
        },
        "repo_url": settings.repo_url,
        "openapi_url": f"{settings.api_v1_prefix}/openapi.json",
        "bug_url": bug_report_url(),
        "keys": await api_keys.list_keys(session) if user.is_superuser else [],
        # Deleting a superuser has more effects; the Delete account card says which.
        "other_superusers": (await users.user_counts(session))["superuser"] - 1
        if user.is_superuser
        else None,
        "devices": await devices.list_devices(session, user.id),
        "webhooks": await webhooks.list_webhooks(session, user.id),
        "webhook_max": webhooks.MAX_PER_USER,
        "webhook_pause_after": webhooks.PAUSE_AFTER,
        "webhooks_allow_private": settings.webhooks_allow_private,
        "webhooks_on": webhooks_on,
        "push_configured": apns.configured(),
        "push_switch": push_switch,
        "presets": presets.state(user),
        "sport_types": list((await activities.count_activities(session, user.id)).by_sport_type),
        "scopes": [s.value for s in ApiKeyScope],
        # Checked by default; the others (apple_health) are for users' own keys (Integrations).
        "default_scopes": [s.value for s in SUPERUSER_SCOPES],
    }


@router.get("/settings")
async def settings_page(request: Request, session: SessionDep, user: WebUser) -> Response:
    return render(request, "settings.html", user, **await _settings_context(session, user))


@router.post("/settings/profile", dependencies=[CSRFChecked])
async def save_profile(
    request: Request,
    session: SessionDep,
    user: WebUser,
    full_name: Annotated[str | None, Form()] = None,
) -> Response:
    name = (full_name or "").strip() or None
    if name is not None and len(name) > 255:
        return render(
            request,
            "settings.html",
            user,
            status_code=status.HTTP_400_BAD_REQUEST,
            profile_error="The name is too long.",
            **await _settings_context(session, user),
        )
    user.full_name = name
    session.add(user)
    await session.commit()
    return redirect("/settings", "profile_saved")


@router.post("/settings/strava-edits", dependencies=[CSRFChecked])
async def save_strava_edits(
    session: SessionDep,
    user: WebUser,
    allow_gear_removal: Annotated[bool, Form()] = False,
) -> Response:
    """Protections for edits on Strava. Only here, not in the API, so a program can't turn
    one off by itself."""
    user.allow_gear_removal = allow_gear_removal
    session.add(user)
    await session.commit()
    return redirect("/settings", "preferences_saved", _anchor="strava-edits")


@router.post("/settings/conditions", dependencies=[CSRFChecked])
async def save_conditions(
    session: SessionDep,
    user: WebUser,
    look_up_weather: Annotated[bool, Form()] = False,
    look_up_air_quality: Annotated[bool, Form()] = False,
    look_up_open_meteo: Annotated[bool, Form()] = False,
) -> Response:
    """Whether new outdoor activities get weather and air quality lookups (each on its own),
    and Open-Meteo's of them too. Its checkbox shows only while the server has Open-Meteo set
    up; otherwise the form can't say, so the choice is kept as it is."""
    prefs = Preferences(
        look_up_weather=look_up_weather,
        look_up_air_quality=look_up_air_quality,
        look_up_open_meteo=look_up_open_meteo if open_meteo.configured() else None,
    )
    await users.set_preferences(session, user, prefs)
    return redirect("/settings", "preferences_saved", _anchor="conditions")


@router.post("/settings/notifications", dependencies=[CSRFChecked])
async def save_notifications(
    session: SessionDep,
    user: WebUser,
    notify_new_activities: Annotated[bool, Form()] = False,
    notify_always: Annotated[bool, Form()] = False,
    notify_run_always: Annotated[bool, Form()] = False,
    notify_run_shoes: Annotated[bool, Form()] = False,
    notify_run_rename: Annotated[bool, Form()] = False,
    notify_workout: Annotated[bool, Form()] = False,
    notify_yoga: Annotated[bool, Form()] = False,
    notify_sync_done: Annotated[bool, Form()] = False,
    check_in_reminders: Annotated[bool, Form()] = False,
    check_in_reminder_hour: Annotated[int | None, Form(ge=0, le=23)] = None,
) -> Response:
    """Push notifications to the phone app for new activities, whether for every one, and
    each kind on its own; a sync finishing; check-in reminders and their hour."""
    prefs = Preferences(
        notify_new_activities=notify_new_activities,
        notify_always=notify_always,
        notify_run_always=notify_run_always,
        notify_run_shoes=notify_run_shoes,
        notify_run_rename=notify_run_rename,
        notify_workout=notify_workout,
        notify_yoga=notify_yoga,
        notify_sync_done=notify_sync_done,
        check_in_reminders=check_in_reminders,
        check_in_reminder_hour=check_in_reminder_hour,
    )
    await users.set_preferences(session, user, prefs)
    return redirect("/settings", "notifications_saved", _anchor="notifications")


@router.post("/settings/stretch", dependencies=[CSRFChecked])
async def save_stretch(
    session: SessionDep,
    user: WebUser,
    stretch_window_h: Annotated[int, Form(ge=1, le=STRETCH_WINDOW_MAX_H)],
    stretch_reminders: Annotated[bool, Form()] = False,
) -> Response:
    """The post-run stretch: whether runs miss one (and get a reminder), and the window."""
    prefs = Preferences(stretch_reminders=stretch_reminders, stretch_window_h=stretch_window_h)
    await users.set_preferences(session, user, prefs)
    return redirect("/settings", "preferences_saved", _anchor="stretch")


@router.post("/settings/conditions/missing", dependencies=[CSRFChecked])
async def lookup_missing_conditions(user: WebUser, queue: QueueDep) -> Response:
    """Look up weather and air quality for recent outdoor activities that don't have them."""
    queued = await run_in_threadpool(
        enqueue_once,
        queue,
        followups.missing_key(user.id),
        followups.lookup_missing,
        str(user.id),
        user_id=user.id,
    )
    msg = "lookups_queued" if queued.created else "lookups_running"
    return redirect("/settings", msg, _anchor="conditions")


@router.post("/settings/details/backfill", dependencies=[CSRFChecked])
async def backfill_details(
    user: WebUser, queue: QueueDep, count: Annotated[int, Form(ge=1, le=BACKFILL_MAX)]
) -> Response:
    """Get full details for the user's newest `count` activities without them."""
    queued = await run_in_threadpool(
        enqueue_once,
        queue,
        followups.backfill_key(user.id),
        followups.backfill_details,
        str(user.id),
        count,
        user_id=user.id,
    )
    msg = "details_backfill_queued" if queued.created else "details_backfill_running"
    return redirect("/settings", msg, _anchor="details")


# The time zone picker's "the server's" (a blank field would read as left out).
SERVER_ZONE = "server"


@router.post("/settings/preferences", dependencies=[CSRFChecked])
async def save_preferences(
    session: SessionDep,
    user: WebUser,
    week_start: Annotated[WeekStart | None, Form()] = None,
    units: Annotated[Units | None, Form()] = None,
    time_format: Annotated[TimeFormat | None, Form()] = None,
    daily_step_goal: Annotated[str | None, Form()] = None,
    step_goal_shown: Annotated[str | None, Form()] = None,
    time_zone: Annotated[str | None, Form(max_length=TIME_ZONE_MAX)] = None,
) -> Response:
    """Display preferences, your time zone (`server`: the server's; left out: unchanged), and
    the daily step goal (blank: none; left out: unchanged).

    FastAPI reads a blank field as left out, so the form says it showed the goal
    (`step_goal_shown`), and a blank one there removes it."""
    zone = None if time_zone is None else ("" if time_zone == SERVER_ZONE else time_zone)
    if zone and zone not in server_time.known_zones():
        return redirect("/settings", "time_zone_invalid", _anchor="preferences")
    goal: int | None = None
    if daily_step_goal is None and step_goal_shown:
        goal = 0
    elif daily_step_goal is not None:
        try:
            goal = int(daily_step_goal.strip().replace(",", "") or 0)
        except ValueError:
            return redirect("/settings", "step_goal_invalid", _anchor="preferences")
        if not 0 <= goal <= STEP_GOAL_MAX:
            return redirect("/settings", "step_goal_invalid", _anchor="preferences")
    prefs = Preferences(
        week_start=week_start,
        units=units,
        time_format=time_format,
        daily_step_goal=goal,
        time_zone=zone,
    )
    try:
        await users.set_preferences(session, user, prefs)
    except users.UnknownTimeZoneError:
        return redirect("/settings", "time_zone_invalid", _anchor="preferences")
    return redirect("/settings", "preferences_saved", _anchor="preferences")


@router.post("/settings/measurement-goals", dependencies=[CSRFChecked])
async def save_measurement_goals(request: Request, session: SessionDep, user: WebUser) -> Response:
    """Each measurement kind's goal, from a `goal_<kind>` field each: `lose`, `gain`, `keep`,
    or blank for none. A kind the form left out keeps its goal."""
    form = await request.form()
    goals: dict[MeasurementKind, MeasurementGoal | None] = {}
    for kind in health_model.KINDS:
        picked = form.get(f"goal_{kind.value}")
        if picked is None:
            continue
        if not isinstance(picked, str) or picked not in ("", *MeasurementGoal):
            return redirect("/settings", "measurement_goals_invalid", _anchor="measurement-goals")
        goals[kind] = MeasurementGoal(picked) if picked else None
    await users.set_preferences(session, user, Preferences(measurement_goals=goals))
    return redirect("/settings", "measurement_goals_saved", _anchor="measurement-goals")


TOO_MANY_WRONG = "Too many wrong passwords. Wait a few minutes, then try again."


async def _password_again(
    request: Request, redis: RedisDep, user: User, password: str
) -> tuple[bool, int]:
    """The user's password checked again (rate_limit.password_again): (right, wait), where
    `wait` is the seconds until the login limits allow another try (0 if they do)."""
    try:
        right = await run_in_threadpool(
            rate_limit.password_again,
            redis,
            user.email,
            user.hashed_password,
            password,
            client_ip(request),
        )
    except rate_limit.TooManyFailuresError as error:
        return False, error.wait
    return right, 0


@router.post("/settings/password", dependencies=[CSRFChecked])
async def change_password(
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    user: WebUser,
    current: Annotated[str, Form()],
    new: Annotated[str, Form()],
    confirm: Annotated[str, Form()],
) -> Response:
    error, code = None, status.HTTP_400_BAD_REQUEST
    checked_hash = user.hashed_password  # what `current` is checked against
    right, wait = await _password_again(request, redis, user, current)
    if wait:
        error, code = TOO_MANY_WRONG, status.HTTP_429_TOO_MANY_REQUESTS
    elif not right:
        error = "The current password is wrong."
    elif not 8 <= len(new) <= 128:
        error = "The new password must be 8 to 128 characters."
    elif new != confirm:
        error = "The new passwords don't match."
    if error is None:
        # Ends every other login (other browsers, API tokens, phones); this browser gets a new
        # session.
        try:
            await users.change_password(session, user, new, checked_hash=checked_hash)
        except users.PasswordNotChanged as refused:
            error = (
                "The current password is wrong."
                if refused.reason == "wrong"
                else "You were logged out meanwhile: log in again."
            )
    if error:
        page = render(
            request,
            "settings.html",
            user,
            status_code=code,
            password_error=error,
            **await _settings_context(session, user),
        )
        if wait:
            page.headers["Retry-After"] = str(wait)
        return page
    log.info("web.password_changed", user_id=str(user.id))
    response = redirect("/settings", "password_changed")
    start_session(response, user)
    return response


@router.post("/settings/delete-account", dependencies=[CSRFChecked])
async def delete_account(
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    user: WebUser,
    password: Annotated[str, Form()],
) -> Response:
    """Delete the account and everything of theirs (users.delete_account), password first."""
    right, wait = await _password_again(request, redis, user, password)
    if not right:
        page = render(
            request,
            "settings.html",
            user,
            status_code=status.HTTP_429_TOO_MANY_REQUESTS if wait else status.HTTP_400_BAD_REQUEST,
            delete_error=TOO_MANY_WRONG if wait else "The password is wrong.",
            **await _settings_context(session, user),
        )
        if wait:
            page.headers["Retry-After"] = str(wait)
        return page
    try:
        await users.delete_account(user)
    except users.StravaRevokeError:
        log.warning("web.delete_failed", user_id=str(user.id), exc_info=True)
        return redirect("/settings", "delete_failed", _anchor="delete-account")
    log.info("web.account_deleted", user_id=str(user.id))
    response = redirect("/login", "account_deleted")
    end_session(response)
    return response


@router.post("/settings/devices/{device_id}/delete", dependencies=[CSRFChecked])
async def remove_device(session: SessionDep, user: WebUser, device_id: uuid.UUID) -> Response:
    """Remove a phone app device: it's logged out and gets no more notifications."""
    device = await devices.get(session, user.id, device_id)
    if device is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    await devices.remove(session, device)
    return redirect("/settings", "device_removed", _anchor="sessions")


@router.post("/settings/devices/pair", dependencies=[CSRFChecked])
async def pair_device(
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    user: WebUser,
    password: Annotated[str, Form()],
) -> Response:
    """A QR code that logs the phone app in (services/pairing.py), after the password again:
    shown in this response only, working once, for a few minutes."""
    right, wait = await _password_again(request, redis, user, password)
    context: dict[str, Any] = {}
    code = status.HTTP_200_OK
    if wait:
        context["pair_error"], code = TOO_MANY_WRONG, status.HTTP_429_TOO_MANY_REQUESTS
    elif not right:
        context["pair_error"], code = "The password is wrong.", status.HTTP_400_BAD_REQUEST
    else:
        # The address this page was reached at (behind a proxy, as it forwards it), which the
        # phone can reach too.
        server = str(request.base_url).rstrip("/")
        made = await run_in_threadpool(pairing.create, redis, user.id, user.session_epoch, server)
        context |= {
            "pairing": made,
            "pairing_qr": pairing.qr_svg(made.link),
            "pairing_server": server,
            "pairing_minutes": pairing.TTL_S // 60,
        }
        log.info("web.pairing_code_made", user_id=str(user.id))
    page = render(
        request,
        "settings.html",
        user,
        status_code=code,
        **context,
        **await _settings_context(session, user),
    )
    page.headers["Cache-Control"] = "no-store"
    if wait:
        page.headers["Retry-After"] = str(wait)
    return page


@router.post("/settings/logout-all", dependencies=[CSRFChecked])
async def logout_everywhere(request: Request, session: SessionDep, user: WebUser) -> Response:
    """End every login: other browsers, API tokens, and this browser too."""
    await users.log_out_everywhere(session, user)
    auth_events.logout_everywhere(request, "self")
    response = redirect("/login", "logged_out_everywhere")
    end_session(response)
    return response


@router.post("/settings/presets", dependencies=[CSRFChecked])
async def save_presets(
    request: Request,
    session: SessionDep,
    user: WebUser,
    sport: Annotated[str, Form()] = "",
    names: Annotated[str, Form()] = "",
) -> Response:
    """Replace one sport type's presets (one name per line). Empty removes them."""
    try:
        await presets.set_for_sport(session, user, sport, names.splitlines())
    except presets.PresetError as error:
        return render(
            request,
            "settings.html",
            user,
            status_code=status.HTTP_400_BAD_REQUEST,
            presets_error=str(error),
            **await _settings_context(session, user),
        )
    return redirect("/settings", "presets_saved", _anchor="presets")


@router.post("/settings/presets/reset", dependencies=[CSRFChecked])
async def reset_presets(session: SessionDep, user: WebUser) -> Response:
    await presets.reset(session, user)
    return redirect("/settings", "presets_reset", _anchor="presets")


@router.post("/settings/api-keys", dependencies=[CSRFChecked])
async def create_key(
    request: Request,
    session: SessionDep,
    user: WebSuperuser,
    redis: RedisDep,
    name: Annotated[str, Form()],
    scopes: Annotated[list[ApiKeyScope] | None, Form()] = None,
    days: Annotated[str | None, Form()] = None,
    client_id: Annotated[str | None, Form()] = None,
) -> Response:
    error = None
    expires_in: int | None = None
    name = name.strip()
    if days and days.strip():
        try:
            expires_in = int(days)
        except ValueError:
            expires_in = 0
        if expires_in < 1:
            error = "Days must be a whole number, 1 or more."
    if not name or len(name) > 100 or len(client_id or "") > 100:
        error = "The name must be 1 to 100 characters."
    key = None
    if error is None:
        try:
            row, key, new = await api_keys.create(
                session, redis, user, name, scopes or [], expires_in, client_id=client_id or None
            )
        except api_keys.ApiKeyError as exc:
            error = str(exc)
        except api_keys.KeyShownAlready:
            error = KEY_SENT_TWICE
        else:
            if new:
                log.info("web.api_key_created", user_id=str(user.id), prefix=row.prefix)
    # The new key is shown in this response only, never again (no redirect).
    response = render(
        request,
        "settings.html",
        user,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        key_error=error,
        new_key=key,
        new_key_name=name,
        **await _settings_context(session, user),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/settings/api-keys/{key_id}/revoke", dependencies=[CSRFChecked])
async def revoke_key(session: SessionDep, user: WebSuperuser, key_id: uuid.UUID) -> Response:
    if not await api_keys.revoke(session, key_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")
    log.info("web.api_key_revoked", user_id=str(user.id), key_id=str(key_id))
    return redirect("/settings", "key_revoked")


@router.post("/settings/webhooks", dependencies=[CSRFChecked])
async def create_webhook(
    request: Request,
    session: SessionDep,
    user: WebUser,
    url: Annotated[str, Form()],
    description: Annotated[str | None, Form()] = None,
    client_id: Annotated[str | None, Form()] = None,
) -> Response:
    error = secret = None
    if len(url) > URL_MAX or len(description or "") > 100 or len(client_id or "") > 100:
        error = "The URL or description is too long."
    else:
        try:
            # The form's client_id: a second click (or a reload) gets the same webhook.
            _, secret, _ = await webhooks.create(
                session, user.id, url, description, client_id or None
            )
        except webhooks.WebhookError as exc:
            error = str(exc)
        except webhooks.SecretShownAlready:
            error = WEBHOOK_SENT_TWICE
    # The secret is shown in this response only, never again (no redirect).
    response = render(
        request,
        "settings.html",
        user,
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
        webhook_error=error,
        webhook_url=url if error else "",
        webhook_description=description if error else "",
        new_webhook_secret=secret,
        **await _settings_context(session, user),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/settings/webhooks/{webhook_id}/delete", dependencies=[CSRFChecked])
async def delete_webhook(session: SessionDep, user: WebUser, webhook_id: uuid.UUID) -> Response:
    if not await webhooks.delete(session, user.id, webhook_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Webhook not found")
    return redirect("/settings", "webhook_deleted", _anchor="webhooks")


@router.post("/settings/webhooks/{webhook_id}/resume", dependencies=[CSRFChecked])
async def resume_webhook(session: SessionDep, user: WebUser, webhook_id: uuid.UUID) -> Response:
    if not await webhooks.resume(session, user.id, webhook_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Webhook not found")
    return redirect("/settings", "webhook_resumed", _anchor="webhooks")


@router.post("/settings/webhooks/{webhook_id}/test", dependencies=[CSRFChecked])
async def test_webhook(
    session: SessionDep, user: WebUser, queue: QueueDep, webhook_id: uuid.UUID
) -> Response:
    if await webhooks.get(session, user.id, webhook_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Webhook not found")
    job = await run_in_threadpool(followups.ping_webhook, queue, webhook_id, user.id)
    msg = "webhook_test_queued" if job.created else "webhook_test_running"
    return redirect("/settings", msg, _anchor="webhooks")


# --- Admin --------------------------------------------------------------------------


# What a test notification's or a key check's job ended in (its result), for Admin > Push
# notifications: a tone (ok, error, muted) and words.
PUSH_ANSWERS: dict[str, tuple[str, str]] = {
    "sent": ("ok", "Sent"),
    "accepted": ("ok", "Apple accepted the key"),
    "unregistered": (
        "error",
        "Apple doesn't know this phone's token: it was dropped, and the app sends a new one when "
        "it next opens",
    ),
    "auth_failed": (
        "error",
        "Apple refused the key: check APNS_KEY, APNS_KEY_ID and APNS_TEAM_ID",
    ),
    "refused": ("error", "Apple refused the notification: check APNS_TOPIC (the app's bundle id)"),
    "no_device": ("muted", "The phone had no push token any more"),
    "old_app": (
        "error",
        "Not sent: the app on this phone reads only an older payload version (update the app)",
    ),
    "off": ("muted", "Not sent: notifications (or that kind) are off, or not set up"),
    "no_activity": ("muted", "No sample sent: its owner has no activity of that sport"),
    "not_eligible": (
        "muted",
        "No sample sent: nothing to offer (a workout, with no name presets for its sport type)",
    ),
}


def _push_answer(run: job_service.LastRun | None) -> tuple[str, str] | None:
    """A job's last run in words, or None if Redis no longer has it (or it never ran)."""
    if run is None:
        return None
    if run.status == "finished":
        tone, words = PUSH_ANSWERS.get(run.result or "", ("muted", run.result or "Done"))
        return tone, f"{words} ({run.reason})" if run.reason and tone == "error" else words
    if run.status == "failed":
        return "error", "Failed: couldn't reach Apple, or something went wrong (Admin > Jobs)"
    if run.status == "scheduled":
        return "muted", "Apple couldn't be reached: trying again shortly"
    return "muted", "Waiting for Apple's answer: reload the page"


def _dropped_by_test(run: job_service.LastRun | None) -> bool:
    """Whether a test's last run dropped the phone's token (Apple didn't know it)."""
    return run is not None and run.status == "finished" and run.result == "unregistered"


async def _push_runs(
    queue: Queue, push_devices: list[tuple[Device, str]], tokenless: list[tuple[Device, str]]
) -> dict[str, Any]:
    """The last key checks and each phone's last test, in words, for Admin > Push
    notifications; and the phones whose token their last test dropped (`dropped_devices`: no
    push token, and that test's answer, still kept, is `unregistered`), so "Apple doesn't know
    this phone's token" still shows beside the phone. A phone without a token for any other
    reason (notifications off in the app) isn't listed."""
    checks = {s: followups.apns_check_job_id(s) for s in (False, True)}
    tests = {d.id: followups.push_test_job_id(d.id) for d, _ in [*push_devices, *tokenless]}
    runs = await run_in_threadpool(
        job_service.last_runs, queue, [*checks.values(), *tests.values()]
    )

    def answer(job_id: str) -> dict[str, Any] | None:
        run = runs.get(job_id)
        said = _push_answer(run)
        if said is None or run is None:
            return None
        return {"tone": said[0], "text": said[1], "at": run.ended_at}

    push_tests = {device_id: answer(j) for device_id, j in tests.items()}
    return {
        "apns_checks": {("sandbox" if s else "production"): answer(j) for s, j in checks.items()},
        "push_tests": push_tests,
        "dropped_devices": [
            (d, email) for d, email in tokenless if _dropped_by_test(runs.get(tests[d.id]))
        ],
    }


async def _admin_page(
    request: Request,
    session: SessionDep,
    user: User,
    queue: Queue,
    status_code: int = status.HTTP_200_OK,
    **context: Any,
) -> HTMLResponse:
    push_devices = await devices.reachable(session)
    return render(
        request,
        "admin.html",
        user,
        status_code=status_code,
        users=await users.list_users(session),
        invites=await users.list_invites(session),
        signups_state=await users.signups(session),
        signups_setting=get_settings().signups,
        switches=await conditions.aswitches(session),
        webhooks_on=await webhooks.aenabled(session),
        push_on=await push.aswitch(session),
        push_configured=apns.configured(),
        push_devices=push_devices,
        payload_version=push.PAYLOAD_VERSION,
        client_features=await client_config.features(session),
        **await _push_runs(queue, push_devices, await devices.without_token(session)),
        details_per_night=await server_settings.adetails_per_night(session),
        details_per_day=get_settings().strava_details_per_day,
        trickle_per_day=followups.trickle_per_day(),
        trickle_hour=followups.TRICKLE_HOUR,
        trickle_max=followups.TRICKLE_MAX,
        timezone=get_settings().timezone.key,
        **context,
    )


@router.get("/admin")
async def admin_page(
    request: Request, session: SessionDep, user: WebSuperuser, queue: QueueDep
) -> Response:
    return await _admin_page(request, session, user, queue)


ADMIN_ACTIONS = {"activate": True, "deactivate": False}


@router.post("/admin/users/{user_id}", dependencies=[CSRFChecked])
async def admin_user_action(
    request: Request,
    session: SessionDep,
    user: WebSuperuser,
    queue: QueueDep,
    user_id: uuid.UUID,
    action: Annotated[str, Form()],
) -> Response:
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if action == "logout_all":
        await users.log_out_everywhere(session, target)
        auth_events.logout_everywhere(request, "admin")
        log.info("web.admin_logged_out", by=str(user.id), user_id=str(target.id))
        return redirect("/admin", "user_logged_out")
    if action not in ADMIN_ACTIONS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown action")
    try:
        await users.set_active(session, user, target, ADMIN_ACTIONS[action])
    except users.AdminError as error:
        return await _admin_page(
            request, session, user, queue, status.HTTP_409_CONFLICT, admin_error=str(error)
        )
    log.info("web.admin_user_updated", by=str(user.id), user_id=str(target.id), action=action)
    return redirect("/admin", "user_updated")


@router.post("/admin/signups", dependencies=[CSRFChecked])
async def admin_signups(
    session: SessionDep, user: WebSuperuser, signups: Annotated[str, Form()]
) -> Response:
    """Choose who may sign up, or ("setting") go back to the SIGNUPS setting."""
    if signups == "setting":
        mode: users.SignupMode | None = None
    elif signups in users.SIGNUP_MODES:
        mode = signups
    else:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown sign-up mode")
    now, chosen = await users.set_signups(session, user.id, mode)
    log.info("web.admin_signups", by=str(user.id), signups=now, chosen=chosen)
    return redirect("/admin", "signups_saved", _anchor="signups")


@router.post("/admin/conditions", dependencies=[CSRFChecked])
async def admin_conditions(
    session: SessionDep,
    user: WebSuperuser,
    weather: Annotated[bool, Form()] = False,
    air_quality: Annotated[bool, Form()] = False,
    open_meteo: Annotated[bool, Form()] = False,
) -> Response:
    """Turn weather, air quality or Open-Meteo's lookups on or off for everyone."""
    await conditions.set_switches(session, user.id, weather, air_quality, open_meteo)
    return redirect("/admin", "conditions_saved", _anchor="conditions")


@router.post("/admin/webhooks", dependencies=[CSRFChecked])
async def admin_webhooks(
    session: SessionDep, user: WebSuperuser, enabled: Annotated[bool, Form()] = False
) -> Response:
    """Turn outbound webhook deliveries on or off for everyone."""
    await webhooks.set_enabled(session, user.id, enabled)
    return redirect("/admin", "webhooks_saved", _anchor="webhooks")


@router.post("/admin/push", dependencies=[CSRFChecked])
async def admin_push(
    session: SessionDep, user: WebSuperuser, enabled: Annotated[bool, Form()] = False
) -> Response:
    """Turn push notifications to the phone app on or off for everyone."""
    await push.set_switch(session, user.id, enabled)
    return redirect("/admin", "push_saved", _anchor="push")


@router.post("/admin/client-config", dependencies=[CSRFChecked])
async def admin_client_config(
    session: SessionDep,
    user: WebSuperuser,
    health_sync: Annotated[bool, Form()] = False,
    background_refresh: Annotated[bool, Form()] = False,
    notification_actions: Annotated[bool, Form()] = False,
    verbose_logging: Annotated[bool, Form()] = False,
) -> Response:
    """Turn the phone app's features on or off for everyone (GET /client-config)."""
    changes = {
        "health_sync": health_sync,
        "background_refresh": background_refresh,
        "notification_actions": notification_actions,
        "verbose_logging": verbose_logging,
    }
    await client_config.set_features(session, user.id, dict(changes))
    log.info("web.admin_client_config", by=str(user.id), **changes)
    return redirect("/admin", "client_config_saved", _anchor="phone-app")


@router.post("/admin/push/test", dependencies=[CSRFChecked])
async def admin_push_test(
    session: SessionDep,
    user: WebSuperuser,
    queue: QueueDep,
    device: Annotated[str, Form()],
    kind: Annotated[SampleKind | Literal[""], Form()] = "",
) -> Response:
    """A test notification to one device (any user's) or, with `all`, to every device that can
    get one; with a `kind` (run, workout, yoga), a sample of each owner's newest activity of
    that sport (#58)."""
    try:
        device_id = None if device == "all" else uuid.UUID(device)
    except ValueError:
        return redirect("/admin", "push_test_no_device", _anchor="push")
    try:
        targets = await push.test_targets(session, device_id)
    except push.PushTestError as error:
        return redirect("/admin", f"push_test_{error.reason}", _anchor="push")
    sample = kind or None
    if sample and device_id and await push.anewest(session, targets[0].user_id, sample) is None:
        return redirect("/admin", "push_sample_no_activity", _anchor="push")
    jobs = await run_in_threadpool(followups.queue_test_pushes, queue, targets, sample)
    log.info("web.admin_push_test", by=str(user.id), devices=len(jobs), kind=kind or "test")
    return redirect(
        "/admin", "push_sample_queued" if sample else "push_test_queued", _anchor="push"
    )


@router.post("/admin/push/check", dependencies=[CSRFChecked])
async def admin_push_check(
    user: WebSuperuser, queue: QueueDep, sandbox: Annotated[bool, Form()] = False
) -> Response:
    """Check that Apple takes the APNs key (production, or the sandbox), without a phone."""
    if not apns.configured():
        return redirect("/admin", "apns_check_unconfigured", _anchor="push")
    await run_in_threadpool(followups.queue_apns_check, queue, user.id, sandbox)
    log.info("web.admin_apns_check", by=str(user.id), sandbox=sandbox)
    return redirect("/admin", "apns_check_queued", _anchor="push")


@router.post("/admin/details-trickle", dependencies=[CSRFChecked])
async def admin_details_trickle(
    session: SessionDep,
    user: WebSuperuser,
    per_night: Annotated[int, Form(ge=0, le=followups.TRICKLE_MAX)],
) -> Response:
    """How many older activities get full details each night (0: off)."""
    await server_settings.write(session, user.id, {server_settings.DETAILS_PER_NIGHT: per_night})
    log.info("web.details_trickle", by=str(user.id), per_night=per_night)
    return redirect("/admin", "trickle_saved", _anchor="details-trickle")


# What each kind of job is, for the admin Jobs page (kinds from app.worker.jobs.JOB_KINDS).
JOB_TITLES: dict[str, tuple[str, str]] = {
    "strava_sync": (
        "Strava syncs",
        "Pull activities and gear from Strava, one per user at a time.",
    ),
    "strava_nightly_syncs": (
        "Nightly syncs",
        "If turned on (STRAVA_NIGHTLY_SYNCS) while the Strava webhook is off, each night from "
        "2am, queues a full sync of every linked account (with STRAVA_FORGET_UNLISTED, what they "
        "don't find is checked and deleted if Strava says it's gone).",
    ),
    "strava_unlisted": (
        "Strava deletion checks",
        "If turned on (STRAVA_FORGET_UNLISTED), asks Strava about each activity a sync didn't "
        "list, one call each, and deletes those Strava says are gone.",
    ),
    "strava_webhook": ("Strava webhook events", "One activity created, changed or deleted."),
    "weather": (
        "Weather",
        "The weather at an activity's start, from the National Weather Service.",
    ),
    "air_quality": (
        "Air quality",
        "The air quality at an activity's start, from the EPA's AirNow.",
    ),
    "open_meteo_weather": (
        "Weather (Open-Meteo)",
        "The weather at an activity's start, from Open-Meteo's models.",
    ),
    "open_meteo_air_quality": (
        "Air quality (Open-Meteo)",
        "The air quality at an activity's start, from Open-Meteo's (CAMS) models.",
    ),
    "lookup_missing": (
        "Look up missing",
        "Queues weather and air quality for activities without them, each source on its own "
        "(older ones too where a *_HISTORY setting is on). No Strava calls.",
    ),
    "details": (
        "Full details",
        "Gets an activity's full details from Strava (calories, the description, laps, ...). "
        "One Strava call each, one at a time.",
    ),
    "gear": (
        "Gear",
        "Gets one bike or pair of shoes from Strava (its distance), after a Strava webhook "
        "event, an edit that moved an activity to other gear, or Refresh gear. One Strava call "
        "each, one at a time.",
    ),
    "details_backfill": (
        "Full details for the last N",
        "Queues full details for the newest activities without them, spaced out to leave "
        "Strava's rate limit to syncs.",
    ),
    "details_trickle": (
        "Full details overnight",
        "Each night from 3am, queues full details for older activities, users taking turns "
        "(set on the Users and invites page).",
    ),
    "webhook": (
        "Webhooks",
        "POSTs a new activity, with its full details, weather and air quality, to a URL its "
        "owner set.",
    ),
    "push": (
        "Push notifications",
        "Notifies the owner's phones of a new run, workout or yoga session, to pick its shoes, "
        "a preset or a name (through Apple's push service).",
    ),
    "push_test": (
        "Test notifications",
        "A test notification to one phone, asked for by its app or a superuser (Admin).",
    ),
    "stretch_reminder": (
        "Stretch reminders",
        "Reminds the owner to stretch a while after a run, if there's no stretch workout after "
        "it yet (through Apple's push service). Scheduled for later, so it waits as scheduled.",
    ),
    "sync_done": (
        "Sync finished notifications",
        "Tells the owner's phones that a Strava sync they started finished, and how many new "
        "activities it found (through Apple's push service), if they turned it on.",
    ),
    "check_in_reminders": (
        "Check-in reminder rounds",
        "Once an hour, from the worker's maintenance: queues a check-in reminder for each user "
        "whose reminder hour has come and who has a current injury without a check-in today.",
    ),
    "check_in_reminder": (
        "Check-in reminders",
        "Reminds the owner to check in on a current injury, once a day at the hour they chose "
        "(through Apple's push service). It never names the injury.",
    ),
    "apns_check": (
        "APNs key checks",
        "Whether Apple takes the APNs key, without a phone, asked for on Admin.",
    ),
}


def _retention(seconds: int) -> str:
    """How long finished jobs are kept, for people: "7 days", "12 hours", "1 hour"."""
    days, hours = seconds // 86400, max(1, round(seconds / 3600))
    return f"{days} day{'s' * (days != 1)}" if days else f"{hours} hour{'s' * (hours != 1)}"


@router.get("/admin/jobs")
async def admin_jobs(
    request: Request, session: SessionDep, user: WebSuperuser, queue: QueueDep
) -> Response:
    kinds = await run_in_threadpool(job_service.kind_counts, queue)
    return render(
        request,
        "admin_jobs.html",
        user,
        kinds=kinds,
        titles=JOB_TITLES,
        backfill_counts=BACKFILL_COUNTS,
        switches=await conditions.aswitches(session),
        retention=_retention(get_settings().job_result_ttl_s),
    )


@router.get("/admin/settings")
async def admin_settings(request: Request, session: SessionDep, user: WebSuperuser) -> Response:
    """Every setting: its value (never a secret's), default and where it came from; and the
    server switches."""
    return render(
        request,
        "admin_settings.html",
        user,
        sections=config_view.setting_rows(get_settings()),
        switches=await config_view.switch_rows(session),
        strava_policy=config_view.strava_policy(get_settings()),
        timezone=get_settings().timezone.key,
    )


@router.post("/admin/jobs/retry", dependencies=[CSRFChecked])
async def admin_retry_jobs(
    user: WebSuperuser, queue: QueueDep, kind: Annotated[str, Form()]
) -> Response:
    if kind not in JOB_TITLES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown kind of job")
    n = await run_in_threadpool(job_service.retry_failed, queue, kind)
    log.info("web.jobs_retried", by=str(user.id), kind=kind, count=n)
    msg = "jobs_retried"
    # Only full details can come up short (their daily start times); other kinds all go back.
    if kind == "details":
        left: int = await run_in_threadpool(job_service.count_failed, queue, kind)
        if left:
            msg = "details_retried_some" if n else "details_retried_none"
    return redirect("/admin/jobs", msg, _anchor=kind)


@router.post("/admin/jobs/clear", dependencies=[CSRFChecked])
async def admin_clear_jobs(
    user: WebSuperuser, queue: QueueDep, kind: Annotated[str, Form()]
) -> Response:
    # Any kind the page lists, including an old release's (which can't be retried).
    n = await run_in_threadpool(job_service.clear_failed, queue, kind)
    log.info("web.jobs_cleared", by=str(user.id), kind=kind, count=n)
    return redirect("/admin/jobs", "jobs_cleared", _anchor=kind)


@router.post("/admin/jobs/cleanup", dependencies=[CSRFChecked])
async def admin_clean_up_jobs(user: WebSuperuser, queue: QueueDep) -> Response:
    n = await run_in_threadpool(job_service.clean_up, queue)
    log.info("web.jobs_cleaned", by=str(user.id), abandoned=n)
    return redirect("/admin/jobs", "jobs_checked")


@router.post("/admin/details/backfill", dependencies=[CSRFChecked])
async def admin_backfill_details(
    user: WebSuperuser, queue: QueueDep, count: Annotated[int, Form(ge=1, le=BACKFILL_MAX)]
) -> Response:
    queued = await run_in_threadpool(
        enqueue_once, queue, followups.backfill_key(None), followups.backfill_details, None, count
    )
    log.info("web.details_backfill", by=str(user.id), count=count)
    msg = "details_backfill_queued" if queued.created else "details_backfill_running"
    return redirect("/admin/jobs", msg, _anchor="details_backfill")


@router.post("/admin/conditions/missing", dependencies=[CSRFChecked])
async def admin_lookup_missing(user: WebSuperuser, queue: QueueDep) -> Response:
    queued = await run_in_threadpool(
        enqueue_once, queue, followups.missing_key(None), followups.lookup_missing, None
    )
    msg = "lookups_queued" if queued.created else "lookups_running"
    return redirect("/admin/jobs", msg, _anchor="lookup_missing")


@router.post("/admin/invites", dependencies=[CSRFChecked])
async def admin_create_invite(
    request: Request,
    session: SessionDep,
    user: WebSuperuser,
    queue: QueueDep,
    redis: RedisDep,
    note: Annotated[str | None, Form()] = None,
    days: Annotated[int, Form(ge=1, le=90)] = 7,
    client_id: Annotated[str | None, Form(max_length=100)] = None,
) -> Response:
    """A new invite, its code shown in this response only (and to the same form sent again,
    its client_id, for 10 minutes)."""
    try:
        invite, code, new = await users.create_invite(
            session, redis, user, note, days, client_id or None
        )
    except users.InviteShownAlready:
        return await _admin_page(
            request,
            session,
            user,
            queue,
            status.HTTP_409_CONFLICT,
            invite_error=INVITE_SENT_TWICE,
        )
    if new:
        log.info("web.invite_created", by=str(user.id), invite_id=str(invite.id))
    # The code is shown in this response only (no redirect).
    link = app_links.signup_link(str(request.base_url), code)
    response = await _admin_page(
        request,
        session,
        user,
        queue,
        new_code=code,
        new_note=invite.note,
        new_link=link,
        new_qr=pairing.qr_svg(link, "QR code: scan it with the phone app to sign up"),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/admin/bug-reports")
async def admin_bug_reports(
    request: Request,
    session: SessionDep,
    user: WebSuperuser,
    signature: Annotated[
        str | None, Query(min_length=1, max_length=SIGNATURE_MAX, pattern=SIGNATURE_PATTERN)
    ] = None,
) -> Response:
    """Bug reports from the phone app, newest first: the same crash (a signature) once, its
    newest, with how many times; or with `signature`, every report of that crash."""
    reports = await bug_reports.list_reports(session, signature)
    if signature is None:
        seen: set[str] = set()
        shown = []
        for report in reports:
            if report.signature is None or report.signature not in seen:
                shown.append(report)
            if report.signature is not None:
                seen.add(report.signature)
        reports = shown
    return render(
        request,
        "admin_bug_reports.html",
        user,
        reports=reports,
        signature=signature,
        max_stored=bug_reports.MAX_STORED,
        crash_max_stored=bug_reports.CRASH_MAX_STORED,
    )


@router.post("/admin/bug-reports/delete-crash", dependencies=[CSRFChecked])
async def admin_delete_crash_reports(
    session: SessionDep,
    user: WebSuperuser,
    signature: Annotated[
        str, Form(min_length=1, max_length=SIGNATURE_MAX, pattern=SIGNATURE_PATTERN)
    ],
) -> Response:
    """Delete every stored report of the same crash (its signature)."""
    await bug_reports.delete_signature(session, signature)
    return redirect("/admin/bug-reports", "bug_reports_of_crash_deleted")


@router.get("/admin/bug-reports/{report_id}")
async def admin_bug_report(
    request: Request, session: SessionDep, user: WebSuperuser, report_id: uuid.UUID
) -> Response:
    report = await bug_reports.get(session, report_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bug report not found")
    response = render(request, "admin_bug_report.html", user, report=report)
    response.headers["Cache-Control"] = "no-store"  # someone's logs
    return response


@router.post("/admin/bug-reports/{report_id}/delete", dependencies=[CSRFChecked])
async def admin_delete_bug_report(
    session: SessionDep, user: WebSuperuser, report_id: uuid.UUID
) -> Response:
    if not await bug_reports.delete(session, report_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Bug report not found")
    return redirect("/admin/bug-reports", "bug_report_deleted")


@router.post("/admin/invites/{invite_id}/delete", dependencies=[CSRFChecked])
async def admin_delete_invite(
    session: SessionDep, user: WebSuperuser, invite_id: uuid.UUID
) -> Response:
    if not await users.delete_invite(session, invite_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invite not found")
    return redirect("/admin", "invite_withdrawn", _anchor="invites")


def error_page(request: Request, status_code: int, detail: str) -> HTMLResponse:
    """An HTML error page, for GUI requests that fail (see create_app)."""
    return render(
        request, "error.html", None, status_code=status_code, code=status_code, detail=detail
    )
