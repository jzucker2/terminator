"""Push notifications: the APNs client (against a fake APNs, with a key made up for each test
run), which new activities get a notification and what it offers, the follow-up job, the test
notification, the switches and the settings. Nothing is sent to Apple."""

import json
import time
import uuid
from datetime import timedelta

import fakeredis
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import SecretStr
from sqlmodel import select

from app import cli
from app.core import counters
from app.core.config import get_settings
from app.core.db import sync_session
from app.core.security import encrypt
from app.models import Device, ServerSetting, StravaAccount, StravaActivity, StravaGear, User
from app.services import apns, push, server_settings, strava
from app.worker import followups
from tests.test_activities import _add, _user_id
from tests.test_conditions import NOW
from tests.test_web import csrf, make_superuser, signup

API = "/api/v1"
TOKEN = "ab" * 32  # a device token's shape (hex)
OTHER_TOKEN = "cd" * 32
START = NOW - timedelta(hours=1)


def _private_key() -> tuple[str, ec.EllipticCurvePublicKey]:
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


class FakeApns:
    """Answers each request with the next of `answers` (status, reason), then 200."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[tuple[int, str | None] | Exception] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            status, reason = answer
            return httpx.Response(status, json={"reason": reason} if reason else None)
        return httpx.Response(200)

    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def public_key(monkeypatch) -> ec.EllipticCurvePublicKey:
    pem, public = _private_key()
    settings = get_settings()
    monkeypatch.setattr(settings, "apns_key", SecretStr(pem))
    monkeypatch.setattr(settings, "apns_key_id", "KEYID12345")
    monkeypatch.setattr(settings, "apns_team_id", "TEAMID1234")
    monkeypatch.setattr(settings, "apns_topic", "com.example.terminator")
    return public


@pytest.fixture
def fake_apns(monkeypatch, public_key, queue, clock) -> FakeApns:
    """APNs set up and faked, the clock at NOW, follow-ups on the test queue."""
    clock(NOW)
    fake = FakeApns()
    real = apns.new_client
    monkeypatch.setattr(
        apns, "new_client", lambda: real(transport=httpx.MockTransport(fake.handle))
    )
    return fake


def _client(fake: FakeApns) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(fake.handle))


# --- The APNs client ----------------------------------------------------------------------


def test_a_notification_goes_to_the_device_signed_in_with_the_key(fake_apns, public_key):
    redis = fakeredis.FakeRedis()
    answer = apns.send(
        _client(fake_apns),
        redis,
        TOKEN,
        {"aps": {"alert": "hi"}},
        sandbox=False,
        collapse_id="x",
    )
    assert answer.result is apns.Result.sent
    (request,) = fake_apns.requests
    assert str(request.url) == f"{apns.PRODUCTION}/3/device/{TOKEN}"
    assert request.headers["apns-topic"] == "com.example.terminator"
    assert request.headers["apns-push-type"] == "alert"
    assert request.headers["apns-collapse-id"] == "x"
    token = request.headers["authorization"].removeprefix("bearer ")
    assert jwt.get_unverified_header(token) == {"alg": "ES256", "kid": "KEYID12345", "typ": "JWT"}
    claims = jwt.decode(token, public_key, algorithms=["ES256"])
    assert claims["iss"] == "TEAMID1234"

    # The token is kept (encrypted) and reused, not made again for each notification.
    held = redis.get(apns._token_key(int(time.time() // apns.WINDOW_S)))
    assert held is not None and token.encode() not in held
    apns.send(_client(fake_apns), redis, TOKEN, {"aps": {}}, sandbox=True)
    assert fake_apns.requests[1].headers["authorization"] == f"bearer {token}"
    assert str(fake_apns.requests[1].url).startswith(apns.SANDBOX)


def test_the_client_speaks_http2():
    with apns.new_client() as client:
        assert client._transport._pool._http2 is True  # type: ignore[attr-defined]


def test_a_key_written_with_escaped_line_breaks_works(fake_apns, monkeypatch):
    settings = get_settings()
    pem = settings.apns_key.get_secret_value()
    monkeypatch.setattr(settings, "apns_key", SecretStr(pem.replace("\n", "\\n")))
    assert apns.send(_client(fake_apns), None, TOKEN, {}, sandbox=False).result == "sent"


@pytest.mark.parametrize(
    ("status", "reason", "result"),
    [
        (410, "Unregistered", apns.Result.unregistered),
        (400, "BadDeviceToken", apns.Result.unregistered),
        (400, "DeviceTokenNotForTopic", apns.Result.unregistered),
        (403, "InvalidProviderToken", apns.Result.auth_failed),
        (400, "PayloadEmpty", apns.Result.refused),
        (413, "PayloadTooLarge", apns.Result.refused),
    ],
)
def test_what_apple_answers(fake_apns, status, reason, result):
    fake_apns.answers = [(status, reason)]
    answer = apns.send(_client(fake_apns), None, TOKEN, {}, sandbox=False)
    assert (answer.result, answer.reason) == (result, reason)


@pytest.mark.parametrize(
    "answer",
    [(429, "TooManyRequests"), (503, "ServiceUnavailable"), httpx.ConnectError("no route")],
)
def test_apns_unavailable_raises_so_the_job_retries(fake_apns, answer):
    fake_apns.answers = [answer]
    with pytest.raises(apns.ApnsUnavailableError) as raised:
        apns.send(_client(fake_apns), None, TOKEN, {}, sandbox=False)
    assert TOKEN not in str(raised.value)  # never the URL


def test_one_token_per_window_however_many_ask(fake_apns, public_key):
    redis = fakeredis.FakeRedis()
    start = 1_800_000_000 // apns.WINDOW_S * apns.WINDOW_S
    first = apns.provider_token(redis, now=start + 10)
    # Later in the window, or another process that missed it: the same one, dated the start.
    assert apns.provider_token(redis, now=start + apns.WINDOW_S - 1) == first
    assert (
        jwt.decode(first, public_key, algorithms=["ES256"], options={"verify_iat": False})["iat"]
        == start
    )
    # Another process stored one first: that one is used, not the one just made.
    other = apns.make_token(now=start + apns.WINDOW_S)
    redis.set(apns._token_key(start // apns.WINDOW_S + 1), encrypt(other))
    assert apns.provider_token(redis, now=start + apns.WINDOW_S + 5) == other
    # Without Redis, one of its own each time.
    assert apns.provider_token(None, now=start + 10) != first


@pytest.mark.parametrize(
    ("status", "reason"), [(403, "ExpiredProviderToken"), (429, "TooManyProviderTokenUpdates")]
)
def test_token_trouble_is_retried_later_with_the_same_token(fake_apns, status, reason):
    redis = fakeredis.FakeRedis()
    token = apns.provider_token(redis)
    fake_apns.answers = [(status, reason)]
    with pytest.raises(apns.ApnsUnavailableError):
        apns.send(_client(fake_apns), redis, TOKEN, {}, sandbox=False)
    assert len(fake_apns.requests) == 1  # no new token made on the spot
    assert apns.provider_token(redis) == token


def test_a_refused_key_isnt_kept(fake_apns):
    redis = fakeredis.FakeRedis()
    fake_apns.answers = [(403, "InvalidProviderToken")]
    token = apns.provider_token(redis)
    apns.send(_client(fake_apns), redis, TOKEN, {}, sandbox=False)
    assert redis.get(apns._token_key(int(time.time() // apns.WINDOW_S))) is None
    assert apns.provider_token(redis) != token


def test_an_unreadable_stored_token_is_replaced_for_everyone(fake_apns):
    redis = fakeredis.FakeRedis()
    key = apns._token_key(int(time.time() // apns.WINDOW_S))
    redis.set(key, "not-fernet")  # say, stored before TOKEN_ENCRYPTION_KEY changed
    first = apns.provider_token(redis)
    assert apns.provider_token(redis) == first  # stored now: the next caller gets the same


async def test_fitting_the_payload_keeps_the_current_shoes(auth_headers):
    _setup(always=True)  # its shoes aren't missing
    with sync_session() as s:
        for i in range(6):  # long four-byte names: the shoes alone pass 4 KB
            s.add(
                StravaGear(
                    user_id=_user_id(),
                    athlete_id=4242,
                    strava_id=f"g8{i}",
                    kind="shoe",
                    name=f"{i}" + "👟" * 250,
                    fetched_at=NOW,
                )
            )
        s.commit()
    activity_id = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run", gear_id="g85")
    built = _one(activity_id, push.Category.run_shoes)
    shoes = built.payload["terminator"]["shoes"]
    assert len(apns.encode(built.payload)) <= apns.PAYLOAD_MAX
    assert [s["id"] for s in shoes if s["current"]] == ["g85"]


def test_a_bad_key_or_token_never_reaches_apple(fake_apns, monkeypatch):
    assert apns.send(_client(fake_apns), None, "not/a/token", {}, sandbox=False).result == (
        apns.Result.unregistered
    )
    monkeypatch.setattr(get_settings(), "apns_key", SecretStr("not a key"))
    assert apns.send(_client(fake_apns), None, TOKEN, {}, sandbox=False).result == (
        apns.Result.auth_failed
    )
    assert fake_apns.requests == []


def test_apns_check(fake_apns, monkeypatch):
    redis = fakeredis.FakeRedis()
    monkeypatch.setattr(cli.Redis, "from_url", lambda *a, **k: redis)
    worker_token = apns.provider_token(redis)  # the worker's, made a moment ago
    fake_apns.answers = [(400, "BadDeviceToken")]
    assert "accepted the key" in cli.apns_check(sandbox=False)
    fake_apns.answers = [(403, "InvalidProviderToken")]
    with pytest.raises(cli.CliError, match="refused: InvalidProviderToken"):
        cli.apns_check(sandbox=True)
    assert str(fake_apns.requests[1].url).startswith(apns.SANDBOX)
    # It used the worker's token rather than making another (Apple refuses renewals that come
    # too soon).
    assert fake_apns.requests[0].headers["authorization"] == f"bearer {worker_token}"


def test_apns_check_needs_the_settings(monkeypatch):
    monkeypatch.setattr(get_settings(), "apns_key", None)
    with pytest.raises(cli.CliError, match="isn't set up on this server: set APNS_KEY") as raised:
        cli.apns_check(sandbox=False)
    assert "in .env, then `make up`" in str(raised.value)  # where, for the compose stack


# --- Which activities, and what they offer --------------------------------------------------


def _setup(
    write: bool = True, always: bool = False, opted_in: bool = True, stretch: bool = False
) -> uuid.UUID:
    """A user with notifications on (`opted_in`), Strava linked, gear and a phone. The post-run
    stretch is off unless `stretch` (tests/test_stretch.py has its own), so a run's `missing`
    and notifications here are only its own."""
    user_id = _user_id()
    with sync_session() as s:
        user = s.get(User, user_id)
        user.notify_new_activities, user.notify_always = opted_in, always
        user.stretch_reminders = stretch
        s.add(user)
        s.add(
            StravaAccount(
                user_id=user_id,
                athlete_id=4242,
                scope="read,activity:read_all" + (",activity:write" if write else ""),
                access_token_enc=encrypt("a"),
                refresh_token_enc=encrypt("r"),
                expires_at=NOW + timedelta(hours=6),
            )
        )
        for gear_id, name, primary in (
            ("g1", "Pegasus", True),
            ("g2", "Vaporfly", False),
            ("b1", "Bike", False),
        ):
            s.add(
                StravaGear(
                    user_id=user_id,
                    athlete_id=4242,
                    strava_id=gear_id,
                    kind="shoe" if gear_id[0] == "g" else "bike",
                    name=name,
                    primary=primary,
                    fetched_at=NOW,
                )
            )
        s.add(
            Device(
                user_id=user_id, name="Phone", platform="ios", push_token=TOKEN, last_seen_at=NOW
            )
        )
        s.commit()
    return user_id


def _build(activity_id: uuid.UUID, can_write: bool = True):
    with sync_session() as s:
        activity = s.get(StravaActivity, activity_id)
        user = s.get(User, activity.user_id)
        return push.build(s, user, activity, can_write=can_write)


def _one(activity_id: uuid.UUID, category: push.Category, can_write: bool = True):
    """The activity's notification of `category` (there's one of each at most)."""
    built = _build(activity_id, can_write)
    (found,) = [n for n in built if n.category is category]
    return found


def _categories(built) -> list[str]:
    return built if isinstance(built, str) else [n.category.value for n in built]


SHOES, RENAME = "terminator.run.shoes", "terminator.run.rename"


@pytest.mark.parametrize(
    ("extra", "missing", "categories"),
    [
        ({"name": "Morning Run"}, ["shoes", "name"], [SHOES, RENAME]),  # no shoes, Strava's name
        ({"name": "Tempo", "gear_id": "g1"}, ["shoes"], [SHOES]),  # Strava's primary
        ({"name": "Tempo", "gear_id": "g2"}, [], "nothing_missing"),
        ({"name": "Lunch Run", "gear_id": "g2"}, ["name"], [RENAME]),
        ({"name": "Tempo", "gear_id": "g2", "local_name": "Afternoon Run"}, ["name"], [RENAME]),
    ],
)
async def test_what_a_run_is_missing(auth_headers, extra, missing, categories):
    """A run's shoes and name come in a notification each: one kind of action on each."""
    _setup()
    activity_id = _add(_user_id(), 1, START, sport_type="Run", **extra)
    built = _build(activity_id)
    assert _categories(built) == categories
    if isinstance(built, str):
        return
    for notification in built:
        assert notification.missing == missing
        ours = notification.payload["terminator"]
        assert ours["v"] == 2 and ours["missing"] == missing and ours["rename_on_strava"] is True
        assert notification.payload["aps"]["category"] == notification.category.value
        if notification.category is push.Category.run_shoes:
            assert "rename" not in ours
            assert notification.payload["aps"]["alert"]["body"] == "Which shoes did you wear?"
            # Active running gear only (no bike), the default first.
            assert [s["id"] for s in ours["shoes"]] == ["g1", "g2"]
            assert [s["current"] for s in ours["shoes"]] == [
                extra.get("gear_id") == "g1",
                extra.get("gear_id") == "g2",
            ]
            assert notification.collapse_id == f"{activity_id}:shoes"
        else:
            assert ours["rename"] is True and "shoes" not in ours
            assert notification.payload["aps"]["alert"]["body"] == "Give it a name?"
            assert notification.collapse_id == f"{activity_id}:rename"


async def test_the_runs_own_shoes_are_always_offered(auth_headers):
    _setup(always=True)  # its shoes aren't missing
    with sync_session() as s:
        for i in range(8):  # more than SHOES_MAX, all sorting before "Zoom"
            s.add(
                StravaGear(
                    user_id=_user_id(),
                    athlete_id=4242,
                    strava_id=f"g9{i}",
                    kind="shoe",
                    name=f"A{i}",
                    fetched_at=NOW,
                )
            )
        s.add(
            StravaGear(
                user_id=_user_id(),
                athlete_id=4242,
                strava_id="g99",
                kind="shoe",
                name="Zoom",
                fetched_at=NOW,
            )
        )
        s.commit()
    activity_id = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run", gear_id="g99")
    shoes = _one(activity_id, push.Category.run_shoes).payload["terminator"]["shoes"]
    assert len(shoes) == push.SHOES_MAX
    assert shoes[-1] == {"id": "g99", "name": "Zoom", "current": True}


async def test_our_default_counts_as_the_default_too(auth_headers):
    _setup()
    with sync_session() as s:
        g2 = s.exec(select(StravaGear).where(StravaGear.strava_id == "g2")).one()
        g2.local_default = True
        s.add(g2)
        s.commit()
    activity_id = _add(_user_id(), 1, START, sport_type="TrailRun", name="Hills", gear_id="g2")
    shoes = _one(activity_id, push.Category.run_shoes)
    assert shoes.missing == ["shoes"] and _categories(_build(activity_id)) == [SHOES]
    assert [s["id"] for s in shoes.payload["terminator"]["shoes"]] == ["g2", "g1"]


async def test_always_notifies_even_when_nothing_is_missing(auth_headers):
    _setup(always=True)
    activity_id = _add(_user_id(), 1, START, sport_type="VirtualRun", name="Zwift", gear_id="g2")
    built = _build(activity_id)
    assert _categories(built) == [SHOES, RENAME]  # both, though nothing's missing
    assert all(n.missing == [] and n.payload["aps"]["alert"]["title"] == "Zwift" for n in built)


async def test_every_run_without_every_activity(auth_headers):
    """notify_run_always: a run gets its notifications with nothing missing, other sports
    don't; and the kinds turned off stay off."""
    _setup()
    user_id = _user_id()
    run = _add(user_id, 1, START, sport_type="Run", name="Tempo", gear_id="g2")
    workout = _add(user_id, 2, START, sport_type="Workout", name="Leg Day")
    yoga = _add(user_id, 3, START, sport_type="Yoga", name="Flow")
    assert [_build(a) for a in (run, workout, yoga)] == ["nothing_missing"] * 3
    with sync_session() as s:
        user = s.get(User, user_id)
        user.notify_run_always = True
        s.add(user)
        s.commit()
    built = _build(run)
    assert _categories(built) == [SHOES, RENAME]  # both, though nothing's missing
    assert all(n.missing == [] for n in built)
    assert _build(workout) == _build(yoga) == "nothing_missing"  # runs only
    with sync_session() as s:
        user = s.get(User, user_id)
        user.notify_run_rename = False
        s.add(user)
        s.commit()
    assert _categories(_build(run)) == [SHOES]


async def test_without_write_permission_a_run_offers_only_a_name_here(auth_headers):
    _setup()
    activity_id = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run")
    built = _build(activity_id, can_write=False)
    assert _categories(built) == [RENAME]
    ours = built[0].payload["terminator"]
    assert "shoes" not in ours and ours["rename"] is True and ours["rename_on_strava"] is False
    # Even when every activity is wanted, no shoes are offered without it.
    with sync_session() as s:
        user = s.get(User, _user_id())
        user.notify_always = True
        s.add(user)
        s.commit()
    assert _categories(_build(activity_id, can_write=False)) == [RENAME]
    with sync_session() as s:
        user = s.get(User, _user_id())
        user.notify_always = False
        s.add(user)
        s.commit()
    # Only its shoes missing, and none can be offered: nothing to send.
    named = _add(_user_id(), 2, START, sport_type="Run", name="Tempo")
    assert _build(named, can_write=False) == "not_eligible"


async def test_a_workout_offers_its_presets(auth_headers):
    _setup()
    user_id = _user_id()
    (built,) = _build(_add(user_id, 1, START, sport_type="Workout", name="Evening Workout"))
    assert built.category is push.Category.workout and built.missing == ["preset"]
    assert built.collapse_id == str(built.payload["terminator"]["activity_id"])
    assert built.payload["terminator"]["presets"][0] == "Planks & Abs"
    assert "rename" not in built.payload["terminator"]
    assert built.payload["aps"]["alert"]["body"] == "Which workout was it?"
    # Named with a preset (linked, or just the same name): nothing's missing.
    assert _build(_add(user_id, 2, START, sport_type="Workout", name="leg  day")) == (
        "nothing_missing"
    )
    named = _add(user_id, 3, START, sport_type="Workout", name="X", preset_name="Leg Day")
    assert _build(named) == "nothing_missing"
    # A sport type without presets has nothing to pick.
    assert _build(_add(user_id, 4, START, sport_type="WeightTraining", name="Lift")) == (
        "not_eligible"
    )


async def test_yoga_offers_a_name_and_other_sports_get_nothing(auth_headers):
    _setup()
    user_id = _user_id()
    (built,) = _build(_add(user_id, 1, START, sport_type="Yoga", name="Morning Yoga"))
    assert built.category is push.Category.yoga and built.missing == ["name"]
    assert built.payload["terminator"]["rename"] is True
    assert _build(_add(user_id, 2, START, sport_type="Yoga", name="Flow")) == "nothing_missing"
    assert _build(_add(user_id, 3, START, sport_type="Ride", name="Morning Ride")) == (
        "not_eligible"
    )


async def test_garmin_attribution_is_on_the_notification(auth_headers):
    _setup()
    activity_id = _add(
        _user_id(),
        1,
        START,
        sport_type="Run",
        name="Morning Run",
        device_name="Garmin Forerunner 265",
    )
    built = _build(activity_id)
    assert len(built) == 2  # on both of a run's
    assert all(n.payload["aps"]["alert"]["subtitle"] == "Garmin Forerunner 265" for n in built)


async def test_long_presets_are_dropped_to_fit_apples_limit(auth_headers):
    _setup()
    with sync_session() as s:
        user = s.get(User, _user_id())
        # 250 four-byte characters each: about 8 KB of presets.
        user.name_presets = {"Workout": [f"{i} " + "🏋" * 250 for i in range(8)]}
        s.add(user)
        s.commit()
    (built,) = _build(_add(_user_id(), 1, START, sport_type="Workout", name="Night Workout"))
    assert len(apns.encode(built.payload)) <= apns.PAYLOAD_MAX
    assert 1 <= len(built.payload["terminator"]["presets"]) < 8


# --- The follow-up job ----------------------------------------------------------------------


def _new(**extra) -> uuid.UUID:
    activity_id = _add(_user_id(), extra.pop("strava_id", 1), START, **extra)
    followups.new_activities(_user_id(), [activity_id])
    return activity_id


async def test_a_new_run_notifies_the_phone(auth_headers, fake_apns, in_worker, queue):
    _setup()
    activity_id = _new(sport_type="Run", name="Morning Run")
    shoes, rename = fake_apns.bodies()  # two notifications, the shoes first
    assert (shoes["aps"]["category"], rename["aps"]["category"]) == (SHOES, RENAME)
    assert "shoes" in shoes["terminator"] and "rename" not in shoes["terminator"]
    assert rename["terminator"]["rename"] is True and "shoes" not in rename["terminator"]
    for body in (shoes, rename):
        assert body["terminator"]["activity_id"] == str(activity_id)
        assert body["terminator"]["missing"] == ["shoes", "name"]
        assert body["aps"]["thread-id"] == push.THREAD
    # Collapse ids of their own: neither replaces the other.
    assert [r.headers["apns-collapse-id"] for r in fake_apns.requests] == [
        f"{activity_id}:shoes",
        f"{activity_id}:rename",
    ]
    assert _count(queue, "sent") == 1  # one job, counted once


def _report_version(version: int | None) -> None:
    with sync_session() as s:
        device = s.exec(select(Device)).one()
        device.push_payload_version = version
        s.add(device)
        s.commit()


@pytest.mark.parametrize(
    ("version", "sent"),
    [
        (None, True),  # never said (every app before it could): sent, as before
        (push.PAYLOAD_VERSION, True),
        (push.PAYLOAD_VERSION + 1, True),  # a newer app reads this one too
        (push.PAYLOAD_VERSION - 1, False),  # reads only an older one: held back
    ],
)
async def test_a_phone_that_reads_only_an_older_payload_is_held_back(
    auth_headers, fake_apns, in_worker, queue, version, sent
):
    _setup()
    _report_version(version)
    _new(sport_type="Run", name="Morning Run")
    assert len(fake_apns.requests) == (2 if sent else 0)
    assert _count(queue, "sent" if sent else "old_app") == 1


async def test_held_back_from_one_phone_not_the_others(auth_headers, fake_apns, in_worker, queue):
    user_id = _setup()
    _report_version(push.PAYLOAD_VERSION - 1)
    with sync_session() as s:
        s.add(
            Device(
                user_id=user_id,
                name="New phone",
                platform="ios",
                push_token="cd" * 32,
                push_payload_version=push.PAYLOAD_VERSION,
                last_seen_at=NOW,
            )
        )
        s.commit()
    _new(sport_type="Run", name="Morning Run")
    assert {r.url.path.rsplit("/", 1)[1] for r in fake_apns.requests} == {"cd" * 32}
    assert _count(queue, "sent") == 1


async def test_a_test_notification_is_held_back_too(client, auth_headers, fake_apns, queue):
    headers, _ = await _phone(
        client, "runner@example.com", push_token=TOKEN, push_payload_version=1
    )
    r = await client.post(f"{API}/devices/current/test-push", headers=headers)
    job = (await client.get(f"{API}/jobs/{r.json()['job_id']}", headers=headers)).json()
    assert job["result"] == "old_app" and not fake_apns.requests


async def test_the_app_says_which_payload_it_reads(client, auth_headers):
    """Opt in: left out, it's unknown (null); the app sends it at login and after an update."""
    headers, _ = await _phone(client, "runner@example.com", push_token=TOKEN)
    (device,) = (await client.get(f"{API}/devices", headers=headers)).json()
    assert device["push_payload_version"] is None
    r = await client.patch(
        f"{API}/devices/current", json={"push_payload_version": 2}, headers=headers
    )
    assert r.status_code == 200 and r.json()["push_payload_version"] == 2
    r = await client.patch(f"{API}/devices/current", json={"name": "Renamed"}, headers=headers)
    assert r.json()["push_payload_version"] == 2  # left out: kept
    for bad in (0, -1, "two"):
        r = await client.patch(
            f"{API}/devices/current", json={"push_payload_version": bad}, headers=headers
        )
        assert r.status_code == 422, bad
    headers, _ = await _phone(client, "other@example.com", push_payload_version=3)
    (device,) = (await client.get(f"{API}/devices", headers=headers)).json()
    assert device["push_payload_version"] == 3  # from the login


async def test_admin_shows_each_phones_payload_version(client, fake_apns, queue):
    await signup(client)
    make_superuser()
    await _phone(client, "runner@example.com", push_token=TOKEN)
    await _phone(client, "old@example.com", push_token="cd" * 32, push_payload_version=1)
    await _phone(client, "new@example.com", push_token="ef" * 32, push_payload_version=2)
    page = (await client.get("/admin")).text
    page = page[page.index('id="push"') : page.index('id="phone-app"')]
    assert '<span class="muted nowrap">not said</span>' in page
    assert 'v1 <span class="answer error nowrap">(older: held back)</span>' in page
    assert "<td>v2</td>" in page and "the server sends v2" in page


async def test_a_notification_waits_for_the_activitys_details(auth_headers, fake_apns, monkeypatch):
    """Full details bring the device, which Garmin's attribution needs."""
    _setup()
    queued: list[tuple] = []
    monkeypatch.setattr(followups, "queue_details", lambda *a, **k: True)
    monkeypatch.setattr(
        followups, "queue_push", lambda q, a, u, after=None: queued.append((a, after))
    )
    # Whichever of its details ids is pending: the usual one, or the one a job moved to while
    # it waits for Strava's daily reads.
    for strava_id, pending in ((1, "usual"), (2, "later")):
        monkeypatch.setattr(
            followups,
            "active_ids",
            lambda q, ids, p=pending: {i for i in ids if i.endswith("-later") == (p == "later")},
        )
        activity_id = _new(sport_type="Run", name="Morning Run", strava_id=strava_id)
        usual, later = followups.details_job_ids(activity_id)
        assert queued.pop() == (activity_id, [usual if pending == "usual" else later])


async def test_test_notifications_are_retried_like_the_rest(auth_headers, queue, monkeypatch):
    seen: dict = {}

    def enqueue(q, job_id, func, *args, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(followups, "enqueue_unless_active", enqueue)
    with pytest.raises(followups.NoSuchJobError):  # nothing was really queued
        followups.queue_test_push(queue, _user_id(), uuid.uuid4())
    assert seen["retry"] is followups.PUSH_RETRY


async def test_nothing_is_queued_unless_the_user_turned_it_on(auth_headers, fake_apns):
    _setup(opted_in=False)
    _new(sport_type="Run", name="Morning Run")
    assert fake_apns.requests == []


async def test_nothing_is_sent_with_the_switch_off(auth_headers, fake_apns):
    _setup()
    with sync_session() as s:
        s.merge(ServerSetting(key=server_settings.PUSH, value=False))
        s.commit()
    _new(sport_type="Run", name="Morning Run")
    assert fake_apns.requests == []
    # A job queued before the switch went off is skipped when it runs.
    assert followups.send_push(str(_add(_user_id(), 2, START, name="Lunch Run"))) == "off"


async def test_nothing_is_sent_without_apns(auth_headers, fake_apns, monkeypatch):
    _setup()
    monkeypatch.setattr(get_settings(), "apns_topic", None)
    _new(sport_type="Run", name="Morning Run")
    assert followups.send_push(str(_add(_user_id(), 2, START, name="Lunch Run"))) == "off"
    assert fake_apns.requests == []


async def test_old_activities_and_other_sports_arent_notified(auth_headers, fake_apns):
    _setup()
    old = _add(_user_id(), 1, NOW - timedelta(days=30), sport_type="Run", name="Morning Run")
    followups.new_activities(_user_id(), [old])
    _new(strava_id=2, sport_type="Ride", name="Morning Ride")
    assert fake_apns.requests == []


async def test_a_token_apple_doesnt_know_is_dropped(auth_headers, fake_apns, in_worker, queue):
    _setup()
    fake_apns.answers = [(410, "Unregistered")]
    _new(sport_type="Run", name="Morning Run")
    with sync_session() as s:
        assert s.exec(select(Device)).one().push_token is None
    assert _count(queue, "unregistered") == 1


async def test_every_device_gets_one_and_a_failure_is_retried(auth_headers, fake_apns, queue):
    _setup()
    with sync_session() as s:
        s.add(
            Device(
                user_id=_user_id(),
                name="iPad",
                platform="ios",
                push_token=OTHER_TOKEN,
                push_sandbox=True,
                last_seen_at=NOW,
            )
        )
        s.commit()
    activity_id = _add(_user_id(), 1, START, name="Morning Run")
    # The shoes reach the phone but not the iPad; the rename reaches both.
    fake_apns.answers = [(200, None), (503, "ServiceUnavailable")]
    with pytest.raises(apns.ApnsUnavailableError):
        followups.send_push(str(activity_id))
    assert len(fake_apns.requests) == 4  # both notifications were tried on both devices
    assert {str(r.url).split("/")[2] for r in fake_apns.requests} == {
        "api.push.apple.com",
        "api.sandbox.push.apple.com",
    }
    assert _count(queue, "unavailable") == 1
    assert followups.send_push(str(activity_id)) == "sent"


async def test_a_refused_key_stops_a_runs_second_notification(auth_headers, fake_apns, queue):
    _setup()
    activity_id = _add(_user_id(), 1, START, name="Morning Run")  # both missing: two to send
    fake_apns.answers = [(403, "InvalidProviderToken")]
    assert followups.send_push(str(activity_id)) == "auth_failed"
    assert len(fake_apns.requests) == 1  # the rename wasn't tried with a refused key
    # Refused on the second, after the first went: still counted as a refused key.
    fake_apns.requests.clear()
    fake_apns.answers = [(200, None), (403, "InvalidProviderToken")]
    assert followups.send_push(str(activity_id)) == "auth_failed"
    assert len(fake_apns.requests) == 2
    # One that couldn't be reached and then a refused key: no retry, which would remake the
    # refused token; the key needs fixing.
    fake_apns.requests.clear()
    fake_apns.answers = [(503, "ServiceUnavailable"), (403, "InvalidProviderToken")]
    assert followups.send_push(str(activity_id)) == "auth_failed"


async def test_a_refused_key_stops_the_other_devices_too(auth_headers, fake_apns, queue):
    """Sending on to the next device would make a new provider token on the spot."""
    _setup()
    with sync_session() as s:
        s.add(
            Device(
                user_id=_user_id(),
                name="iPad",
                platform="ios",
                push_token=OTHER_TOKEN,
                last_seen_at=NOW,
            )
        )
        s.commit()
    # Only the name missing: one notification, to two devices.
    activity_id = _add(_user_id(), 1, START, name="Lunch Run", gear_id="g2")
    fake_apns.answers = [(403, "InvalidProviderToken")]
    assert followups.send_push(str(activity_id)) == "auth_failed"
    assert len(fake_apns.requests) == 1
    # Even after another device took it, a refused key is what's counted.
    fake_apns.requests.clear()
    fake_apns.answers = [(200, None), (403, "InvalidProviderToken")]
    assert followups.send_push(str(activity_id)) == "auth_failed"
    assert len(fake_apns.requests) == 2


async def test_results_are_counted(auth_headers, fake_apns, queue, in_worker):
    _setup()
    _new(sport_type="Run", name="Morning Run")
    assert followups.send_push(str(_add(_user_id(), 2, START, name="Tempo", gear_id="g2"))) == (
        "nothing_missing"
    )
    assert followups.send_push(str(uuid.uuid4())) == "gone"
    assert (_count(queue, "sent"), _count(queue, "nothing_missing"), _count(queue, "gone")) == (
        1,
        1,
        1,
    )


def _count(queue, result: str) -> int:
    """Counted by any process (tests count as the API unless they use `in_worker`)."""
    return sum(
        sample.value
        for sample in counters.read(queue.connection).samples
        if sample.counter is counters.PUSH_NOTIFICATIONS and sample.labels["result"] == result
    )


def test_every_result_starts_at_zero():
    values = counters.read(fakeredis.FakeRedis())
    results = {
        s.labels["result"] for s in values.samples if s.counter is counters.PUSH_NOTIFICATIONS
    }
    # The two share the counter: a sample can also find no activity of its sport (#58).
    expected = set(counters.FOLLOWUP_RESULTS["push"]) | set(counters.FOLLOWUP_RESULTS["push_test"])
    assert results == expected
    assert expected - set(counters.FOLLOWUP_RESULTS["push"]) == {"no_activity"}


# --- The API and GUI -----------------------------------------------------------------------


async def _device_headers(client) -> dict[str, str]:
    body = {
        "email": "runner@example.com",
        "password": "hunter2hunter2",
        "device": {"name": "Phone", "platform": "ios", "push_token": TOKEN},
    }
    r = await client.post(f"{API}/auth/device-login", json=body)
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_preferences_through_the_api(client, auth_headers):
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert (me["notify_new_activities"], me["notify_always"], me["notify_run_always"]) == (
        False,
        False,
        False,
    )
    r = await client.patch(
        f"{API}/users/me/preferences",
        json={"notify_new_activities": True, "notify_always": True, "notify_run_always": True},
        headers=auth_headers,
    )
    assert r.status_code == 200, r.text
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert (me["notify_new_activities"], me["notify_always"], me["notify_run_always"]) == (
        True,
        True,
        True,
    )


async def test_a_test_notification_from_the_app(client, auth_headers, fake_apns, queue):
    headers = await _device_headers(client)
    r = await client.post(f"{API}/devices/current/test-push", headers=headers)
    assert r.status_code == 202, r.text
    (body,) = fake_apns.bodies()
    assert body["aps"]["category"] == "terminator.test"
    job = (await client.get(f"{API}/jobs/{r.json()['job_id']}", headers=headers)).json()
    assert job["result"] == "sent"

    # Not a device's login, or no push token: 409.
    r = await client.post(f"{API}/devices/current/test-push", headers=auth_headers)
    assert r.status_code == 409
    await client.patch(f"{API}/devices/current", json={"push_token": None}, headers=headers)
    assert (await client.post(f"{API}/devices/current/test-push", headers=headers)).status_code == (
        409
    )


async def test_a_test_notification_needs_apns(client, auth_headers, queue):
    headers = await _device_headers(client)
    r = await client.post(f"{API}/devices/current/test-push", headers=headers)
    assert r.status_code == 503


async def test_the_admin_switch(client, auth_headers, public_key):
    make_superuser()
    r = await client.get(f"{API}/admin/push", headers=auth_headers)
    assert r.json() == {"enabled": True, "configured": True}
    r = await client.patch(f"{API}/admin/push", json={"enabled": False}, headers=auth_headers)
    assert r.json() == {"enabled": False, "configured": True}
    with sync_session() as s:
        assert push.enabled(s) is False


async def test_the_settings_and_admin_pages(client, queue):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'id="notifications"' in page and "hasn't set up Apple" in page
    r = await client.post(
        "/settings/notifications",
        data={"notify_new_activities": "true", "notify_run_always": "true", "csrf": csrf(client)},
    )
    assert r.headers["location"] == "/settings?msg=notifications_saved#notifications"
    with sync_session() as s:
        user = s.get(User, _user_id())
        assert (user.notify_new_activities, user.notify_always, user.notify_run_always) == (
            True,
            False,
            True,
        )
    assert 'name="notify_run_always" value="true" checked' in (await client.get("/settings")).text

    make_superuser()
    assert 'id="push"' in (await client.get("/admin")).text
    r = await client.post("/admin/push", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/admin?msg=push_saved#push"
    with sync_session() as s:
        assert server_settings.read(s, server_settings.PUSH) == {server_settings.PUSH: False}


# --- A superuser's test notifications ---------------------------------------------------------


async def _phone(client, email: str, **device) -> tuple[dict[str, str], str]:
    """A phone app login of `email` (signed up here): its headers and its device id."""
    await client.post(f"{API}/auth/register", json={"email": email, "password": "hunter2hunter2"})
    body = {
        "email": email,
        "password": "hunter2hunter2",
        "device": {"name": "Phone", "platform": "ios", **device},
    }
    r = await client.post(f"{API}/auth/device-login", json=body)
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}, r.json()["device_id"]


async def test_a_superuser_sends_test_notifications(client, auth_headers, fake_apns, queue):
    make_superuser()
    _, mine = await _phone(client, "runner@example.com", push_token=TOKEN)
    other_headers, theirs = await _phone(
        client, "other@example.com", push_token=OTHER_TOKEN, push_sandbox=True
    )
    # Neither a device without a push token nor a deactivated user's gets one.
    await _phone(client, "tokenless@example.com")
    await _phone(client, "gone@example.com", push_token="ef" * 32)
    with sync_session() as s:
        gone = s.exec(select(User).where(User.email == "gone@example.com")).one()
        gone.is_active = False
        s.add(gone)
        s.commit()

    # Every device that can get one.
    r = await client.post(f"{API}/admin/push/test", json={}, headers=auth_headers)
    assert r.status_code == 202, r.text
    jobs = r.json()
    assert len(jobs) == 2 and all(j["already_queued"] is False for j in jobs)
    assert sorted(str(r.url) for r in fake_apns.requests) == sorted(
        [f"{apns.PRODUCTION}/3/device/{TOKEN}", f"{apns.SANDBOX}/3/device/{OTHER_TOKEN}"]
    )
    assert {b["aps"]["category"] for b in fake_apns.bodies()} == {"terminator.test"}
    # A superuser reads what Apple said for anyone's; the owner can too.
    for job in jobs:
        status = await client.get(f"{API}/jobs/{job['job_id']}", headers=auth_headers)
        assert status.json()["result"] == "sent"
    r = await client.get(f"{API}/jobs/push-test-{theirs}", headers=other_headers)
    assert r.json()["result"] == "sent"
    r = await client.get(f"{API}/jobs/push-test-{mine}", headers=other_headers)
    assert r.status_code == 404  # but not someone else's

    # One device.
    fake_apns.requests.clear()
    r = await client.post(
        f"{API}/admin/push/test", json={"device_id": theirs}, headers=auth_headers
    )
    assert [j["job_id"] for j in r.json()] == [f"push-test-{theirs}"]
    assert [str(r.url) for r in fake_apns.requests] == [f"{apns.SANDBOX}/3/device/{OTHER_TOKEN}"]
    r = await client.post(
        f"{API}/admin/push/test", json={"device_id": str(uuid.uuid4())}, headers=auth_headers
    )
    assert r.status_code == 404

    # Only superusers; and nothing while it's off.
    r = await client.post(f"{API}/admin/push/test", json={}, headers=other_headers)
    assert r.status_code == 403
    await client.patch(f"{API}/admin/push", json={"enabled": False}, headers=auth_headers)
    r = await client.post(f"{API}/admin/push/test", json={}, headers=auth_headers)
    assert r.status_code == 503


async def test_admin_page_switch_and_test_notifications(client, fake_apns, queue):
    await signup(client)
    make_superuser()
    page = (await client.get("/admin")).text
    assert "No phone can get notifications yet" in page
    assert 'data-confirm="Turn push notifications off for everyone?"' in page
    _, device_id = await _phone(client, "runner@example.com", push_token=TOKEN)

    page = (await client.get("/admin")).text
    assert f'name="device" value="{device_id}"' in page
    assert "<td>App Store or TestFlight</td>" in page
    assert "Send to all" not in page  # one phone: its own button does that
    await _phone(client, "other@example.com", push_token="cd" * 32, push_sandbox=True)
    page = (await client.get("/admin")).text
    assert "Send to all 2 phones</button>" in page and "<td>development</td>" in page
    for device in ("all", device_id):
        r = await client.post("/admin/push/test", data={"device": device, "csrf": csrf(client)})
        assert r.headers["location"] == "/admin?msg=push_test_queued#push"
    assert len(fake_apns.requests) == 3  # both, then the first again
    # Its answer, beside the phone.
    assert '<span class="answer ok">Sent</span>' in (await client.get("/admin")).text
    fake_apns.answers = [(400, "TopicDisallowed")]
    await client.post("/admin/push/test", data={"device": device_id, "csrf": csrf(client)})
    assert "check APNS_TOPIC" in (await client.get("/admin")).text
    for device in ("not-an-id", str(uuid.uuid4())):
        r = await client.post("/admin/push/test", data={"device": device, "csrf": csrf(client)})
        assert r.headers["location"] == "/admin?msg=push_test_no_device#push"

    # Turned off (after the confirmation): phones stay registered, tests can't go.
    r = await client.post("/admin/push", data={"enabled": "false", "csrf": csrf(client)})
    assert r.headers["location"] == "/admin?msg=push_saved#push"
    page = (await client.get("/admin")).text
    assert "<strong>off</strong>" in page and ">Turn on</button>" in page
    assert "disabled>Send</button>" in page
    r = await client.post("/admin/push/test", data={"device": "all", "csrf": csrf(client)})
    assert r.headers["location"] == "/admin?msg=push_test_off#push"
    with sync_session() as s:
        assert {d.push_token for d in s.exec(select(Device))} == {TOKEN, "cd" * 32}
    r = await client.post("/admin/push", data={"enabled": "true", "csrf": csrf(client)})
    assert "<strong>on</strong>" in (await client.get("/admin")).text


async def test_a_phone_whose_token_a_test_dropped_keeps_its_answer(client, fake_apns, queue):
    """Bugbot on #53: the table lists phones with a push token, and a test Apple answers
    Unregistered drops it; the phone stays, with that answer, until the answer expires. A phone
    without a token for another reason isn't listed, even with a test kept."""
    await signup(client)
    make_superuser()
    _, device_id = await _phone(client, "runner@example.com", push_token=TOKEN)
    await _phone(client, "quiet@example.com")  # never had a token, never tested: not listed
    # Tested (sent), then notifications turned off in the app: not listed either.
    off_headers, off_id = await _phone(client, "off@example.com", push_token="cd" * 32)
    await client.post("/admin/push/test", data={"device": off_id, "csrf": csrf(client)})
    r = await client.patch(f"{API}/devices/current", json={"push_token": None}, headers=off_headers)
    assert r.status_code == 200, r.text
    fake_apns.answers = [(410, "Unregistered")]
    await client.post("/admin/push/test", data={"device": device_id, "csrf": csrf(client)})
    with sync_session() as s:
        assert s.get(Device, uuid.UUID(device_id)).push_token is None

    page = (await client.get("/admin")).text
    page = page[page.index('id="push"') : page.index('id="details-trickle"')]  # its section
    assert "No phone can get notifications yet" not in page
    assert "Apple doesn&#39;t know this phone&#39;s token" in page
    assert "No push token</span>" in page and f'value="{device_id}"' not in page  # no button
    assert "runner@example.com</td>" in page and "quiet@example.com" not in page
    assert "off@example.com" not in page

    queue.connection.delete(f"rq:job:{followups.push_test_job_id(device_id)}")  # expired
    assert "No phone can get notifications yet" in (await client.get("/admin")).text


def _checks(queue, result: str) -> int:
    return sum(
        sample.value
        for sample in counters.read(queue.connection).samples
        if sample.counter is counters.APNS_CHECKS and sample.labels["result"] == result
    )


async def test_admin_checks_the_key_with_apple(client, fake_apns, queue):
    await signup(client)
    make_superuser()
    # Apple's answer to a made-up phone once it takes the key.
    fake_apns.answers = [(400, "BadDeviceToken")]
    r = await client.post("/admin/push/check", data={"sandbox": "false", "csrf": csrf(client)})
    assert r.headers["location"] == "/admin?msg=apns_check_queued#push"
    (request,) = fake_apns.requests
    assert str(request.url) == f"{apns.PRODUCTION}/3/device/{apns.CHECK_TOKEN}"
    page = (await client.get("/admin")).text
    assert 'Production: <span class="answer ok">Apple accepted the key</span>' in page
    assert "Sandbox:" not in page  # not checked yet
    assert _checks(queue, "accepted") == 1

    # The sandbox, with a refused key: Apple's reason beside it. And while it's off, too.
    await client.post("/admin/push", data={"enabled": "false", "csrf": csrf(client)})
    fake_apns.answers = [(403, "InvalidProviderToken")]
    await client.post("/admin/push/check", data={"sandbox": "true", "csrf": csrf(client)})
    assert str(fake_apns.requests[-1].url).startswith(apns.SANDBOX)
    page = (await client.get("/admin")).text
    assert "Sandbox: <span" in page and "Apple refused the key" in page
    assert "(InvalidProviderToken)" in page and _checks(queue, "auth_failed") == 1

    # APNs out of reach: the job fails (not retried), and the page says so.
    fake_apns.answers = [(503, "ServiceUnavailable")]
    await client.post("/admin/push/check", data={"sandbox": "false", "csrf": csrf(client)})
    assert "Failed: couldn&#39;t reach Apple" in (await client.get("/admin")).text
    assert _checks(queue, "unavailable") == 1


async def test_checking_the_key_needs_it_set(client, queue, monkeypatch):
    await signup(client)
    make_superuser()
    assert "Nothing to check until" in (await client.get("/admin")).text
    r = await client.post("/admin/push/check", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/admin?msg=apns_check_unconfigured#push"
    # A job that finds them gone meanwhile says so.
    assert followups.check_apns(False) == "off"


async def test_checking_the_key_through_the_api(client, auth_headers, fake_apns, queue):
    make_superuser()
    fake_apns.answers = [(400, "BadDeviceToken")]
    r = await client.post(f"{API}/admin/push/check", json={"sandbox": True}, headers=auth_headers)
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["job_id"] == "apns-check-sandbox"
    status = await client.get(f"{API}/jobs/{job['job_id']}", headers=auth_headers)
    assert status.json()["result"] == "accepted"
    other_headers, _ = await _phone(client, "other@example.com")
    r = await client.post(f"{API}/admin/push/check", json={}, headers=other_headers)
    assert r.status_code == 403


async def test_checking_the_key_through_the_api_needs_it_set(client, auth_headers, queue):
    make_superuser()
    r = await client.post(f"{API}/admin/push/check", json={}, headers=auth_headers)
    assert r.status_code == 503


@pytest.mark.parametrize(
    ("status", "result", "reason", "tone", "words"),
    [
        ("finished", "sent", None, "ok", "Sent"),
        ("finished", "accepted", None, "ok", "Apple accepted the key"),
        ("finished", "auth_failed", "BadCertificate", "error", "(BadCertificate)"),
        ("finished", "unregistered", None, "error", "doesn't know this phone's token"),
        ("finished", "no_device", None, "muted", "no push token"),
        ("finished", "off", None, "muted", "Not sent"),
        ("failed", None, None, "error", "couldn't reach Apple"),
        ("scheduled", None, None, "muted", "trying again shortly"),
        ("queued", None, None, "muted", "reload the page"),
        ("started", None, None, "muted", "reload the page"),
    ],
)
def test_what_the_admin_page_says_of_a_job(status, result, reason, tone, words):
    from app.services.jobs import LastRun
    from app.web.routes import _push_answer

    said = _push_answer(LastRun(status=status, result=result, reason=reason, ended_at=None))
    assert said is not None and said[0] == tone and words in said[1]
    assert _push_answer(None) is None


# --- Samples of an activity's notifications (#58) ---------------------------------------------


async def _sample(client, headers, kind: str | None):
    body = {"kind": kind} if kind else {}
    return await client.post(f"{API}/devices/current/test-push", json=body, headers=headers)


async def test_a_sample_run_from_the_app(client, auth_headers, fake_apns, queue):
    """A run's two notifications, built from the newest run as a new one's would be: every
    action offered even though nothing's missing (and the user hasn't asked for notifications),
    marked as a sample, with the activity's real ids so the buttons act on it."""
    _setup(opted_in=False)
    user_id = _user_id()
    _add(user_id, 1, START - timedelta(days=2), sport_type="Run", name="Older Run")
    run = _add(user_id, 2, START, sport_type="TrailRun", name="Hills", gear_id="g2")
    _add(user_id, 3, START + timedelta(minutes=5), sport_type="Ride", name="Ride")
    headers = await _device_headers(client)

    r = await _sample(client, headers, "run")
    assert r.status_code == 202, r.text
    bodies = fake_apns.bodies()
    assert [b["aps"]["category"] for b in bodies] == [
        push.Category.run_shoes.value,
        push.Category.run_rename.value,
    ]
    assert [rq.headers["apns-collapse-id"] for rq in fake_apns.requests] == [
        f"{run}:shoes",
        f"{run}:rename",
    ]
    for body in bodies:
        assert body["aps"]["alert"]["title"].startswith(push.SAMPLE_TITLE)
        assert body["terminator"]["sample"] is True
        assert body["terminator"]["activity_id"] == str(run)
    job = (await client.get(f"{API}/jobs/{r.json()['job_id']}", headers=headers)).json()
    assert job["result"] == "sent"
    assert _count(queue, "sent") == 1  # the job, once (push test results)


async def test_sample_workouts_and_yoga(client, auth_headers, fake_apns, queue):
    _setup(opted_in=False)
    user_id = _user_id()
    workout = _add(user_id, 1, START, sport_type="Workout", name="Leg Day")  # a preset: named
    yoga = _add(user_id, 2, START, sport_type="Yoga", name="Flow")
    headers = await _device_headers(client)

    assert (await _sample(client, headers, "workout")).status_code == 202
    assert (await _sample(client, headers, "yoga")).status_code == 202
    workout_body, yoga_body = fake_apns.bodies()
    assert workout_body["aps"]["category"] == push.Category.workout.value
    assert workout_body["terminator"]["activity_id"] == str(workout)
    assert workout_body["terminator"]["presets"][0] == "Planks & Abs"
    assert yoga_body["aps"]["category"] == push.Category.yoga.value
    assert yoga_body["terminator"]["activity_id"] == str(yoga)
    assert yoga_body["terminator"]["rename"] is True
    assert all(b["terminator"]["sample"] is True for b in (workout_body, yoga_body))


async def test_a_sample_needs_an_activity_of_its_sport(client, auth_headers, fake_apns, queue):
    _setup(opted_in=False)
    user_id = _user_id()
    headers = await _device_headers(client)
    _add(user_id, 1, START, sport_type="Ride", name="Ride")
    r = await _sample(client, headers, "run")
    assert r.status_code == 404 and r.json()["detail"] == "No run to send a sample of."
    r = await _sample(client, headers, "swim")
    assert r.status_code == 422
    assert fake_apns.requests == []

    # Gone by the time the job runs.
    run = _add(user_id, 2, START, sport_type="Run", name="Run")
    with sync_session() as s:
        device_id = s.exec(select(Device.id).where(Device.push_token == TOKEN)).one()
        s.delete(s.get(StravaActivity, run))
        s.commit()
    assert followups.send_test_push(str(user_id), str(device_id), "run") == "no_activity"
    assert _count(queue, "no_activity") == 1

    # A workout whose sport type has no presets: nothing to offer.
    with sync_session() as s:
        user = s.get(User, user_id)
        user.name_presets = {"Workout": []}
        s.add(user)
        s.commit()
    _add(user_id, 3, START, sport_type="Workout", name="Workout")
    r = await _sample(client, headers, "workout")
    assert r.status_code == 202
    job = (await client.get(f"{API}/jobs/{r.json()['job_id']}", headers=headers)).json()
    assert job["result"] == "not_eligible"
    assert fake_apns.requests == []

    # No kind (or an empty body) is still the plain test.
    for body in ({}, None):
        r = await client.post(f"{API}/devices/current/test-push", json=body, headers=headers)
        assert r.status_code == 202
    assert {b["aps"]["category"] for b in fake_apns.bodies()} == {"terminator.test"}


async def test_a_superuser_sends_samples(client, auth_headers, fake_apns, queue):
    make_superuser()
    _, mine = await _phone(client, "runner@example.com", push_token=TOKEN)
    _, theirs = await _phone(client, "other@example.com", push_token=OTHER_TOKEN)
    run = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run")

    # Theirs has no run: 404 for that phone alone.
    r = await client.post(
        f"{API}/admin/push/test", json={"device_id": theirs, "kind": "run"}, headers=auth_headers
    )
    assert r.status_code == 404
    assert r.json()["detail"] == "Its owner has no run to send a sample of."
    # Everyone's: each owner's own newest run, and none for an owner without one.
    r = await client.post(f"{API}/admin/push/test", json={"kind": "run"}, headers=auth_headers)
    assert r.status_code == 202, r.text
    assert {str(rq.url) for rq in fake_apns.requests} == {f"{apns.PRODUCTION}/3/device/{TOKEN}"}
    assert {b["terminator"]["activity_id"] for b in fake_apns.bodies()} == {str(run)}
    results = {}
    for job in r.json():
        status = await client.get(f"{API}/jobs/{job['job_id']}", headers=auth_headers)
        results[job["job_id"]] = status.json()["result"]
    assert results == {f"push-test-{mine}": "sent", f"push-test-{theirs}": "no_activity"}


async def test_samples_from_the_admin_page(client, fake_apns, queue):
    await signup(client)
    make_superuser()
    _, device_id = await _phone(client, "runner@example.com", push_token=TOKEN)
    page = (await client.get("/admin")).text
    assert '<option value="run">Sample run</option>' in page

    def post(kind: str):
        data = {"device": device_id, "kind": kind, "csrf": csrf(client)}
        return client.post("/admin/push/test", data=data)

    r = await post("yoga")
    assert r.headers["location"] == "/admin?msg=push_sample_no_activity#push"
    _add(_user_id(), 1, START, sport_type="Yoga", name="Flow")
    r = await post("yoga")
    assert r.headers["location"] == "/admin?msg=push_sample_queued#push"
    (body,) = fake_apns.bodies()
    assert body["terminator"]["sample"] is True
    r = await post("")
    assert r.headers["location"] == "/admin?msg=push_test_queued#push"
    assert fake_apns.bodies()[-1]["aps"]["category"] == "terminator.test"


async def test_a_sample_tries_both_of_a_runs_when_apns_cant_be_reached(
    auth_headers, fake_apns, queue
):
    """As a new run's job does: the rename is still tried when the shoes couldn't be reached,
    and the job raises so its retry sends both again."""
    user_id = _setup(opted_in=False)
    _add(user_id, 1, START, sport_type="Run", name="Morning Run")
    with sync_session() as s:
        device_id = s.exec(select(Device.id).where(Device.push_token == TOKEN)).one()
    fake_apns.answers = [(503, "ServiceUnavailable")]
    with pytest.raises(apns.ApnsUnavailableError):
        followups.send_test_push(str(user_id), str(device_id), "run")
    assert len(fake_apns.requests) == 2
    assert _count(queue, "unavailable") == 1
    assert followups.send_test_push(str(user_id), str(device_id), "run") == "sent"


async def test_a_sample_run_without_write_permission_still_offers_a_rename(
    auth_headers, fake_apns, queue
):
    """No shoes to offer without `activity:write`, but a sample run is never `not_eligible`:
    its rename is kept here (`rename_on_strava` false)."""
    user_id = _setup(write=False, opted_in=False)
    _add(user_id, 1, START, sport_type="Run", name="Tempo", gear_id="g2")
    with sync_session() as s:
        device_id = s.exec(select(Device.id).where(Device.push_token == TOKEN)).one()
    assert followups.send_test_push(str(user_id), str(device_id), "run") == "sent"
    (body,) = fake_apns.bodies()
    assert body["aps"]["category"] == push.Category.run_rename.value
    assert body["terminator"]["rename_on_strava"] is False
    assert body["terminator"]["sample"] is True


# --- Each kind on its own, and when one was last sent -------------------------------------------


def _kinds(**on: bool) -> None:
    """Turn the user's kinds on or off (`run_shoes=False`, ...)."""
    with sync_session() as s:
        user = s.get(User, _user_id())
        for kind, value in on.items():
            setattr(user, f"notify_{kind}", value)
        s.add(user)
        s.commit()


def _sent_times() -> dict[str, object]:
    with sync_session() as s:
        user = s.get(User, _user_id())
        return {kind: getattr(user, f"{kind}_notified_at") for kind in KINDS}


KINDS = ("run_shoes", "run_rename", "workout", "yoga")


def test_every_kind_has_a_switch_and_a_time():
    sendable = set(push.Category) - {push.Category.test}
    assert set(push.KIND_SWITCHES) == set(push.KIND_SENT) == sendable
    # The stretch reminder, a sync finishing and check-in reminders aren't a new activity's
    # notifications: each has its own job.
    others = {push.Category.run_stretch, push.Category.sync_done, push.Category.injury_check_in}
    new_activitys = sendable - others
    assert {c for cs in push.SPORT_CATEGORIES.values() for c in cs} == new_activitys
    for category in sendable:
        assert hasattr(User, push.KIND_SWITCHES[category])
        assert hasattr(User, push.KIND_SENT[category])


@pytest.mark.parametrize(
    ("off", "sport", "name", "expected"),
    [
        ({"run_shoes": False}, "Run", "Morning Run", [RENAME]),
        ({"run_rename": False}, "Run", "Morning Run", [SHOES]),
        ({"run_shoes": False, "run_rename": False}, "Run", "Morning Run", "off"),
        # Only its name missing, and that kind is off: nothing, and why.
        ({"run_rename": False}, "Run", "Lunch Run", "off"),
        ({"workout": False}, "Workout", "Something", "off"),
        ({"yoga": False}, "Yoga", "Yoga", "off"),
        # Another sport's kinds don't matter.
        ({"workout": False, "yoga": False}, "Run", "Morning Run", [SHOES, RENAME]),
    ],
)
async def test_each_kind_can_be_turned_off(auth_headers, off, sport, name, expected):
    _setup()
    _kinds(**off)
    gear = {"gear_id": "g2"} if name == "Lunch Run" else {}
    activity_id = _add(_user_id(), 1, START, sport_type=sport, name=name, **gear)
    assert _categories(_build(activity_id)) == expected


async def test_a_kind_turned_off_isnt_queued_or_sent(auth_headers, fake_apns, queue):
    _setup()
    _kinds(workout=False)
    workout = _new(sport_type="Workout", name="Something")
    assert fake_apns.requests == []
    # A job queued before it was turned off is skipped when it runs.
    assert followups.send_push(str(workout)) == "off"
    # A run still gets its own.
    _new(strava_id=2, sport_type="Run", name="Morning Run")
    assert [b["aps"]["category"] for b in fake_apns.bodies()] == [SHOES, RENAME]


async def test_when_each_kind_was_last_sent(auth_headers, fake_apns, in_worker, queue):
    _setup()
    assert _sent_times() == dict.fromkeys(KINDS)
    _new(sport_type="Run", name="Morning Run")
    assert _sent_times() == {"run_shoes": NOW, "run_rename": NOW, "workout": None, "yoga": None}

    # Only what Apple took: a refused one leaves its time as it was.
    fake_apns.answers = [(400, "BadDeviceToken")]
    _new(strava_id=2, sport_type="Yoga", name="Morning Yoga")
    assert fake_apns.bodies()[-1]["aps"]["category"] == "terminator.yoga"  # it was tried
    assert _sent_times()["yoga"] is None


async def test_samples_ignore_the_kinds_and_dont_count_as_sent(
    client, auth_headers, fake_apns, queue
):
    """A sample shows what each kind looks like, so it's sent even with that kind off, and it
    isn't the last real one."""
    _setup(opted_in=False)
    _kinds(run_shoes=False, run_rename=False)
    _add(_user_id(), 1, START, sport_type="Run", name="Hills", gear_id="g2")
    headers = await _device_headers(client)
    assert (await _sample(client, headers, "run")).status_code == 202
    assert len(fake_apns.requests) == 2
    assert _sent_times() == dict.fromkeys(KINDS)


async def test_kinds_through_the_api(client, auth_headers):
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert all(me[f"notify_{kind}"] is True for kind in KINDS)  # on until turned off
    assert all(me[f"{kind}_notified_at"] is None for kind in KINDS)
    r = await client.patch(
        f"{API}/users/me/preferences",
        json={"notify_run_shoes": False, "notify_yoga": False},
        headers=auth_headers,
    )
    assert r.status_code == 200, r.text
    me = (await client.get(f"{API}/users/me", headers=auth_headers)).json()
    assert [me[f"notify_{kind}"] for kind in KINDS] == [False, True, True, False]


async def test_kinds_on_the_settings_page(client, queue):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'name="notify_run_shoes" value="true" checked' in page
    assert page.count("last sent never") == 6  # four kinds, a sync, check-in reminders
    # Not linked with permission to edit on Strava: says why a run's shoes won't come.
    assert "offered only with permission to edit on Strava" in page

    r = await client.post(
        "/settings/notifications",
        data={"notify_new_activities": "true", "notify_run_rename": "true", "csrf": csrf(client)},
    )
    assert r.headers["location"] == "/settings?msg=notifications_saved#notifications"
    with sync_session() as s:
        user = s.get(User, _user_id())
        assert [getattr(user, f"notify_{kind}") for kind in KINDS] == [False, True, False, False]
        user.run_rename_notified_at = NOW
        s.add(user)
        s.commit()
    page = (await client.get("/settings")).text
    assert page.count("last sent never") == 5
    # Shoes off: nothing to explain.
    assert "offered only with permission to edit on Strava" not in page


async def test_unlinking_strava_forgets_when_they_were_sent(auth_headers, fake_apns, queue):
    """Derived from Strava's activities, so deleted with them (Strava's API Policy)."""
    _setup()
    _new(sport_type="Run", name="Morning Run")
    assert _sent_times()["run_shoes"] == NOW
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        strava.unlink_and_forget(s, account)
    assert _sent_times() == dict.fromkeys(KINDS)
    with sync_session() as s:
        assert s.get(User, _user_id()).notify_run_shoes is True  # the choices stay


def _add_ipad() -> None:
    with sync_session() as s:
        s.add(
            Device(
                user_id=_user_id(),
                name="iPad",
                platform="ios",
                push_token=OTHER_TOKEN,
                last_seen_at=NOW,
            )
        )
        s.commit()


@pytest.mark.parametrize(
    ("second", "raises"),
    [((503, "ServiceUnavailable"), True), ((403, "InvalidProviderToken"), False)],
)
async def test_a_kind_taken_by_one_phone_counts_as_sent(
    auth_headers, fake_apns, queue, second, raises
):
    """The phone took it, though the iPad couldn't be reached (the job retries) or Apple then
    refused the key (the job stops): it was sent, so its time is kept."""
    _setup()
    _add_ipad()
    yoga = _add(_user_id(), 1, START, sport_type="Yoga", name="Morning Yoga")
    fake_apns.answers = [(200, None), second]
    if raises:
        with pytest.raises(apns.ApnsUnavailableError):
            followups.send_push(str(yoga))
    else:
        assert followups.send_push(str(yoga)) == "auth_failed"
    assert _sent_times()["yoga"] == NOW


async def test_a_job_finishing_after_an_unlink_writes_no_time(
    auth_headers, fake_apns, queue, monkeypatch
):
    """A notification sent while Strava was being unlinked: its time isn't written back."""
    _setup()
    yoga = _add(_user_id(), 1, START, sport_type="Yoga", name="Morning Yoga")
    real = apns.send

    def unlink_then_send(*args, **kwargs):
        with sync_session() as s:
            strava.unlink_and_forget(s, s.exec(select(StravaAccount)).one())
        return real(*args, **kwargs)

    with sync_session() as s:
        activity = s.get(StravaActivity, yoga)
        user = s.get(User, _user_id())
        built = push.build(s, user, activity, can_write=True)
        devices = push._devices(s, user.id)
        monkeypatch.setattr(apns, "send", unlink_then_send)
        account_id = s.exec(select(StravaAccount.id)).one()
        result = push._send_each(
            s, fakeredis.FakeRedis(), user.id, devices, built, "test", note_for=account_id
        )
    assert result == "sent"
    assert _sent_times() == dict.fromkeys(KINDS)


async def test_a_kind_turned_off_still_shows_whats_missing(client, auth_headers):
    """Only the notification stops: `missing` (and `?missing=`) still list it (#64)."""
    _setup()
    _kinds(run_shoes=False, run_rename=False, workout=False, yoga=False)
    run = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run")
    listed = (await client.get(f"{API}/activities", headers=auth_headers)).json()["items"]
    assert [(a["id"], a["missing"]) for a in listed] == [(str(run), ["shoes", "name"])]
    r = await client.get(f"{API}/activities?missing=shoes", headers=auth_headers)
    assert [a["id"] for a in r.json()["items"]] == [str(run)]


async def test_an_activity_deleted_while_sending_still_counts(auth_headers, fake_apns, queue):
    """Deleted on Strava as its notification went out: Apple took it, so its time is kept."""
    _setup()
    yoga = _add(_user_id(), 1, START, sport_type="Yoga", name="Morning Yoga")
    real = apns.send

    def delete_then_send(*args, **kwargs):
        with sync_session() as s:
            s.delete(s.get(StravaActivity, yoga))
            s.commit()
        return real(*args, **kwargs)

    with sync_session() as s:
        activity = s.get(StravaActivity, yoga)
        user = s.get(User, _user_id())
        built = push.build(s, user, activity, can_write=True)
        devices = push._devices(s, user.id)
        account_id = s.exec(select(StravaAccount.id)).one()
    with pytest.MonkeyPatch.context() as mp, sync_session() as s:
        mp.setattr(apns, "send", delete_then_send)
        result = push._send_each(
            s, fakeredis.FakeRedis(), _user_id(), devices, built, "test", note_for=account_id
        )
    assert result == "sent"
    assert _sent_times()["yoga"] == NOW


async def test_a_relink_while_sending_writes_no_time(auth_headers, fake_apns, queue):
    """Unlinked and linked again as it went out: the times were cleared, and stay so."""
    _setup()
    yoga = _add(_user_id(), 1, START, sport_type="Yoga", name="Morning Yoga")
    real = apns.send

    def relink_then_send(*args, **kwargs):
        with sync_session() as s:
            old = s.exec(select(StravaAccount)).one()
            strava.unlink_and_forget(s, old)
            s.add(
                StravaAccount(
                    user_id=_user_id(),
                    athlete_id=4242,
                    scope="read",
                    access_token_enc=encrypt("a"),
                    refresh_token_enc=encrypt("r"),
                    expires_at=NOW + timedelta(hours=6),
                )
            )
            s.commit()
        return real(*args, **kwargs)

    with sync_session() as s:
        activity = s.get(StravaActivity, yoga)
        user = s.get(User, _user_id())
        built = push.build(s, user, activity, can_write=True)
        devices = push._devices(s, user.id)
        account_id = s.exec(select(StravaAccount.id)).one()
    with pytest.MonkeyPatch.context() as mp, sync_session() as s:
        mp.setattr(apns, "send", relink_then_send)
        push._send_each(
            s, fakeredis.FakeRedis(), _user_id(), devices, built, "test", note_for=account_id
        )
    assert _sent_times() == dict.fromkeys(KINDS)


# --- Sending an activity's notifications again (POST /activities/{id}/notify) -------------------


async def test_an_activitys_notifications_sent_again(client, auth_headers, fake_apns, queue):
    """Any age, with notifications for new activities off and its kinds off: everything its
    sport gets, as a real one (no "Sample:"), and it counts as the last of each kind."""
    _setup(opted_in=False)
    _kinds(run_shoes=False, run_rename=False)
    old = _add(
        _user_id(), 1, NOW - timedelta(days=30), sport_type="Run", name="Tempo", gear_id="g2"
    )
    r = await client.post(f"{API}/activities/{old}/notify", headers=auth_headers)
    assert r.status_code == 202, r.text
    assert r.json()["already_queued"] is False
    shoes, rename = fake_apns.bodies()  # nothing missing, both offered
    assert (shoes["aps"]["category"], rename["aps"]["category"]) == (SHOES, RENAME)
    for body in (shoes, rename):
        assert body["terminator"]["activity_id"] == str(old)
        assert "sample" not in body["terminator"]
        assert not body["aps"]["alert"]["title"].startswith(push.SAMPLE_TITLE)
    assert [rq.headers["apns-collapse-id"] for rq in fake_apns.requests] == [
        f"{old}:shoes",
        f"{old}:rename",
    ]
    job = (await client.get(f"{API}/jobs/{r.json()['job_id']}", headers=auth_headers)).json()
    assert job["result"] == "sent"
    assert _sent_times()["run_shoes"] == NOW and _sent_times()["run_rename"] == NOW
    assert _count(queue, "sent") == 1


async def test_sending_again_is_refused_when_it_cant_go(client, auth_headers, fake_apns, queue):
    _setup()
    creds = {"email": "other@example.com", "password": "otherpass123"}
    await client.post(f"{API}/auth/register", json=creds)
    r = await client.post(
        f"{API}/auth/login", data={"username": creds["email"], "password": creds["password"]}
    )
    other_headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    ride = _add(_user_id(), 1, START, sport_type="Ride", name="Morning Ride")
    run = _add(_user_id(), 2, START, sport_type="Run", name="Morning Run")
    url = f"{API}/activities/{{}}/notify"
    assert (await client.post(url.format(ride), headers=auth_headers)).status_code == 422
    assert (await client.post(url.format(run), headers=other_headers)).status_code == 404
    with sync_session() as s:
        s.merge(ServerSetting(key=server_settings.PUSH, value=False))
        s.commit()
    assert (await client.post(url.format(run), headers=auth_headers)).status_code == 503
    with sync_session() as s:
        s.merge(ServerSetting(key=server_settings.PUSH, value=True))
        for device in s.exec(select(Device)):
            device.push_token = None
            s.add(device)
        s.commit()
    r = await client.post(url.format(run), headers=auth_headers)
    assert r.status_code == 409 and "phones" in r.json()["detail"]
    assert fake_apns.requests == []


async def test_a_job_sent_again_still_checks_when_it_runs(auth_headers, fake_apns, queue):
    """Checked again when the job runs: a deactivated owner gets nothing."""
    _setup()
    run = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run")
    with sync_session() as s:
        user = s.get(User, _user_id())
        user.is_active = False
        s.add(user)
        s.commit()
    assert followups.send_push(str(run), True) == "inactive"
    assert fake_apns.requests == []


async def test_the_activity_pages_button(client, fake_apns, queue):
    await signup(client)
    _setup(opted_in=False)
    run = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run")
    ride = _add(_user_id(), 2, START, sport_type="Ride", name="Morning Ride")
    page = (await client.get(f"/activities/{run}")).text
    assert f'action="/activities/{run}/notify"' in page and "Send notification" in page
    assert "Send notification" not in (await client.get(f"/activities/{ride}")).text

    r = await client.post(f"/activities/{run}/notify", data={"csrf": csrf(client)})
    assert r.status_code == 303
    assert r.headers["location"] == f"/activities/{run}?msg=notify_queued"
    assert len(fake_apns.requests) == 2

    r = await client.post(f"/activities/{ride}/notify", data={"csrf": csrf(client)})
    assert r.headers["location"] == f"/activities/{ride}?msg=notify_sport"
    # Without CSRF: refused, nothing sent.
    r = await client.post(f"/activities/{run}/notify")
    assert r.status_code in (400, 403) and len(fake_apns.requests) == 2


async def test_no_button_while_the_server_cant_send(client, queue):
    await signup(client)
    _setup()
    run = _add(_user_id(), 1, START, sport_type="Run", name="Morning Run")
    assert "Send notification" not in (await client.get(f"/activities/{run}")).text  # no APNs


async def test_a_workout_without_presets_has_nothing_to_send_again(
    client, auth_headers, fake_apns, queue
):
    """Refused at once (409, with why), rather than a job ending `not_eligible` (#68)."""
    _setup()
    workout = _add(_user_id(), 1, START, sport_type="WeightTraining", name="Lifting")
    r = await client.post(f"{API}/activities/{workout}/notify", headers=auth_headers)
    assert r.status_code == 409 and "presets" in r.json()["detail"]
    # The default presets are for Workout: one of those is offered them.
    other = _add(_user_id(), 2, START, sport_type="Workout", name="Lifting")
    assert (
        await client.post(f"{API}/activities/{other}/notify", headers=auth_headers)
    ).status_code == (202)
    assert [b["aps"]["category"] for b in fake_apns.bodies()] == ["terminator.workout"]
