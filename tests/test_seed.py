"""Made-up data for a development server (`python -m app.cli seed`, app/services/seed.py)."""

import io
import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import col, select

from app.cli import main
from app.core.config import get_settings
from app.core.db import sync_session
from app.models import AppleHealthDaily, AppleHealthMeasurement, StravaActivity, StravaGear, User
from app.models.apple_health import KINDS, DailyKind, MeasurementKind
from app.services import seed, strava, users
from app.web.charts import decode_polyline
from tests.test_web import csrf

PASSWORD = "made-up-password"
EMAIL = "demo@example.com"


@pytest.fixture(autouse=True)
def development(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "environment", "development")


def _seed(monkeypatch: pytest.MonkeyPatch, *args: str, email: str = EMAIL) -> str:
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    main(["seed", email, *args])
    return email


def _user(email: str = EMAIL) -> User:
    with sync_session() as s:
        return s.exec(select(User).where(User.email == email)).one()


def _rows(model, user: User) -> list:
    with sync_session() as s:
        return list(s.exec(select(model).where(col(model.user_id) == user.id)))


def test_seed_makes_a_new_account_full_of_made_up_data(_migrated_db, monkeypatch, capsys, clock):
    # Which weekdays the 60 days hold changes the count: pinned, so it's the same every day.
    now = datetime(2026, 12, 20, 15, tzinfo=UTC)
    clock(now)
    _seed(monkeypatch, "--days", "60")
    out = capsys.readouterr().out
    assert out.startswith(f"created {EMAIL} with ") and out.endswith("(made up)\n")
    user = _user()
    assert user.full_name == "Made-up Runner" and not user.is_superuser
    assert user.daily_step_goal == seed.STEP_GOAL

    activities = _rows(StravaActivity, user)
    # About seven a week: five runs, strength (and yoga), a ride or swim, some walks.
    assert 40 < len(activities) < 90
    assert {"Run", "Ride", "WeightTraining"} <= {a.sport_type for a in activities}
    assert all(a.strava_id < 0 and a.athlete_id is None for a in activities)
    # Stored as if fully fetched, so no backfill or trickle counts them as missing.
    assert not any(strava.needs_details(a) for a in activities)
    assert all(now - timedelta(days=61) < a.start_date <= now for a in activities)
    runs = [a for a in activities if a.sport_type == "Run"]
    assert all(a.summary_polyline and a.distance_m and a.gear_id for a in runs)
    assert any(a.device_name == seed.GARMIN for a in runs)  # Garmin attribution shows too

    gear = _rows(StravaGear, user)
    assert sorted(g.strava_id[:7] for g in gear) == ["b-seed-", "g-seed-", "g-seed-", "g-seed-"]
    for g in gear:  # each item's distance is what its activities add up to
        used = sum(a.distance_m or 0 for a in activities if a.gear_id == g.strava_id)
        assert g.distance_m == pytest.approx(used, abs=1)

    measurements = _rows(AppleHealthMeasurement, user)
    assert {m.kind for m in measurements} == set(MeasurementKind)
    for m in measurements:  # within what an upload would accept
        assert KINDS[MeasurementKind(m.kind)].low <= m.value <= KINDS[MeasurementKind(m.kind)].high
    daily = _rows(AppleHealthDaily, user)
    assert len(daily) == 60 * len(DailyKind)
    steps = {d.day: d.value for d in daily if d.kind == DailyKind.steps}
    running = {d.day: d.value for d in daily if d.kind == DailyKind.running_steps}
    assert all(0 <= running[day] <= steps[day] for day in steps)


@pytest.mark.parametrize("hour", [0, 6, 13, 23])
def test_nothing_seeded_is_later_than_now(_migrated_db, monkeypatch, clock, hour):
    """Whatever the time of day: today has only what's happened so far."""
    tz = get_settings().timezone
    now = datetime.now(tz).replace(hour=hour, minute=1).astimezone(UTC)
    clock(now.astimezone(tz))
    _seed(monkeypatch, "--days", "14")
    user = _user()
    assert all(a.start_date <= now for a in _rows(StravaActivity, user))
    assert all(m.measured_at <= now for m in _rows(AppleHealthMeasurement, user))
    if hour == 0:  # a minute into the day: nothing from today yet but tiny totals
        today = now.astimezone(tz).date()
        assert not [a for a in _rows(StravaActivity, user) if a.start_date_local.date() == today]
        steps = [d.value for d in _rows(AppleHealthDaily, user) if d.day == today]
        assert max(steps) < 100


def test_seed_never_calls_strava_and_shows_in_the_api(_migrated_db, monkeypatch):
    def no_strava(*args, **kwargs):
        raise AssertionError("seeding called Strava")

    monkeypatch.setattr(strava, "new_client", no_strava)
    _seed(monkeypatch, "--days", "14")
    user = _user()
    with sync_session() as s:  # nothing for a details backfill: it has no linked athlete
        assert list(s.exec(strava.missing_details_query(user.id))) == []


async def test_seeded_account_logs_in_and_lists_its_data(_migrated_db, monkeypatch, client):
    _seed(monkeypatch, "--days", "21")
    login = await client.post("/api/v1/auth/login", data={"username": EMAIL, "password": PASSWORD})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    page = (await client.get("/api/v1/activities", headers=headers)).json()
    assert page["total"] == len(_rows(StravaActivity, _user()))
    gear = (await client.get("/api/v1/gear", headers=headers)).json()
    assert len(gear) == 4
    # Its page has no link to Strava, which doesn't have it.
    await client.get("/login")  # sets the CSRF cookie
    form = {"email": EMAIL, "password": PASSWORD, "csrf": csrf(client)}
    assert (await client.post("/login", data=form)).status_code == 303
    html = (await client.get(f"/activities/{page['items'][0]['id']}")).text
    assert "View on Strava" not in html
    # A named one shows its description, which the page reads from `raw`.
    named = next(a for a in _rows(StravaActivity, _user()) if a.description)
    assert named.raw["description"] == named.description
    html = (await client.get(f"/activities/{named.id}")).text
    assert "Made-up data for trying the app out." in html


def test_seed_refuses_production_before_asking_for_a_password(_migrated_db, monkeypatch):
    monkeypatch.setattr(get_settings(), "environment", "production")
    stdin = io.StringIO(PASSWORD + "\n")
    monkeypatch.setattr("sys.stdin", stdin)
    with pytest.raises(SystemExit, match="for development servers: ENVIRONMENT is production"):
        main(["seed", EMAIL])
    assert stdin.tell() == 0  # not read
    with sync_session() as s:
        assert s.exec(select(User)).first() is None
        with pytest.raises(seed.SeedRefusedError):  # the service refuses too
            seed.seed(s, User(email="x@example.com", hashed_password="x"))


def test_seed_refuses_an_email_already_registered(_migrated_db, monkeypatch):
    _seed(monkeypatch, "--days", "3")
    before = len(_rows(StravaActivity, _user()))
    stdin = io.StringIO(PASSWORD + "\n")
    monkeypatch.setattr("sys.stdin", stdin)
    with pytest.raises(SystemExit, match="already registered"):
        main(["seed", EMAIL.upper()])
    assert stdin.tell() == 0
    assert len(_rows(StravaActivity, _user())) == before


@pytest.mark.parametrize("days", ["0", "731"])
def test_seed_refuses_days_out_of_range(_migrated_db, monkeypatch, days):
    with pytest.raises(SystemExit):
        _seed(monkeypatch, "--days", days)
    with sync_session() as s:
        assert s.exec(select(User)).first() is None


def test_a_failed_seed_leaves_no_account_behind(_migrated_db, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("seeding broke")

    monkeypatch.setattr(seed, "_daily", broken)
    with pytest.raises(RuntimeError):
        _seed(monkeypatch, "--days", "5")
    with sync_session() as s:
        assert s.exec(select(User)).first() is None
        assert s.exec(select(StravaActivity)).first() is None
    monkeypatch.undo()
    monkeypatch.setattr(get_settings(), "environment", "development")
    _seed(monkeypatch, "--days", "5")  # and it can be tried again


def test_seeded_accounts_never_share_ids(_migrated_db, monkeypatch):
    _seed(monkeypatch, "--days", "10", email="a@example.com")
    _seed(monkeypatch, "--days", "10", email="b@example.com")
    a, b = (
        _rows(StravaActivity, _user("a@example.com")),
        _rows(StravaActivity, _user("b@example.com")),
    )
    assert max(x.strava_id for x in b) < min(x.strava_id for x in a)
    assert not {g.strava_id for g in _rows(StravaGear, _user("a@example.com"))} & {
        g.strava_id for g in _rows(StravaGear, _user("b@example.com"))
    }


def test_delete_user_removes_everything_seeded(_migrated_db, monkeypatch):
    _seed(monkeypatch, "--days", "10")
    user = _user()
    with sync_session() as s:
        users.delete_user(s, user.id)
    for model in (StravaActivity, StravaGear, AppleHealthMeasurement, AppleHealthDaily):
        assert _rows(model, user) == []


def test_polylines_decode_to_the_loop():
    points = [(37.7694, -122.4862), (37.77, -122.48), (37.768, -122.49), (37.7694, -122.4862)]
    decoded = decode_polyline(seed.encode_polyline(points))
    flat = [x for point in points for x in point]
    assert [x for point in decoded for x in point] == pytest.approx(flat, abs=1e-5)


@pytest.mark.no_database
def test_a_split_of_a_few_metres_takes_a_second():
    """The last split can be a metre or two: its made-up time is never 0 (its speed divides
    by it)."""
    rng = random.Random(0)  # noqa: S311 - made-up data, not secrets
    rows = seed._splits(rng, 1001.5, 300, 150.0, 1000.0)
    assert [r["distance"] for r in rows] == [1000.0, 1.5]
    assert rows[-1]["moving_time"] == 1 and rows[-1]["average_speed"] == 1.5
