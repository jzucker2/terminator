"""Deleting an account: Settings, DELETE /users/me and the delete-user command. Everything of
the user's goes, after revoking our access at Strava; if Strava can't be reached, nothing does."""

import uuid
from datetime import UTC, date, datetime

import pytest
from sqlmodel import col, delete, select
from stravalib import exc

from app.cli import CliError, delete_user, main
from app.core.config import get_settings
from app.core.db import sync_session
from app.models import (
    ApiKey,
    AppleHealthDaily,
    AppleHealthMeasurement,
    BugReport,
    Deletion,
    Device,
    Exercise,
    Injury,
    InjuryCheckIn,
    Routine,
    StravaAccount,
    StravaActivity,
    StravaBestEffort,
    StravaGear,
    User,
    Webhook,
    Workout,
    WorkoutEntry,
)
from app.models.api_key import ApiKeyScope
from app.models.device import DevicePlatform
from app.services import strava
from app.services.api_keys import new_api_key
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_web import PASSWORD, csrf, link_strava, make_superuser, other_client, signup

API = "/api/v1"
EMAIL = "runner@example.com"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(activities=[make_activity(1, gear_id="g1"), make_activity(2, days_ago=2)])
    f.gear = {"g1": make_gear("g1")}
    monkeypatch.setattr(strava, "new_client", f)
    return f


def _counts() -> dict[str, int]:
    """Rows of everything a user can have."""
    tables = {
        "users": User,
        "strava_accounts": StravaAccount,
        "activities": StravaActivity,
        "best_efforts": StravaBestEffort,
        "gear": StravaGear,
        "devices": Device,
        "webhooks": Webhook,
        "api_keys": ApiKey,
        "exercises": Exercise,
        "routines": Routine,
        "workouts": Workout,
        "workout_entries": WorkoutEntry,
        "injuries": Injury,
        "injury_check_ins": InjuryCheckIn,
        "measurements": AppleHealthMeasurement,
        "daily_totals": AppleHealthDaily,
        "bug_reports": BugReport,
        "deletions": Deletion,
    }
    with sync_session() as s:
        return {name: len(s.exec(select(table)).all()) for name, table in tables.items()}


EMPTY = dict.fromkeys(
    (
        "users",
        "strava_accounts",
        "activities",
        "best_efforts",
        "gear",
        "devices",
        "webhooks",
        "api_keys",
        "exercises",
        "routines",
        "workouts",
        "workout_entries",
        "injuries",
        "injury_check_ins",
        "measurements",
        "daily_totals",
        "bug_reports",
        "deletions",
    ),
    0,
)


async def _user_with_everything(client) -> None:
    """A signed-up, Strava-linked user with a device, a webhook, an API key (a metrics key, so
    they're a superuser), an injury with a check-in, a body measurement, a bug report and a
    run's best effort."""
    await signup(client)
    await link_strava(client)
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == EMAIL)).one()
        user.is_superuser = True
        s.add(
            Device(
                user_id=user.id,
                name="Phone",
                platform=DevicePlatform.ios,
                last_seen_at=datetime.now(UTC),
            )
        )
        s.add(Webhook(user_id=user.id, url="https://hooks.example.com/x", secret_enc="x"))
        key, _ = new_api_key(user, "prometheus", [ApiKeyScope.metrics])
        s.add(key)
        s.add(Exercise(user_id=user.id, kind="exercise", name="Sled push"))
        s.add(Routine(user_id=user.id, name="Push day"))
        injury = Injury(user_id=user.id, name="Sprained ankle", started_on=date(2026, 12, 1))
        s.add(injury)
        s.flush()
        s.add(InjuryCheckIn(injury_id=injury.id, checked_on=date(2026, 12, 2), pain=3))
        run = s.exec(select(StravaActivity)).first()
        assert run is not None
        workout = Workout(user_id=user.id, activity_id=run.id, done_on=date(2026, 12, 1))
        s.add(workout)
        s.flush()
        s.add(
            WorkoutEntry(
                workout_id=workout.id,
                position=0,
                exercise_id=uuid.uuid4(),
                exercise_name="Sled push",
                exercise_kind="exercise",
            )
        )
        s.add(StravaBestEffort(activity_id=run.id, name="5K", distance_m=5000, elapsed_time_s=1500))
        s.add(
            AppleHealthMeasurement(
                user_id=user.id,
                kind="weight",
                value=70.0,
                measured_at=datetime(2026, 12, 2, tzinfo=UTC),
                source="health",
                sample_id="sample-1",
            )
        )
        s.add(AppleHealthDaily(user_id=user.id, kind="steps", day=date(2026, 12, 2), value=9000))
        s.add(BugReport(user_id=user.id, summary="Steps are wrong", report="# report"))
        s.add(AppleHealthDaily(user_id=user.id, kind="steps", day=date(2026, 12, 1), value=1))
        s.commit()
        # Deleting that day records it (GET /changes), as any deletion does.
        s.exec(delete(AppleHealthDaily).where(col(AppleHealthDaily.day) == date(2026, 12, 1)))
        s.commit()
    assert _counts() == {
        "users": 1,
        "strava_accounts": 1,
        "activities": 2,
        "best_efforts": 1,
        "gear": 1,
        "devices": 1,
        "webhooks": 1,
        "api_keys": 1,
        "exercises": 1,
        "routines": 1,
        "workouts": 1,
        "workout_entries": 1,
        "injuries": 1,
        "injury_check_ins": 1,
        "measurements": 1,
        "daily_totals": 1,
        "bug_reports": 1,
        "deletions": 1,
    }


async def _delete(client, password: str = PASSWORD):
    return await client.post(
        "/settings/delete-account", data={"password": password, "csrf": csrf(client)}
    )


async def test_settings_deletes_everything(client, fake):
    await _user_with_everything(client)
    r = await _delete(client)
    assert r.status_code == 303
    assert r.headers["location"] == "/login?msg=account_deleted"
    assert ("deauthorize", "access-1") in fake.calls  # revoked at Strava first
    assert _counts() == EMPTY
    assert (await client.get("/settings")).status_code == 303  # logged out
    page = (await client.get("/login?msg=account_deleted")).text
    assert "Your account and all its data are deleted." in page
    await signup(client)  # the address is free again


async def test_a_wrong_password_deletes_nothing(client, fake):
    await _user_with_everything(client)
    before = _counts()
    r = await _delete(client, "not-my-password")
    assert r.status_code == 400
    assert "The password is wrong." in r.text
    assert _counts() == before
    assert not any(call[0] == "deauthorize" for call in fake.calls)


async def test_strava_unreachable_deletes_nothing(client, fake):
    await _user_with_everything(client)
    before = _counts()
    fake.deauthorize_error = exc.Fault("503 Service Unavailable")
    r = await _delete(client)
    assert r.headers["location"] == "/settings?msg=delete_failed#delete-account"
    assert _counts() == before
    assert (await client.get("/settings")).status_code == 200  # still logged in


async def test_a_revoked_grant_does_not_stop_it(client, fake):
    await _user_with_everything(client)
    fake.deauthorize_error = exc.AccessUnauthorized("Unauthorized")  # already gone at Strava
    assert (await _delete(client)).headers["location"] == "/login?msg=account_deleted"
    assert _counts() == EMPTY


async def test_without_strava(client, fake):
    await signup(client)
    assert (await _delete(client)).headers["location"] == "/login?msg=account_deleted"
    assert _counts() == EMPTY
    assert fake.calls == []


async def test_only_that_user_is_deleted(client, fake, app):
    await _user_with_everything(client)
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        await _delete(other)
    assert _counts()["users"] == 1
    assert _counts()["activities"] == 2


async def test_api_deletes_everything(client, fake):
    await _user_with_everything(client)
    r = await client.post(f"{API}/auth/login", data={"username": EMAIL, "password": PASSWORD})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.request("DELETE", f"{API}/users/me", headers=headers, json={"password": "x"})
    assert r.status_code == 403
    assert _counts()["users"] == 1

    fake.deauthorize_error = exc.Fault("503 Service Unavailable")
    r = await client.request(
        "DELETE", f"{API}/users/me", headers=headers, json={"password": PASSWORD}
    )
    assert r.status_code == 502
    assert _counts()["activities"] == 2

    fake.deauthorize_error = None
    r = await client.request(
        "DELETE", f"{API}/users/me", headers=headers, json={"password": PASSWORD}
    )
    assert r.status_code == 204
    assert _counts() == EMPTY
    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 401


async def test_superusers_are_told_what_more_goes(client, fake, app):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'id="delete-account"' in page and "You're a superuser" not in page

    make_superuser()
    page = (await client.get("/settings")).text
    assert "You're a superuser" in page
    assert "You're also the only superuser" in page

    async with await other_client(app) as other:
        await signup(other, "other@example.com")
    make_superuser("other@example.com")
    page = (await client.get("/settings")).text
    assert "You're a superuser" in page
    assert "only superuser" not in page


async def test_cli_delete_user(client, fake, capsys):
    await _user_with_everything(client)
    with sync_session() as s:
        with pytest.raises(CliError, match="no user"):
            delete_user(s, "nobody@example.com", confirmed=True)
        with pytest.raises(CliError, match="add --yes"):
            delete_user(s, EMAIL, confirmed=False)
        fake.deauthorize_error = exc.Fault("503 Service Unavailable")
        with pytest.raises(CliError, match="nothing was deleted"):
            delete_user(s, EMAIL, confirmed=True)
    assert _counts()["activities"] == 2

    fake.deauthorize_error = None
    capsys.readouterr()  # drop the logs so far
    main(["delete-user", "Runner@Example.com", "--yes"])
    printed = capsys.readouterr().out.splitlines()
    assert printed[-1] == f"deleted {EMAIL} and all their data"
    assert _counts() == EMPTY


async def test_wrong_passwords_count_against_the_login_limits(client, fake, monkeypatch):
    """A stolen login can't be used to guess the password: wrong ones here count like failed
    logins, in Settings (deleting, changing the password) and the API."""
    monkeypatch.setattr(get_settings(), "login_max_failures_per_email", 3)
    await signup(client)
    r = await client.post(f"{API}/auth/login", data={"username": EMAIL, "password": PASSWORD})
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    assert (await _delete(client, "wrong-1")).status_code == 400
    data = {"current": "wrong-2", "new": "new-password-1", "confirm": "new-password-1"}
    r = await client.post("/settings/password", data={**data, "csrf": csrf(client)})
    assert r.status_code == 400
    r = await client.request("DELETE", f"{API}/users/me", headers=headers, json={"password": "w"})
    assert r.status_code == 403

    # The limit is used up: even the right password waits now.
    r = await _delete(client)
    assert r.status_code == 429 and "Too many wrong passwords" in r.text
    assert int(r.headers["Retry-After"]) > 0
    r = await client.post(
        "/settings/password", data={**data, "current": PASSWORD, "csrf": csrf(client)}
    )
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
    r = await client.request(
        "DELETE", f"{API}/users/me", headers=headers, json={"password": PASSWORD}
    )
    assert r.status_code == 429 and "Retry-After" in r.headers
    r = await client.post(f"{API}/auth/login", data={"username": EMAIL, "password": PASSWORD})
    assert r.status_code == 429  # the same limit as logins
    assert _counts()["users"] == 1


async def test_a_right_password_uses_up_nothing(client, fake, monkeypatch):
    monkeypatch.setattr(get_settings(), "login_max_failures_per_email", 1)
    await signup(client)
    for n in range(3):
        new = f"new-password-{n}"
        old = PASSWORD if n == 0 else f"new-password-{n - 1}"
        data = {"current": old, "new": new, "confirm": new, "csrf": csrf(client)}
        r = await client.post("/settings/password", data=data)
        assert r.headers["location"] == "/settings?msg=password_changed"


async def test_cli_delete_user_with_an_expiring_session(client, fake):
    """The success line doesn't read the deleted row, even from a session that expires what
    it loaded on commit (the CLI's doesn't: sync_session sets expire_on_commit=False)."""
    from sqlmodel import Session

    from app.core.db import get_sync_engine

    await signup(client)
    with Session(get_sync_engine(), expire_on_commit=True) as s:
        assert delete_user(s, EMAIL, confirmed=True) == f"deleted {EMAIL} and all their data"
    assert _counts() == EMPTY
