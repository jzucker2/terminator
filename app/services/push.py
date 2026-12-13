"""Push notifications to the phone app: which new activities get one, what it says and offers,
and sending it to each of the owner's devices (services/apns.py). Sync, for jobs (see
`followups.send_push`); the switch for everyone has async reads for the API and GUI.

A new activity gets a notification when all of these hold:

- the server set up APNs (the APNS_* settings) and no superuser turned it off for everyone
  (server setting `push_enabled`);
- its owner turned on `notify_new_activities` (off by default), and is active;
- it's recent (FOLLOWUP_MAX_AGE_DAYS: never a full sync's history) and of a sport below;
- the owner set `notify_always`, or something is missing (`missing`);
- the owner has a device with a push token.

What each sport gets (the category, which the phone app registers with its actions):

- runs (Run, TrailRun, VirtualRun): their shoes (active running gear, if the owner let us
  write to Strava) and a new name. Missing: no shoes, or the default ones (Strava's primary
  or ours, which Strava may have put on by itself), or still Strava's name.
- workouts (Workout, WeightTraining): the owner's name presets for that sport; picking one
  renames the activity to it. Missing: not named with a preset.
- yoga: a new name. Missing: still Strava's name.

The payload says what to offer (`terminator` in it, PAYLOAD_VERSION); the app calls the usual
endpoints with what was picked (docs/push-notifications.md). Names of the activity, shoes and
presets go to Apple to reach the phone: that's on the privacy page.
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any

import structlog
from redis import Redis
from sqlalchemy import update
from sqlmodel import Session, col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import time as server_time
from app.models import Device, StravaAccount, StravaActivity, StravaGear, User
from app.models.strava import garmin_attribution, is_generic_name
from app.services import apns, conditions, presets, server_settings, strava
from app.services.gear import ACTIVE, DEFAULT, RUNNING

log = structlog.get_logger(__name__)

PAYLOAD_VERSION = 1  # bump when a change could break the phone app
RUN_SPORTS = frozenset({"Run", "TrailRun", "VirtualRun"})
WORKOUT_SPORTS = frozenset({"Workout", "WeightTraining"})
YOGA_SPORTS = frozenset({"Yoga"})
SHOES_MAX = 6  # a notification shows only a few actions
PRESETS_MAX = 8
THREAD = "terminator.activities"  # groups them in Notification Center


class Category(StrEnum):
    """What the app registers actions for (UNNotificationCategory identifiers)."""

    run = "terminator.run"
    workout = "terminator.workout"
    yoga = "terminator.yoga"
    test = "terminator.test"


class Missing(StrEnum):
    shoes = "shoes"  # none, or the default ones
    name = "name"  # still the name Strava gave it
    preset = "preset"  # not named with a preset


def category_for(sport_type: str | None) -> Category | None:
    sport = sport_type or ""
    if sport in RUN_SPORTS:
        return Category.run
    if sport in WORKOUT_SPORTS:
        return Category.workout
    if sport in YOGA_SPORTS:
        return Category.yoga
    return None


# --- The switch for everyone (server_settings) -----------------------------------------


def enabled(session: Session) -> bool:
    """Whether APNs is set up and a superuser left notifications on for everyone."""
    if not apns.configured():
        return False
    return bool(server_settings.read(session, server_settings.PUSH)[server_settings.PUSH])


async def aenabled(session: AsyncSession) -> bool:
    """`enabled`, for the API and GUI."""
    return apns.configured() and await aswitch(session)


async def aswitch(session: AsyncSession) -> bool:
    """The superusers' switch alone (on by default), set up or not."""
    return bool((await server_settings.aread(session, server_settings.PUSH))[server_settings.PUSH])


async def set_switch(session: AsyncSession, by: uuid.UUID, on: bool) -> bool:
    await server_settings.write(session, by, {server_settings.PUSH: on})
    log.info("push.switch_set", by=str(by), enabled=on)
    return on


# --- What a notification says and offers -----------------------------------------------


@dataclass(frozen=True)
class Shoe:
    id: str
    name: str
    default: bool


@dataclass
class Notification:
    category: Category
    missing: list[Missing]
    payload: dict[str, Any] = field(default_factory=dict)


def _shoes(session: Session, user_id: uuid.UUID) -> list[Shoe]:
    """The owner's active running gear, the default first, then by name."""
    rows = session.exec(
        select(StravaGear, DEFAULT).where(col(StravaGear.user_id) == user_id, ACTIVE, RUNNING)
    ).all()
    shoes = [Shoe(g.strava_id, g.name or g.strava_id, bool(default)) for g, default in rows]
    shoes.sort(key=lambda s: (not s.default, s.name.casefold()))
    return shoes


def _offered(shoes: list[Shoe], current: str | None) -> list[Shoe]:
    """At most SHOES_MAX, always with the activity's own if it's among them (in place of the
    last), so the app can show which it has."""
    offered = shoes[:SHOES_MAX]
    if current and all(s.id != current for s in offered):
        own = next((s for s in shoes if s.id == current), None)
        if own is not None:
            offered[-1] = own
    return offered


def _default_gear(session: Session, user_id: uuid.UUID, gear_id: str) -> bool:
    """Whether the activity's gear is a default: Strava's primary (which Strava puts on new
    activities by itself) or ours."""
    row = session.exec(
        select(StravaGear, DEFAULT).where(
            col(StravaGear.user_id) == user_id, col(StravaGear.strava_id) == gear_id
        )
    ).first()
    if row is None:
        return False
    gear, default = row
    return bool(gear.primary) or bool(default)


def missing(session: Session, user: User, activity: StravaActivity) -> list[Missing]:
    """What's missing from a new activity, for its sport (see the module docstring)."""
    category = category_for(activity.sport_type)
    name = activity.local_name or activity.name
    found: list[Missing] = []
    if category is Category.run:
        if activity.gear_id is None or _default_gear(session, user.id, activity.gear_id):
            found.append(Missing.shoes)
        if is_generic_name(name):
            found.append(Missing.name)
    elif category is Category.workout:
        if activity.preset_name is None and presets.find(user, name or "") is None:
            found.append(Missing.preset)
    elif category is Category.yoga and is_generic_name(name):
        found.append(Missing.name)
    return found


def _alert_body(category: Category, offers_shoes: bool) -> str:
    if category is Category.run:
        return "Pick the shoes or rename it." if offers_shoes else "Rename it."
    if category is Category.workout:
        return "Which workout was it?"
    return "Give it a name?"


def build(
    session: Session, user: User, activity: StravaActivity, *, can_write: bool
) -> Notification | str:
    """The notification for a new activity, or why there's none: `not_eligible` (a sport
    without one), `nothing_missing` (and the owner wants them only then)."""
    category = category_for(activity.sport_type)
    if category is None:
        return "not_eligible"
    gaps = missing(session, user, activity)
    if not gaps and not user.notify_always:
        return "nothing_missing"
    offer: dict[str, Any] = {}
    if category is Category.run:
        shoes = _offered(_shoes(session, user.id), activity.gear_id) if can_write else []
        if shoes:
            offer["shoes"] = [
                {"id": s.id, "name": s.name, "current": s.id == activity.gear_id} for s in shoes
            ]
        offer["rename"] = True
    elif category is Category.workout:
        names = presets.for_sport(user, activity.sport_type)[:PRESETS_MAX]
        if not names:
            return "not_eligible"  # nothing to pick from
        offer["presets"] = names
    else:
        offer["rename"] = True
    name = activity.local_name or activity.name or "New activity"
    alert: dict[str, Any] = {"title": name, "body": _alert_body(category, "shoes" in offer)}
    attribution = garmin_attribution(activity.device_name)
    if attribution:
        alert["subtitle"] = attribution
    payload = {
        "aps": {
            "alert": alert,
            "category": category.value,
            "sound": "default",
            "thread-id": THREAD,
        },
        "terminator": {
            "v": PAYLOAD_VERSION,
            "event": "activity.created",
            "activity_id": str(activity.id),
            "sport_type": activity.sport_type,
            "missing": [m.value for m in gaps],
            # Rename on Strava too (POST /activities/{id}/rename with strava: true), or here
            # only, when the owner hasn't let us write to Strava.
            "rename_on_strava": can_write,
            **offer,
        },
    }
    _fit(payload)
    return Notification(category, gaps, payload)


def _fit(payload: dict[str, Any]) -> None:
    """Keep under APNs's 4 KB by dropping the last choices (long preset or shoe names), never
    the run's current shoes."""
    ours = payload["terminator"]
    while len(apns.encode(payload)) > apns.PAYLOAD_MAX:
        presets_ = ours.get("presets", [])
        others = [i for i, s in enumerate(ours.get("shoes", [])) if not s["current"]]
        if len(presets_) > 1:
            presets_.pop()
        elif len(ours.get("shoes", [])) > 1 and others:
            ours["shoes"].pop(others[-1])
        else:
            alert = payload["aps"]["alert"]
            alert["title"] = alert["title"][:100]
            return


def hello_payload() -> dict[str, Any]:
    return {
        "aps": {
            "alert": {"title": "Notifications work", "body": "This phone gets them."},
            "category": Category.test.value,
            "sound": "default",
        },
        "terminator": {"v": PAYLOAD_VERSION, "event": "test"},
    }


# --- Sending (jobs) ----------------------------------------------------------------------


def _devices(session: Session, user_id: uuid.UUID, only: uuid.UUID | None = None) -> list[Device]:
    query = select(Device).where(Device.user_id == user_id, col(Device.push_token).is_not(None))
    if only is not None:
        query = query.where(Device.id == only)
    return list(session.exec(query))


def _forget(session: Session, device: Device, token: str) -> None:
    """Apple doesn't know the token: drop it, unless the app sent a new one meanwhile."""
    session.exec(
        update(Device)
        .where(col(Device.id) == device.id, col(Device.push_token) == token)
        .values(push_token=None)
    )
    session.commit()
    log.info("push.token_forgotten", device_id=str(device.id))


def deliver(
    session: Session,
    redis: Redis,
    devices: list[Device],
    payload: dict[str, Any],
    collapse_id: str | None,
) -> str:
    """Send to each device. Returns the job's result: `sent` if any device took it, else what
    Apple said (auth_failed before refused before unregistered). Raises
    ApnsUnavailableError, after trying every device, if any couldn't be reached, so the job
    retries (a device that took it gets it again, replacing it: same collapse id)."""
    answers: list[apns.Result] = []
    unavailable: apns.ApnsUnavailableError | None = None
    with apns.new_client() as client:
        for device in devices:
            token = device.push_token
            if token is None:
                continue
            try:
                answer = apns.send(
                    client,
                    redis,
                    token,
                    payload,
                    sandbox=device.push_sandbox,
                    collapse_id=collapse_id,
                )
            except apns.ApnsUnavailableError as e:
                unavailable = e
                continue
            if answer.result is apns.Result.unregistered:
                _forget(session, device, token)
            answers.append(answer.result)
    if apns.Result.sent in answers:
        if unavailable is not None:
            raise unavailable
        return "sent"
    if unavailable is not None:
        raise unavailable
    for result in (apns.Result.auth_failed, apns.Result.refused, apns.Result.unregistered):
        if result in answers:
            return result.value
    return "no_device"


def notify_new_activity(
    session: Session, redis: Redis, activity_id: uuid.UUID, now: datetime | None = None
) -> str:
    """The follow-up job's work: check everything again (it may have changed since it was
    queued), build the notification and send it. Returns the result counted for it."""
    if not enabled(session):
        return "off"
    activity = session.get(StravaActivity, activity_id)
    if activity is None:
        return "gone"
    user = session.get(User, activity.user_id)
    if user is None or not user.is_active:
        return "inactive"
    if not user.notify_new_activities:
        return "off"
    if not conditions.recent(activity, now or server_time.now()):
        return "not_eligible"
    account = session.exec(select(StravaAccount).where(StravaAccount.user_id == user.id)).first()
    built = build(
        session, user, activity, can_write=account is not None and strava.can_write(account)
    )
    if isinstance(built, str):
        return built
    devices = _devices(session, user.id)
    if not devices:
        return "no_device"
    result = deliver(session, redis, devices, built.payload, str(activity.id))
    log.info(
        "push.activity_sent",
        user_id=str(user.id),
        category=built.category.value,
        devices=len(devices),
        result=result,
    )
    return result


def send_test(session: Session, redis: Redis, user_id: uuid.UUID, device_id: uuid.UUID) -> str:
    """A test notification to one of the user's devices (from the app's settings)."""
    if not enabled(session):
        return "off"
    devices = _devices(session, user_id, only=device_id)
    if not devices:
        return "no_device"
    return deliver(session, redis, devices, hello_payload(), None)
