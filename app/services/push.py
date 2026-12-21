"""Push notifications to the phone app: which new activities get one, what it says and offers,
and sending it to each of the owner's devices (services/apns.py). Sync, for jobs (see
`followups.send_push`); the switch for everyone has async reads for the API and GUI.

A new activity gets a notification when all of these hold:

- the server set up APNs (the APNS_* settings) and no superuser turned it off for everyone
  (server setting `push_enabled`);
- its owner turned on `notify_new_activities` (off by default), and is active;
- it's recent (FOLLOWUP_MAX_AGE_DAYS: never a full sync's history) and of a sport below;
- the owner set `notify_always` (or, for a run, `notify_run_always`), or something is missing
  (`missing`);
- the owner left that kind on (`notify_run_shoes`, `notify_run_rename`, `notify_workout`,
  `notify_yoga`: all on by default; `KIND_SWITCHES`);
- the owner has a device with a push token.

What each sport gets (the category, which the phone app registers with its actions):

- runs (Run, TrailRun, VirtualRun): two notifications, one for each kind of action, since
  iOS shows only one kind well on a notification (a text field swallows a list of buttons):
  their shoes (active running gear, if the owner let us write to Strava), when the shoes are
  missing: none, or the default ones (Strava's primary or ours, which Strava may have put on
  by itself); and a new name, when it's still Strava's name.
- workouts (Workout, WeightTraining): the owner's name presets for that sport; picking one
  renames the activity to it. Missing: not named with a preset.
- yoga: a new name. Missing: still Strava's name.

The post-run stretch (`stretch_reminders`, on by default): a run with no stretch workout after
it (a workout or weight training whose name or preset has "stretch" in it, starting after the
run began and within the owner's `stretch_window_h` hours of its end; `stretched`) is missing
one (`stretch`), always, as the filters and Home show it. It doesn't make the run's own
notifications go. With notifications on, a recent run also gets a reminder of its own
(`remind_stretch`, terminator.run.stretch), a while after it ends (`stretch_reminder_at`), sent
only if there's still no stretch and the window hasn't passed.

Two more kinds, each off until the user turns it on, and not tied to `notify_new_activities`:

- a Strava sync the user started (Integrations' Sync, POST /strava/sync, linking Strava)
  finishing (`notify_sync_done`, terminator.sync.done): how many new activities it found.
  Never the nightly syncs or webhook events (each new activity has its own).
- a daily reminder to check in on an injury (`check_in_reminders`, terminator.injury.check_in),
  at the user's `check_in_reminder_hour` in their time zone, when they have a current
  injury without a check-in that day. It never names an injury (health data): the payload
  has only their ids.

The payload says what to offer (`terminator` in it, PAYLOAD_VERSION); the app calls the usual
endpoints with what was picked (docs/push-notifications.md). Names of the activity, shoes and
presets go to Apple to reach the phone: that's on the privacy page.
"""

import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from enum import StrEnum
from functools import partial
from typing import Any, Protocol

import structlog
from redis import Redis
from sqlalchemy import ColumnElement, false, func, literal_column, update
from sqlalchemy.orm import aliased
from sqlmodel import Session, col, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel.sql.expression import SelectOfScalar

from app.core import time as server_time
from app.models import (
    Device,
    Injury,
    InjuryCheckIn,
    StravaAccount,
    StravaActivity,
    StravaGear,
    User,
)
from app.models.device import SampleKind
from app.models.strava import garmin_attribution, is_generic_name
from app.models.user import NOTIFIED_AT_COLUMNS
from app.services import apns, conditions, devices, presets, server_settings, strava
from app.services.gear_sql import ACTIVE, DEFAULT, RUNNING

log = structlog.get_logger(__name__)

# Bump when a change could break the phone app. 2 (0.43.0): a run's shoes and name come in
# two notifications (terminator.run.shoes, terminator.run.rename), not one terminator.run.
PAYLOAD_VERSION = 2
RUN_SPORTS = frozenset({"Run", "TrailRun", "VirtualRun"})
WORKOUT_SPORTS = frozenset({"Workout", "WeightTraining"})
YOGA_SPORTS = frozenset({"Yoga"})
SHOES_MAX = 6  # a notification shows only a few actions
PRESETS_MAX = 8
THREAD = "terminator.activities"  # groups them in Notification Center
SYNC_THREAD = "terminator.sync"
INJURY_THREAD = "terminator.injuries"
STRETCH_WORD = "stretch"  # in a workout's name or preset: it's a post-run stretch
# The stretch reminder goes this long after the run ends, or halfway through a shorter window.
STRETCH_REMIND_AFTER = timedelta(hours=1)


class Sport(StrEnum):
    """The sports that get notifications."""

    run = "run"
    workout = "workout"
    yoga = "yoga"


class Category(StrEnum):
    """What the app registers actions for (UNNotificationCategory identifiers)."""

    run_shoes = "terminator.run.shoes"
    run_rename = "terminator.run.rename"
    workout = "terminator.workout"
    yoga = "terminator.yoga"
    run_stretch = "terminator.run.stretch"  # the post-run stretch reminder: no actions
    sync_done = "terminator.sync.done"  # a sync the user started finished: no actions
    injury_check_in = "terminator.injury.check_in"  # a reminder to check in on an injury
    test = "terminator.test"


# What each kind is called: Settings' notification switches (the four that have one there),
# and GET /labels (all of them), for the phone app. The server is the source of truth for
# notifications' words (these, BODIES, hello_payload's): docs/push-notifications.md ("Wording")
# lists them (a test checks it), and the app takes them from there.
KIND_LABELS = {
    Category.run_shoes: "A run's shoes",
    Category.run_rename: "A run's name",
    Category.workout: "A workout's preset",
    Category.yoga: "A yoga session's name",
    Category.run_stretch: "Stretch after a run",
    Category.sync_done: "A Strava sync finishing",
    Category.injury_check_in: "Checking in on an injury",
    Category.test: "Test notification",
}


class Missing(StrEnum):
    shoes = "shoes"  # none, or the default ones
    name = "name"  # still the name Strava gave it
    preset = "preset"  # not named with a preset
    stretch = "stretch"  # a run with no post-run stretch after it (`stretched`)


# Each kind of notification's switch (a User column: a new activity's kinds and the stretch on
# by default, with notify_new_activities; a sync finishing and check-in reminders off, on their
# own) and when one was last sent (a User column, set when Apple takes one; samples don't
# count). Those derived from Strava (NOTIFIED_AT_COLUMNS) are cleared when it's unlinked.
KIND_SWITCHES = {
    Category.run_shoes: "notify_run_shoes",
    Category.run_rename: "notify_run_rename",
    Category.workout: "notify_workout",
    Category.yoga: "notify_yoga",
    Category.run_stretch: "stretch_reminders",  # also whether runs miss a stretch at all
    Category.sync_done: "notify_sync_done",
    Category.injury_check_in: "check_in_reminders",
}
KIND_SENT = dict(
    zip(
        (
            Category.run_shoes,
            Category.run_rename,
            Category.workout,
            Category.yoga,
            Category.run_stretch,
            Category.sync_done,
        ),
        NOTIFIED_AT_COLUMNS,
        strict=True,
    )
) | {Category.injury_check_in: "check_in_notified_at"}
SPORT_CATEGORIES = {
    Sport.run: (Category.run_shoes, Category.run_rename),
    Sport.workout: (Category.workout,),
    Sport.yoga: (Category.yoga,),
}


def wants(user: User, category: Category) -> bool:
    """Whether the user left this kind of notification on."""
    return bool(getattr(user, KIND_SWITCHES[category]))


def wants_sport(user: User, sport: Sport) -> bool:
    """Whether any of the sport's kinds is on (a run's: shoes or rename)."""
    return any(wants(user, c) for c in SPORT_CATEGORIES[sport])


def sport_for(sport_type: str | None) -> Sport | None:
    sport = sport_type or ""
    if sport in RUN_SPORTS:
        return Sport.run
    if sport in WORKOUT_SPORTS:
        return Sport.workout
    if sport in YOGA_SPORTS:
        return Sport.yoga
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
    # APNs's collapse id: the activity's id, with ":shoes" or ":rename" for a run's two, so a
    # resend replaces the same one and never the other.
    collapse_id: str = ""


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


def default_gear(user_id: uuid.UUID) -> SelectOfScalar[str]:
    """The ids of the user's default gear: Strava's primary (which Strava puts on new activities
    by itself) or ours. A run with one of them counts as missing its shoes. One query for any
    number of activities, in a sync or an async session."""
    return select(StravaGear.strava_id).where(
        col(StravaGear.user_id) == user_id,
        func.coalesce(col(StravaGear.primary), false()) | DEFAULT,
    )


class Named(Protocol):
    """What `gaps` reads of an activity: a stored one, or one the API returns."""

    sport_type: str | None
    name: str | None
    local_name: str | None
    preset_name: str | None
    gear_id: str | None


def stretch_deadline_sql(window_h: int) -> ColumnElement[datetime | None]:
    """`stretch_deadline` in SQL, for the run (the StravaActivity row of the query it's in)."""
    seconds = func.coalesce(col(StravaActivity.elapsed_time_s), 0) + window_h * 3600
    deadline: ColumnElement[datetime | None] = col(
        StravaActivity.start_date
    ) + seconds * literal_column("interval '1 second'")
    return deadline


def stretched(window_h: int) -> ColumnElement[bool]:
    """Whether the run (the StravaActivity row of the query this is in) has a post-run stretch
    after it: a workout of its owner's whose shown name or preset has "stretch" in it (case
    ignored), starting after the run began and at most `window_h` hours after it ended. The
    one rule for `missing`, the filters and the reminder, in SQL."""
    w = aliased(StravaActivity, name="stretch")
    shown = func.lower(func.coalesce(func.nullif(col(w.local_name), ""), col(w.name), ""))
    preset = func.lower(func.coalesce(col(w.preset_name), ""))
    run_start = col(StravaActivity.start_date)
    deadline = stretch_deadline_sql(window_h)
    return (
        select(w.id)
        .where(
            col(w.user_id) == col(StravaActivity.user_id),
            col(w.id) != col(StravaActivity.id),
            col(w.sport_type).in_(WORKOUT_SPORTS),
            shown.contains(STRETCH_WORD) | preset.contains(STRETCH_WORD),
            col(w.start_date) > run_start,
            col(w.start_date) <= deadline,
        )
        .exists()
    )


def unstretched(user: User, ids: Collection[uuid.UUID]) -> SelectOfScalar[uuid.UUID] | None:
    """The ids, of `ids`, of runs with no post-run stretch after them, or None if the user
    turned the stretch off (then no run misses one). One query for any number of activities,
    in a sync or an async session."""
    if not user.stretch_reminders or not ids:
        return None
    return select(StravaActivity.id).where(
        col(StravaActivity.id).in_(list(ids)),
        col(StravaActivity.sport_type).in_(RUN_SPORTS),
        ~stretched(user.stretch_window_h),
    )


def stretch_window(user: User) -> int | None:
    """The user's stretch window in hours, or None with the stretch off (for filters)."""
    return user.stretch_window_h if user.stretch_reminders else None


def stretch_deadline(user: User, activity: StravaActivity) -> datetime | None:
    """When the run's stretch window ends (`stretch_window_h` after it ended), or None
    without a start."""
    if activity.start_date is None:
        return None
    ended = activity.start_date + timedelta(seconds=activity.elapsed_time_s or 0)
    return ended + timedelta(hours=user.stretch_window_h)


def stretch_reminder_at(user: User, activity: StravaActivity) -> datetime | None:
    """When the run's stretch reminder goes: STRETCH_REMIND_AFTER after it ended, or halfway
    through a shorter window. None without a start."""
    if activity.start_date is None:
        return None
    ended = activity.start_date + timedelta(seconds=activity.elapsed_time_s or 0)
    return ended + min(STRETCH_REMIND_AFTER, timedelta(hours=user.stretch_window_h) / 2)


def missing(session: Session, user: User, activity: StravaActivity) -> list[Missing]:
    """What's missing from a new activity, for its sport (see the module docstring)."""
    defaults = set(session.exec(default_gear(user.id)).all()) if activity.gear_id else set()
    query = (
        unstretched(user, [activity.id]) if sport_for(activity.sport_type) is Sport.run else None
    )
    no_stretch = query is not None and session.exec(query).first() is not None
    return gaps(user, activity, defaults, no_stretch=no_stretch)


def gaps(
    user: User, activity: Named, default_gear_ids: Collection[str], *, no_stretch: bool = False
) -> list[Missing]:
    """What's missing from an activity, for its sport, given the ids of the user's default gear
    (`default_gear`) and, for a run, whether it has no post-run stretch after it
    (`unstretched`, a query: it depends on other activities). The rules for notifications and
    for `missing` in the API alike, and in SQL for `?missing=` (`activities.missing_clause`):
    change the two together."""
    sport = sport_for(activity.sport_type)
    name = activity.local_name or activity.name
    found: list[Missing] = []
    if sport is Sport.run:
        if activity.gear_id is None or activity.gear_id in default_gear_ids:
            found.append(Missing.shoes)
        if is_generic_name(name):
            found.append(Missing.name)
        if no_stretch and user.stretch_reminders:
            found.append(Missing.stretch)
    elif sport is Sport.workout:
        if activity.preset_name is None and presets.find(user, name or "") is None:
            found.append(Missing.preset)
    elif sport is Sport.yoga and is_generic_name(name):
        found.append(Missing.name)
    return found


BODIES = {
    Category.run_shoes: "Which shoes did you wear?",
    Category.run_rename: "Give it a name?",
    Category.workout: "Which workout was it?",
    Category.yoga: "Give it a name?",
    Category.run_stretch: "Time for your post-run stretch.",
    Category.sync_done: "New activities: {count}.",  # how many the sync found
    Category.injury_check_in: "How are you feeling today?",
}
# The titles of the kinds that aren't about one activity (those have its name).
TITLES = {
    Category.sync_done: "Strava sync done",
    Category.injury_check_in: "Injury check-in",
}


def build(
    session: Session,
    user: User,
    activity: StravaActivity,
    *,
    can_write: bool,
    sample: bool = False,
    asked: bool = False,
) -> list[Notification] | str:
    """The notifications for a new activity (a run's shoes and name come in one each), or why
    there's none: `not_eligible` (a sport without them, or nothing to offer), `off` (the owner
    turned off every kind it would get), `nothing_missing` (and the owner wants them only then).
    A `sample` (`send_sample`) offers everything, as with `notify_always`, whatever kinds are
    on, and says it's a sample. One the owner `asked` for again (`POST /activities/{id}/notify`)
    offers everything too, whatever kinds are on, as a real one."""
    sport = sport_for(activity.sport_type)
    if sport is None:
        return "not_eligible"
    chosen = sample or asked  # this activity's, asked for: every kind
    if not chosen and not wants_sport(user, sport):
        return "off"
    gaps = missing(session, user, activity)
    everything = user.notify_always or chosen or (sport is Sport.run and user.notify_run_always)
    # A stretch has its own reminder (`remind_stretch`), later: it doesn't make these go.
    if not [g for g in gaps if g is not Missing.stretch] and not everything:
        return "nothing_missing"
    wanted = set(gaps) if not everything else set(Missing)
    offers: list[tuple[Category, dict[str, Any]]] = []
    if sport is Sport.run:
        shoes = _offered(_shoes(session, user.id), activity.gear_id) if can_write else []
        if shoes and Missing.shoes in wanted:
            choices = [
                {"id": s.id, "name": s.name, "current": s.id == activity.gear_id} for s in shoes
            ]
            offers.append((Category.run_shoes, {"shoes": choices}))
        if Missing.name in wanted:
            offers.append((Category.run_rename, {"rename": True}))
    elif sport is Sport.workout:
        names = presets.for_sport(user, activity.sport_type)[:PRESETS_MAX]
        if names:
            offers.append((Category.workout, {"presets": names}))
    else:
        offers.append((Category.yoga, {"rename": True}))
    if not offers:
        return "not_eligible"  # nothing to pick from (no presets; no shoes to offer)
    if not chosen:
        offers = [(c, o) for c, o in offers if wants(user, c)]
        if not offers:
            return "off"  # what it would get, the owner turned off (a run's shoes, say)
    built = []
    for category, offer in offers:
        payload = _payload(activity, category, gaps, offer, can_write=can_write)
        if sample:
            payload["aps"]["alert"]["title"] = SAMPLE_TITLE + payload["aps"]["alert"]["title"]
            payload["terminator"]["sample"] = True
        _fit(payload)
        collapse = str(activity.id)
        if category in (Category.run_shoes, Category.run_rename):
            collapse += ":" + category.value.rsplit(".", 1)[1]
        built.append(Notification(category, gaps, payload, collapse))
    return built


def _payload(
    activity: StravaActivity,
    category: Category,
    gaps: list[Missing],
    offer: dict[str, Any],
    *,
    can_write: bool,
) -> dict[str, Any]:
    name = activity.local_name or activity.name or "New activity"
    alert: dict[str, Any] = {"title": name, "body": BODIES[category]}
    attribution = garmin_attribution(activity.device_name)
    if attribution:
        alert["subtitle"] = attribution
    return {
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
            # Everything missing from the activity, not only what this one offers.
            "missing": [m.value for m in gaps],
            # Rename on Strava too (POST /activities/{id}/rename with strava: true), or here
            # only, when the owner hasn't let us write to Strava.
            "rename_on_strava": can_write,
            **offer,
        },
    }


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


SAMPLE_TITLE = "Sample: "  # before a sample's title (send_sample)


SAMPLE_SPORTS = {
    SampleKind.run: RUN_SPORTS,
    SampleKind.workout: WORKOUT_SPORTS,
    SampleKind.yoga: YOGA_SPORTS,
}


def _newest_query(user_id: uuid.UUID, kind: SampleKind) -> SelectOfScalar[StravaActivity]:
    return (
        select(StravaActivity)
        .where(
            col(StravaActivity.user_id) == user_id,
            col(StravaActivity.sport_type).in_(SAMPLE_SPORTS[kind]),
        )
        .order_by(col(StravaActivity.start_date).desc().nulls_last(), col(StravaActivity.id))
        .limit(1)
    )


async def anewest(
    session: AsyncSession, user_id: uuid.UUID, kind: SampleKind
) -> StravaActivity | None:
    """The user's newest activity of `kind`'s sport, which a sample is built from."""
    return (await session.exec(_newest_query(user_id, kind))).first()


async def resend_refusal(session: AsyncSession, user: User, activity: StravaActivity) -> str | None:
    """Why this activity's notifications can't be sent again now (`POST /activities/{id}/notify`,
    the activity page's button), or None: `sport` (its sport gets none), `no_presets` (a
    workout whose sport type has no name presets: nothing to offer, as `build` would find),
    `off` (APNs isn't set up, or a superuser turned notifications off), `no_device` (no phone
    with a push token)."""
    sport = sport_for(activity.sport_type)
    if sport is None:
        return "sport"
    if sport is Sport.workout and not presets.for_sport(user, activity.sport_type):
        return "no_presets"
    if not await aenabled(session):
        return "off"
    query = select(Device.id).where(Device.user_id == user.id, col(Device.push_token).is_not(None))
    if (await session.exec(query)).first() is None:
        return "no_device"
    return None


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


def reads_payload(device: Device) -> bool:
    """Whether the phone's app reads the payload the server sends (PAYLOAD_VERSION): yes,
    unless it said it reads only an older one. Saying is opt in: a phone that never said
    (`push_payload_version` None) is sent everything, as before."""
    version = device.push_payload_version
    return version is None or version >= PAYLOAD_VERSION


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
    on_sent: Callable[[], None] | None = None,
) -> str:
    """Send to each device. Returns the job's result: `auth_failed` as soon as Apple refuses the
    key (no other device is tried: that would make a new provider token on the spot, which
    Apple limits, and retrying won't fix the settings), else `sent` if any device took it,
    else what Apple said (refused before unregistered). Raises ApnsUnavailableError, after
    trying every device, if any couldn't be reached, so the job retries (a device that took
    it gets it again, replacing it: same collapse id). `on_sent` is called once, as soon as a
    device takes it, whatever happens with the rest."""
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
            if answer.result is apns.Result.auth_failed:
                return answer.result.value
            if answer.result is apns.Result.sent and on_sent is not None:
                on_sent()
                on_sent = None
            if answer.result is apns.Result.unregistered:
                _forget(session, device, token)
            answers.append(answer.result)
    if apns.Result.sent in answers:
        if unavailable is not None:
            raise unavailable
        return "sent"
    if unavailable is not None:
        raise unavailable
    for result in (apns.Result.refused, apns.Result.unregistered):
        if result in answers:
            return result.value
    return "no_device"


def notify_new_activity(
    session: Session,
    redis: Redis,
    activity_id: uuid.UUID,
    now: datetime | None = None,
    *,
    asked: bool = False,
) -> str:
    """The follow-up job's work: check everything again (it may have changed since it was
    queued), build the notification and send it. Returns the result counted for it.

    `asked`: the owner asked for this activity's notifications again (`resend_refusal`): any
    age, without `notify_new_activities`, everything its sport gets whatever kinds are on. It
    still needs APNs and the superusers' switch, an active owner and a phone."""
    if not enabled(session):
        return "off"
    activity = session.get(StravaActivity, activity_id)
    if activity is None:
        return "gone"
    user = session.get(User, activity.user_id)
    if user is None or not user.is_active:
        return "inactive"
    if not asked and not user.notify_new_activities:
        return "off"
    if not asked and not conditions.recent(activity, now or server_time.now()):
        return "not_eligible"
    account = session.exec(select(StravaAccount).where(StravaAccount.user_id == user.id)).first()
    built = build(
        session,
        user,
        activity,
        can_write=account is not None and strava.can_write(account),
        asked=asked,
    )
    if isinstance(built, str):
        return built
    devices = _devices(session, user.id)
    if not devices:
        return "no_device"
    held_back = [d for d in devices if not reads_payload(d)]
    devices = [d for d in devices if reads_payload(d)]
    if held_back:
        log.info("push.held_back", user_id=str(user.id), devices=len(held_back))
    if not devices:
        return "old_app"  # every phone's app reads only an older payload: update the app
    return _send_each(
        session,
        redis,
        user.id,
        devices,
        built,
        "push.activity_sent",
        note_for=account.id if account is not None else None,
    )


def remind_stretch(
    session: Session, redis: Redis, activity_id: uuid.UUID, now: datetime | None = None
) -> str:
    """The stretch reminder job's work (queued for `stretch_reminder_at`): check everything
    again and send it. Returns the result counted for it: `off` (APNs, the superusers' switch,
    `notify_new_activities` or `stretch_reminders`), `gone`, `inactive`, `not_eligible` (not a
    run, or no start), `too_late` (the window passed: a run that reached us late, or a retry),
    `stretched` (there's one now), `no_device`, `old_app`, or how sending went."""
    if not enabled(session):
        return "off"
    activity = session.get(StravaActivity, activity_id)
    if activity is None:
        return "gone"
    user = session.get(User, activity.user_id)
    if user is None or not user.is_active:
        return "inactive"
    if not user.notify_new_activities or not wants(user, Category.run_stretch):
        return "off"
    deadline = stretch_deadline(user, activity)
    if sport_for(activity.sport_type) is not Sport.run or deadline is None:
        return "not_eligible"
    if deadline <= (now or server_time.now()):
        return "too_late"
    gaps = missing(session, user, activity)
    if Missing.stretch not in gaps:
        return "stretched"
    devices = _devices(session, user.id)
    if not devices:
        return "no_device"
    devices = [d for d in devices if reads_payload(d)]
    if not devices:
        return "old_app"
    account = session.exec(select(StravaAccount).where(StravaAccount.user_id == user.id)).first()
    payload = _stretch_payload(activity, gaps)
    _fit(payload)
    built = [Notification(Category.run_stretch, gaps, payload, f"{activity.id}:stretch")]
    return _send_each(
        session,
        redis,
        user.id,
        devices,
        built,
        "push.stretch_sent",
        note_for=account.id if account is not None else None,
    )


def _stretch_payload(activity: StravaActivity, gaps: list[Missing]) -> dict[str, Any]:
    name = activity.local_name or activity.name or "Your run"
    alert: dict[str, Any] = {"title": name, "body": BODIES[Category.run_stretch]}
    attribution = garmin_attribution(activity.device_name)
    if attribution:
        alert["subtitle"] = attribution
    return {
        "aps": {
            "alert": alert,
            "category": Category.run_stretch.value,
            "sound": "default",
            "thread-id": THREAD,
        },
        "terminator": {
            "v": PAYLOAD_VERSION,
            "event": "activity.stretch",
            "activity_id": str(activity.id),
            "sport_type": activity.sport_type,
            "missing": [m.value for m in gaps],
        },
    }


# --- A sync finishing, and check-in reminders -------------------------------------------


def _alert_only(category: Category, thread: str, body: str, ours: dict[str, Any]) -> dict[str, Any]:
    return {
        "aps": {
            "alert": {"title": TITLES[category], "body": body},
            "category": category.value,
            "sound": "default",
            "thread-id": thread,
        },
        "terminator": {"v": PAYLOAD_VERSION, **ours},
    }


def sync_done_payload(full: bool, new: int) -> dict[str, Any]:
    body = BODIES[Category.sync_done].format(count=new)
    ours = {"event": "sync.done", "full": full, "new_activities": new}
    return _alert_only(Category.sync_done, SYNC_THREAD, body, ours)


def check_in_payload(injury_ids: list[uuid.UUID], day: date) -> dict[str, Any]:
    ours = {
        "event": "injury.check_in",
        "day": day.isoformat(),
        "injury_ids": [str(i) for i in injury_ids],
    }
    body = BODIES[Category.injury_check_in]
    return _alert_only(Category.injury_check_in, INJURY_THREAD, body, ours)


def _reachable(session: Session, user_id: uuid.UUID) -> list[Device] | str:
    """The user's devices to send to, or why there are none: `no_device`, or `old_app` (every
    phone's app reads only an older payload)."""
    found = _devices(session, user_id)
    if not found:
        return "no_device"
    found = [d for d in found if reads_payload(d)]
    return found or "old_app"


def notify_sync_done(
    session: Session, redis: Redis, user_id: uuid.UUID, full: bool, new: int
) -> str:
    """The sync-done job's work: a sync the user started finished, having found `new` new
    activities. Returns the result counted for it: `off` (APNs, the superusers' switch or
    `notify_sync_done`), `inactive`, `gone` (Strava unlinked meanwhile), `no_device`,
    `old_app`, or how sending went."""
    if not enabled(session):
        return "off"
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        return "inactive"
    if not wants(user, Category.sync_done):
        return "off"
    account = session.exec(select(StravaAccount).where(StravaAccount.user_id == user.id)).first()
    if account is None:
        return "gone"
    devices = _reachable(session, user.id)
    if isinstance(devices, str):
        return devices
    built = [Notification(Category.sync_done, [], sync_done_payload(full, new), "sync-done")]
    return _send_each(
        session, redis, user.id, devices, built, "push.sync_done_sent", note_for=account.id
    )


def _day_start(day: date, tz: tzinfo) -> datetime:
    """The start of `day` in `tz` (the user's time zone)."""
    return datetime.combine(day, time.min, tzinfo=tz)


def unchecked_injuries(session: Session, user_id: uuid.UUID, day: date) -> list[uuid.UUID]:
    """The user's current injuries (started by `day`, not ended) without a check-in on `day`,
    oldest first: what a check-in reminder is about."""
    checked = (
        select(InjuryCheckIn.id)
        .where(col(InjuryCheckIn.injury_id) == col(Injury.id), col(InjuryCheckIn.checked_on) == day)
        .exists()
    )
    return list(
        session.exec(
            select(Injury.id)
            .where(
                col(Injury.user_id) == user_id,
                col(Injury.ended_on).is_(None),
                col(Injury.started_on) <= day,
                ~checked,
            )
            .order_by(col(Injury.started_on), col(Injury.id))
        )
    )


def check_in_due(session: Session, now: datetime) -> list[tuple[uuid.UUID, date]]:
    """Users a check-in reminder is due for at `now`, each with the day it's for (theirs):
    active, reminders on, a phone with a push token, and, in their own time zone (or the
    server's TIMEZONE), their hour come, none sent yet that day and a current injury without a
    check-in that day. The first come from one query; the rest are worked out per user, in
    Python (so no zone name reaches the database). Each job checks again when it runs."""
    phone = (
        select(Device.id)
        .where(col(Device.user_id) == col(User.id), col(Device.push_token).is_not(None))
        .exists()
    )
    current = (
        select(Injury.id)
        .where(col(Injury.user_id) == col(User.id), col(Injury.ended_on).is_(None))
        .exists()
    )
    candidates = session.exec(
        select(User.id, User.time_zone, User.check_in_reminder_hour, User.check_in_notified_at)
        .where(col(User.is_active), col(User.check_in_reminders), phone, current)
        .order_by(col(User.id))
    ).all()
    due = []
    for user_id, zone_name, hour, sent in candidates:
        tz = server_time.zone(zone_name)
        local = now.astimezone(tz)
        day = local.date()
        if local.hour < hour or (sent is not None and sent >= _day_start(day, tz)):
            continue
        if unchecked_injuries(session, user_id, day):
            due.append((user_id, day))
    return due


def remind_check_in(
    session: Session,
    redis: Redis,
    user_id: uuid.UUID,
    day: date,
    now: datetime | None = None,
    *,
    retrying: bool = False,
) -> str:
    """The check-in reminder job's work, for `day` (the user's, in their time zone or the
    server's TIMEZONE). Returns the result
    counted for it: `off` (APNs, the superusers' switch or `check_in_reminders`), `inactive`,
    `too_late` (the day is over: a retry past midnight), `already_sent` (one went that day),
    `checked_in` (no current injury without a check-in that day), `no_device`, `old_app`, or
    how sending went.

    `retrying`: this job's own retry, after a phone couldn't be reached. One phone may have
    taken it already (noting it sent), so it's sent again to every phone (replacing it there:
    the same collapse id) rather than counted `already_sent`, which is only for another job
    the same day (the day's claim in Redis lost)."""
    if not enabled(session):
        return "off"
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        return "inactive"
    if not wants(user, Category.injury_check_in):
        return "off"
    tz = server_time.zone(user.time_zone)
    if (now or server_time.now()).astimezone(tz).date() != day:
        return "too_late"
    sent = user.check_in_notified_at
    if not retrying and sent is not None and sent >= _day_start(day, tz):
        return "already_sent"
    injuries = unchecked_injuries(session, user.id, day)
    if not injuries:
        return "checked_in"
    devices = _reachable(session, user.id)
    if isinstance(devices, str):
        return devices

    def noted() -> None:
        session.exec(
            update(User)
            .where(col(User.id) == user.id)
            .values(check_in_notified_at=server_time.now())
        )
        session.commit()

    payload = check_in_payload(injuries, day)
    result = deliver(session, redis, devices, payload, "check-in", noted)
    log.info(
        "push.check_in_sent",
        user_id=str(user.id),
        injuries=len(injuries),
        devices=len(devices),
        result=result,
    )
    return result


def _send_each(
    session: Session,
    redis: Redis,
    user_id: uuid.UUID,
    devices: list[Device],
    built: list[Notification],
    event: str,
    *,
    note_for: uuid.UUID | None = None,
) -> str:
    """Send each notification (a run's two) to `devices`: one result for the job. Each is tried
    even when one can't be reached (then this raises, and the retry sends both again); Apple
    refusing the key stops it. With `note_for` (for a new activity, not a sample: the id of the
    Strava link it came through), each kind
    Apple took for any device is noted as the user's last of that kind (`KIND_SENT`), even if
    another device then couldn't be reached."""
    results: list[str] = []
    unavailable: apns.ApnsUnavailableError | None = None
    for notification in built:
        noted = (
            partial(_note_sent, session, user_id, note_for, notification.category)
            if note_for is not None
            else None
        )
        try:
            result = deliver(
                session, redis, devices, notification.payload, notification.collapse_id, noted
            )
        except apns.ApnsUnavailableError as e:
            unavailable, result = e, "unavailable"
        results.append(result)
        log.info(
            event,
            user_id=str(user_id),
            category=notification.category.value,
            devices=len(devices),
            result=result,
        )
        if result == apns.Result.auth_failed:
            # Apple refused the key: nothing more is sent (the next would make a new provider
            # token on the spot), and no retry, even if one couldn't be reached: it won't fix
            # the settings.
            return result
    if unavailable is not None:
        raise unavailable
    return _overall(results)


def _note_sent(
    session: Session, user_id: uuid.UUID, account_id: uuid.UUID, category: Category
) -> None:
    """The user's last notification of this kind was sent now (only that column), unless
    Strava was unlinked meanwhile: unlinking clears these times (`strava.unlink_and_forget`).
    The account row is locked first, as unlink locks it, so an unlink either waits for this and
    clears it after, or comes first and this finds no such account (gone, or a new one from a
    relink since) and writes nothing. The activity itself may be gone (deleted on Strava): it
    was still sent."""
    column = KIND_SENT.get(category)
    if column is None:
        return
    linked = session.exec(
        select(StravaAccount.id)
        .where(col(StravaAccount.id) == account_id, col(StravaAccount.user_id) == user_id)
        .with_for_update()
    ).first()
    if linked is not None:
        session.exec(
            update(User).where(col(User.id) == user_id).values({column: server_time.now()})
        )
    session.commit()  # releases the lock


def _overall(results: list[str]) -> str:
    """One result for the job (Apple refusing the key returns before this): `sent` if any
    went, else as `deliver` ranks them."""
    for result in ("sent", "refused", "unregistered"):
        if result in results:
            return result
    return results[0] if results else "no_device"


class PushTestError(Exception):
    """A superuser's test notification can't go: `off` (APNs not set up, or turned off for
    everyone) or `no_device` (no such device with a push token)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def test_targets(session: AsyncSession, device_id: uuid.UUID | None) -> list[Device]:
    """The devices a superuser's test notification goes to: `device_id`, or every device that
    can get one (`devices.reachable`). Raises PushTestError."""
    if not await aenabled(session):
        raise PushTestError("off")
    found = await devices.reachable(session, device_id)
    if not found:
        raise PushTestError("no_device")
    return [device for device, _ in found]


def send_test(
    session: Session,
    redis: Redis,
    user_id: uuid.UUID,
    device_id: uuid.UUID,
    kind: SampleKind | None = None,
) -> str:
    """A test notification to one of the user's devices (from the app's settings, or a
    superuser's from Admin), or with a `kind` a sample (`send_sample`)."""
    if not enabled(session):
        return "off"
    devices = _devices(session, user_id, only=device_id)
    if not devices:
        return "no_device"
    if not reads_payload(devices[0]):
        return "old_app"
    if kind is not None:
        return send_sample(session, redis, user_id, devices, kind)
    return deliver(session, redis, devices, hello_payload(), None)


def send_sample(
    session: Session, redis: Redis, user_id: uuid.UUID, devices: list[Device], kind: SampleKind
) -> str:
    """A sample of a real activity's notifications (#58), to check the app's buttons: built by
    `build` from the user's newest activity of `kind`'s sport, as a new one's would be, with
    everything offered (as `notify_always`), "Sample: " before the title and `sample: true`.
    Its buttons act on that activity, as a real one's do, and it replaces that activity's own
    notification on the phone (the same collapse ids). `no_activity` without one of the sport,
    `not_eligible` with nothing to offer (a workout, with no presets for its sport type)."""
    user = session.get(User, user_id)
    activity = session.exec(_newest_query(user_id, kind)).first()
    if user is None or activity is None:
        return "no_activity"
    account = session.exec(select(StravaAccount).where(StravaAccount.user_id == user.id)).first()
    can_write = account is not None and strava.can_write(account)
    built = build(session, user, activity, can_write=can_write, sample=True)
    if isinstance(built, str):
        return built
    return _send_each(session, redis, user_id, devices, built, "push.sample_sent")
