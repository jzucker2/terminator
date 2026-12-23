"""The web GUI: cookie login, CSRF, pages, Strava linking from the browser, settings."""

import re
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from app.core.config import Settings, get_settings
from app.core.db import sync_session
from app.core.security import create_access_token
from app.models import ApiKey, StravaActivity, User
from app.services import strava
from app.web import charts, routes
from app.web.session import CSRF_COOKIE, SESSION_COOKIE
from tests.fakes import FakeStrava, make_activity, make_gear

PASSWORD = "hunter2hunter2"
# Google's example polyline: (38.5, -120.2), (40.7, -120.95), (43.252, -126.453).
POLYLINE = "_p~iF~ps|U_ulLnnqC_mqNvxq`@"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=40, gear_id="g1"),
            make_activity(
                2, days_ago=2, gear_id="g1", map={"id": "a2", "summary_polyline": POLYLINE}
            ),
            make_activity(3, days_ago=1, sport_type="Ride", type="Ride", name="Evening ride"),
        ]
    )
    f.gear = {"g1": make_gear("g1", name="Trail shoes")}
    monkeypatch.setattr(strava, "new_client", f)
    return f


def csrf(client: AsyncClient) -> str:
    return client.cookies[CSRF_COOKIE]


async def signup(client: AsyncClient, email: str = "runner@example.com") -> None:
    await client.get("/register")  # sets the CSRF cookie
    r = await client.post(
        "/register",
        data={"email": email, "password": PASSWORD, "confirm": PASSWORD, "csrf": csrf(client)},
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/integrations?msg=welcome"


async def link_strava(client: AsyncClient) -> None:
    r = await client.get("/integrations/strava/connect")
    assert r.status_code == 303
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    r = await client.get(
        "/api/v1/strava/callback",
        params={"code": "abc", "state": state, "scope": "read,activity:read_all"},
    )
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/integrations?msg=strava_linked"


def make_superuser(email: str = "runner@example.com") -> None:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == email)).one()
        user.is_superuser = True
        s.add(user)
        s.commit()


async def other_client(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# --- Login, sessions, CSRF ------------------------------------------------------------


async def test_pages_need_a_login(client):
    r = await client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = await client.get("/activities?sport=Run")
    assert r.status_code == 303
    assert r.headers["location"] == "/login?next=%2Factivities%3Fsport%3DRun"
    # HTMX requests are told to navigate, so the login page isn't swapped into a fragment.
    r = await client.get("/activities", headers={"HX-Request": "true"})
    assert r.headers["HX-Redirect"] == "/login?next=%2Factivities"


async def test_signup_logs_in_with_safe_cookies(client):
    await signup(client)
    r = await client.get("/register")  # sets cookies again? no: logged in, so redirected
    assert r.status_code == 303
    r = await client.get("/integrations")
    assert r.status_code == 200
    assert "Connect with Strava" in r.text

    await client.get("/logout")  # GET does nothing
    # The session cookie is httpOnly and SameSite=Lax (Secure only in production).
    fresh = await other_client(client._transport.app)  # type: ignore[attr-defined]
    async with fresh:
        await fresh.get("/login")
        r = await fresh.post(
            "/login",
            data={"email": "runner@example.com", "password": PASSWORD, "csrf": csrf(fresh)},
        )
    cookie = next(v for k, v in r.headers.multi_items() if v.startswith(SESSION_COOKIE + "="))
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert "Secure" not in cookie


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ({"email": "nope", "password": PASSWORD, "confirm": PASSWORD}, "valid email"),
        ({"email": "a@example.com", "password": "short", "confirm": "short"}, "8 to 128"),
        ({"email": "a@example.com", "password": PASSWORD, "confirm": "different1"}, "match"),
    ],
)
async def test_signup_errors(client, data, error):
    await client.get("/register")
    r = await client.post("/register", data={**data, "csrf": csrf(client)})
    assert r.status_code == 400
    assert error in r.text
    assert SESSION_COOKIE not in client.cookies


async def test_signup_with_a_taken_email(client):
    await signup(client)
    async with await other_client(client._transport.app) as other:  # type: ignore[attr-defined]
        await other.get("/register")
        data = {"email": "Runner@Example.com", "password": PASSWORD, "confirm": PASSWORD}
        r = await other.post("/register", data={**data, "csrf": csrf(other)})
    assert r.status_code == 400
    assert "already registered" in r.text


async def test_login_and_next(client):
    await signup(client)
    async with await other_client(client._transport.app) as c:  # type: ignore[attr-defined]
        await c.get("/login")
        bad = {"email": "runner@example.com", "password": "wrong-password", "csrf": csrf(c)}
        r = await c.post("/login", data=bad)
        assert r.status_code == 400 and "Incorrect email or password" in r.text

        good = {"email": "runner@example.com", "password": PASSWORD, "csrf": csrf(c)}
        r = await c.post("/login", data={**good, "next": "/totals?period=year"})
        assert r.headers["location"] == "/totals?period=year"
        c.cookies.delete(SESSION_COOKIE)
        for evil in ("https://evil.example", "//evil.example", "/\\evil.example"):
            r = await c.post("/login", data={**good, "next": evil, "csrf": csrf(c)})
            assert r.headers["location"] == "/", evil
            c.cookies.delete(SESSION_COOKIE)


async def test_inactive_users_cant_log_in_or_stay_logged_in(client):
    await signup(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.is_active = False
        s.add(user)
        s.commit()
    assert (await client.get("/activities")).status_code == 303
    r = await client.post(
        "/login", data={"email": "runner@example.com", "password": PASSWORD, "csrf": csrf(client)}
    )
    assert r.status_code == 400 and "disabled" in r.text


async def test_posts_need_the_csrf_token(client):
    await signup(client)
    for data in ({}, {"csrf": "wrong"}):
        r = await client.post("/settings/profile", data={"full_name": "X", **data})
        assert r.status_code == 403
    # The header works too (HTMX sends it).
    r = await client.post(
        "/settings/profile", data={"full_name": "X"}, headers={"X-CSRF-Token": csrf(client)}
    )
    assert r.status_code == 303
    # Login itself is protected, so another site can't log a browser into its account.
    client.cookies.clear()
    r = await client.post("/login", data={"email": "runner@example.com", "password": PASSWORD})
    assert r.status_code == 403


async def test_logout(client):
    await signup(client)
    r = await client.post("/logout", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/login?msg=logged_out"
    assert SESSION_COOKIE not in client.cookies
    assert (await client.get("/activities")).status_code == 303


async def test_api_tokens_arent_sessions(client):
    await signup(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
    client.cookies.set(SESSION_COOKIE, create_access_token(user.id))
    assert (await client.get("/activities")).status_code == 303


async def test_security_headers(client):
    r = await client.get("/login")
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["vary"] == "HX-Request, HX-Boosted, HX-History-Restore-Request"


async def test_static_and_api_errors_stay_as_they_were(client):
    r = await client.get("/static/htmx.min.js")
    assert r.status_code == 200
    # API errors are JSON even for a browser; GUI errors are pages.
    r = await client.get("/api/v1/strava/account", headers={"accept": "text/html"})
    assert r.headers["content-type"] == "application/json"
    await signup(client)
    r = await client.get("/gear/nope", headers={"accept": "text/html"})
    assert r.status_code == 404 and "Gear not found" in r.text
    assert r.headers["content-type"].startswith("text/html")


async def test_gui_can_be_turned_off(_migrated_db):
    from app.main import create_app

    app = create_app(Settings(web_enabled=False, metrics_enabled=False))  # type: ignore[call-arg]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/login")).status_code == 404
        assert (await c.get("/health/live")).status_code == 200


# --- Pages with data --------------------------------------------------------------------


async def test_link_sync_and_browse(client, fake):
    await signup(client)
    await link_strava(client)
    r = await client.get("/integrations?msg=strava_linked")
    assert "Strava is linked" in r.text
    assert "Sync now" in r.text and "<td>Strava syncs</td>" in r.text  # the first sync, finished

    r = await client.get("/activities")
    assert r.status_code == 200
    assert "Evening ride" in r.text and "Run 1" in r.text
    assert "3 activities" in r.text

    r = await client.get("/activities?sport=Ride", headers={"HX-Request": "true"})
    assert "Evening ride" in r.text and "Run 1" not in r.text
    assert "<html" not in r.text  # a fragment

    r = await client.get("/activities?gear=g1")
    assert "Run 1" in r.text and "Evening ride" not in r.text

    with sync_session() as s:
        activity = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 2)).one()
    r = await client.get(f"/activities/{activity.id}")
    assert r.status_code == 200
    assert "<path d=" in r.text  # the route
    assert "https://www.strava.com/activities/2" in r.text
    assert "Trail shoes" in r.text

    r = await client.get("/gear")
    assert "Trail shoes" in r.text
    r = await client.get("/gear/g1")
    assert "Trail shoes" in r.text and "Run 1" in r.text

    for period in ("week", "month", "year"):
        r = await client.get(f"/totals?period={period}&metric=distance")
        assert r.status_code == 200
        assert '<svg class="chart"' in r.text
    r = await client.get("/totals?metric=time&span=all&sport=Ride", headers={"HX-Request": "1"})
    assert "Moving time per month, Ride only" in r.text


async def test_other_users_data_is_hidden(client, fake):
    await signup(client)
    await link_strava(client)
    with sync_session() as s:
        activity = s.exec(select(StravaActivity)).first()
    assert activity is not None
    async with await other_client(client._transport.app) as other:  # type: ignore[attr-defined]
        await signup(other, "other@example.com")
        assert (await other.get(f"/activities/{activity.id}")).status_code == 404
        assert (await other.get("/gear/g1")).status_code == 404
        r = await other.get("/activities")
        assert "0 activities" in r.text


async def test_a_sync_from_the_account_page_has_retries(app, client, fake, queue):
    import fakeredis
    from rq import Queue
    from rq.job import Job

    from app.worker import jobs
    from app.worker.queue import get_queue

    await signup(client)
    await link_strava(client)  # runs its backfill on the inline queue
    q = Queue("test-async", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client)})
    job_id = parse_qs(urlparse(r.headers["location"]).query)["job"][0]
    job = Job.fetch(job_id, connection=q.connection)
    assert job.retries_left == jobs.SYNC_RETRY.max
    assert job.retry_intervals == jobs.SYNC_RETRY.intervals


async def test_a_sync_waiting_for_its_retry_says_so(app, client, fake, queue, monkeypatch):
    import fakeredis
    from rq import Queue, SimpleWorker

    from app.services import strava
    from app.worker.queue import get_queue

    await signup(client)
    await link_strava(client)
    q = Queue("test-async", connection=fakeredis.FakeRedis(), is_async=True)
    app.dependency_overrides[get_queue] = lambda: q
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client)})
    job_id = parse_qs(urlparse(r.headers["location"]).query)["job"][0]

    def down(*args, **kwargs):
        raise RuntimeError("Strava is down")

    monkeypatch.setattr(strava, "sync_activities", down)
    SimpleWorker([q], connection=q.connection).work(burst=True)
    box = (await client.get(f"/integrations/jobs/{job_id}")).text
    assert ">scheduled<" in box
    assert "try again by itself" in box
    assert 'hx-trigger="every 30s"' in box  # still polled, but gently, while it waits


async def test_sync_from_the_account_page(client, fake):
    await signup(client)
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/integrations?msg=not_linked"

    await link_strava(client)
    # A full sync is the server's admins' only (hours of Strava's shared rate limit): the box
    # isn't offered, and asking anyway queues nothing.
    assert 'name="full"' not in (await client.get("/integrations")).text
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client), "full": "true"})
    assert r.headers["location"] == "/integrations?msg=sync_full_superusers"
    make_superuser()
    assert 'name="full"' in (await client.get("/integrations")).text
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client), "full": "true"})
    assert r.status_code == 303
    location = urlparse(r.headers["location"])
    query = parse_qs(location.query)
    assert query["msg"] == ["sync_queued"]
    job_id = query["job"][0]

    # The test queue runs jobs inline, so it's already done and the box stops polling.
    r = await client.get(f"/integrations/jobs/{job_id}")
    assert "finished" in r.text and "3 activities" in r.text
    assert "hx-trigger" not in r.text
    r = await client.get(f"/integrations?job={job_id}")
    assert "This sync" in r.text

    async with await other_client(client._transport.app) as other:  # type: ignore[attr-defined]
        await signup(other, "other@example.com")
        assert (await other.get(f"/integrations/jobs/{job_id}")).status_code == 404


async def test_unlink_from_the_account_page(client, fake):
    await signup(client)
    await link_strava(client)
    r = await client.post("/integrations/strava/unlink", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/integrations?msg=strava_unlinked"
    r = await client.get("/integrations")
    assert 'alt="Connect with Strava"' in r.text  # Strava's own button
    assert "Evening ride" not in (await client.get("/activities")).text  # deleted with it


async def test_callback_returns_to_the_gui_with_a_message(client, fake):
    await signup(client)
    await client.get("/integrations/strava/connect")  # sets the return cookie
    r = await client.get("/api/v1/strava/callback", params={"state": "bogus", "code": "x"})
    assert r.headers["location"] == "/integrations?msg=strava_expired"
    assert "after_connect" not in str(client.cookies)

    await client.get("/integrations/strava/connect")
    r = await client.get("/api/v1/strava/callback", params={"state": "x", "error": "access_denied"})
    assert r.headers["location"] == "/integrations?msg=strava_denied"
    assert "declined" in (await client.get(r.headers["location"])).text


async def test_callback_ignores_a_return_cookie_for_another_site(client, fake):
    client.cookies.set("terminator_after_connect", "//evil.example")
    r = await client.get("/api/v1/strava/callback", params={"state": "bogus", "code": "x"})
    assert r.status_code == 400
    assert r.headers["content-type"] == "application/json"


async def test_messages_are_codes_not_text(client):
    r = await client.get("/login?msg=<script>alert(1)</script>")
    assert "alert(1)" not in r.text


# --- Settings -------------------------------------------------------------------------


async def test_profile_and_password(client):
    await signup(client)
    r = await client.post("/settings/profile", data={"full_name": " Ada ", "csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=profile_saved"
    assert 'value="Ada"' in (await client.get("/settings")).text

    data = {"current": "wrong-password", "new": "new-password-1", "confirm": "new-password-1"}
    r = await client.post("/settings/password", data={**data, "csrf": csrf(client)})
    assert r.status_code == 400 and "current password is wrong" in r.text
    data["current"] = PASSWORD
    r = await client.post("/settings/password", data={**data, "confirm": "x", "csrf": csrf(client)})
    assert r.status_code == 400 and "don&#39;t match" in r.text
    r = await client.post("/settings/password", data={**data, "csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=password_changed"

    r = await client.post(
        "/api/v1/auth/login", data={"username": "runner@example.com", "password": "new-password-1"}
    )
    assert r.status_code == 200


async def test_settings_show_build_info_and_a_bug_link(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "build_sha", "abc1234")
    await signup(client)
    r = await client.get("/settings")
    assert "abc1234" in r.text
    from app.core.version import get_version

    assert (
        "https://github.com/jzucker2/terminator/issues/new?template=bug_report.yml"
        f"&amp;version={get_version()}&amp;commit=abc1234"
    ) in r.text
    assert "Create key" not in r.text  # superusers only


async def test_superusers_manage_api_keys(client):
    await signup(client)
    data = {"name": "prometheus", "scopes": "metrics"}
    r = await client.post("/settings/api-keys", data={**data, "csrf": csrf(client)})
    assert r.status_code == 403

    make_superuser()
    r = await client.post("/settings/api-keys", data={**data, "csrf": csrf(client)})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    with sync_session() as s:
        row = s.exec(select(ApiKey)).one()
    assert f'value="tk_{row.prefix}_' in r.text  # shown once
    r = await client.get("/settings")
    assert row.prefix in r.text and "tk_" + row.prefix + "_" not in r.text

    r = await client.post("/settings/api-keys", data={"name": "x", "csrf": csrf(client)})
    assert r.status_code == 400 and "at least one scope" in r.text
    r = await client.post("/settings/api-keys", data={**data, "days": "0", "csrf": csrf(client)})
    assert r.status_code == 400 and "1 or more" in r.text

    r = await client.post(f"/settings/api-keys/{row.id}/revoke", data={"csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=key_revoked"
    with sync_session() as s:
        assert s.exec(select(ApiKey)).one().revoked_at is not None


# --- Charts -------------------------------------------------------------------------------


def test_decode_polyline():
    points = charts.decode_polyline(POLYLINE)
    assert points == [(38.5, -120.2), (40.7, -120.95), (43.252, -126.453)]
    assert charts.decode_polyline(POLYLINE[:-2]) == points[:2]  # truncated: keep what decoded


def test_route_shape_keeps_proportions():
    shape = charts.route_shape(POLYLINE, size=100, pad=0)
    assert shape is not None
    assert max(shape.width, shape.height) == pytest.approx(100)
    assert shape.path.startswith("M")
    assert charts.route_shape(None) is None and charts.route_shape("") is None


def test_fill_periods():
    values = {date(2026, 1, 1): 3.0, date(2026, 3, 1): 5.0}
    points = charts.fill_periods(values, "month", date(2025, 12, 15), date(2026, 3, 9))
    assert points == [
        (date(2025, 12, 1), 0.0),
        (date(2026, 1, 1), 3.0),
        (date(2026, 2, 1), 0.0),
        (date(2026, 3, 1), 5.0),
    ]
    weeks = charts.fill_periods({}, "week", date(2026, 12, 2), date(2026, 12, 14))
    assert [d for d, _ in weeks] == [date(2026, 11, 30), date(2026, 12, 7), date(2026, 12, 14)]
    years = charts.fill_periods({}, "year", date(2024, 5, 1), date(2026, 1, 1))
    assert [d.year for d, _ in years] == [2024, 2025, 2026]


def test_bar_chart():
    points = [(date(2026, m, 1), float(m)) for m in range(1, 4)]
    chart = charts.bar_chart(points, "month", lambda v: f"{v:.0f}")
    assert chart is not None
    assert chart.bars[2].height > chart.bars[0].height
    assert chart.bars[2].y == pytest.approx(8)  # the tallest reaches the top of the scale
    assert chart.max_label == "3"
    assert chart.bars[0].title == "Jan 2026: 1"
    assert charts.bar_chart([], "month", str) is None
    flat = charts.bar_chart([(date(2026, 1, 1), 0.0)], "month", str)
    assert flat is not None and flat.bars[0].height == 0


def test_formatting():
    assert charts.distance(12345.6) == "12.35 km"
    assert charts.duration(3723) == "1:02:03"
    assert charts.duration(59.6) == "1:00"
    assert charts.pace_or_speed("Run", 10000, 3000) == "5:00 /km"
    assert charts.pace_or_speed("Ride", 36000, 3600) == "36.0 km/h"
    assert charts.pace_or_speed("Run", 0, 100) == charts.DASH


def test_imperial_formatting():
    mile = charts.METRES_PER_MILE
    assert charts.distance(10 * mile, units="imperial") == "10.00 mi"
    assert charts.distance(1500 * mile, 0, "imperial") == "1,500 mi"
    assert charts.elevation(100, "imperial") == "328 ft"
    assert charts.elevation(100) == "100 m"
    assert charts.pace_or_speed("Run", 3 * mile, 1800, "imperial") == "10:00 /mi"
    assert charts.pace_or_speed("Ride", 20 * mile, 3600, "imperial") == "20.0 mph"


async def test_units_are_a_display_preference(client):
    await signup(client)
    with sync_session() as s:
        user = s.exec(select(User)).one()
        s.add(
            StravaActivity(
                user_id=user.id,
                strava_id=1,
                name="Long run",
                sport_type="Run",
                start_date=datetime.now(UTC),
                distance_m=16093.44,  # 10 miles
                moving_time_s=6000,
                total_elevation_gain_m=100,
                raw={},
            )
        )
        s.commit()
    page = (await client.get("/activities")).text
    assert "16.09 km" in page and "6:13 /km" in page and "100 m" in page

    r = await client.post("/settings/preferences", data={"units": "imperial", "csrf": csrf(client)})
    assert r.headers["location"] == "/settings?msg=preferences_saved#preferences"
    settings = (await client.get("/settings")).text
    assert 'value="imperial" checked' in settings and 'value="monday" checked' in settings
    page = (await client.get("/activities")).text
    assert "10.00 mi" in page and "10:00 /mi" in page and "328 ft" in page
    assert "10.0 mi" in (await client.get("/")).text  # the week's totals
    r = await client.get("/api/v1/strava/activities", headers=await _api_headers(client))
    assert r.json()["items"][0]["distance_m"] == 16093.44  # the API stays SI


async def test_preferences_api(client):
    await signup(client)
    headers = await _api_headers(client)
    me = (await client.get("/api/v1/users/me", headers=headers)).json()
    assert (me["week_start"], me["units"]) == ("monday", "metric")
    r = await client.patch(
        "/api/v1/users/me/preferences", headers=headers, json={"units": "imperial"}
    )
    assert r.status_code == 200 and (r.json()["week_start"], r.json()["units"]) == (
        "monday",
        "imperial",
    )
    r = await client.patch(
        "/api/v1/users/me/preferences", headers=headers, json={"units": "furlongs"}
    )
    assert r.status_code == 422


async def _api_headers(client) -> dict[str, str]:
    r = await client.post(
        "/api/v1/auth/login", data={"username": "runner@example.com", "password": PASSWORD}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_secure_cookies_are_opt_in(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "secure_cookies", True)
    r = await client.get("/register")  # no cookies yet, so it sets the CSRF cookie
    cookie = next(v for k, v in r.headers.multi_items() if v.startswith(CSRF_COOKIE + "="))
    assert "Secure" in cookie


def test_bar_labels_are_about_70px_apart():
    points = [(date(2020, 1, 1) + timedelta(weeks=i), 1.0) for i in range(104)]
    for width in (10.0, 18.0, 36.0):
        chart = charts.bar_chart(points, "week", str, bar_width=width)
        assert chart is not None
        xs = [b.x for b in chart.bars if b.show_label]
        gaps = {round(b - a, 1) for a, b in pairwise(xs)}
        assert len(gaps) == 1
        assert 70 <= gaps.pop() < 70 + width * 1.25 + 0.1
    wide = charts.bar_chart(points[:3], "year", str, bar_width=80.0)
    assert wide is not None and all(b.show_label for b in wide.bars)


async def test_return_cookie_is_cleared_with_the_secure_flag(client, monkeypatch, fake):
    await signup(client)  # first: httpx won't send Secure cookies over http
    monkeypatch.setattr(get_settings(), "secure_cookies", True)
    r = await client.get("/integrations/strava/connect")
    set_cookie = next(v for k, v in r.headers.multi_items() if "terminator_after_connect=" in v)
    assert "Secure" in set_cookie
    client.cookies.set("terminator_after_connect", "/integrations")  # httpx drops Secure on http
    r = await client.get("/api/v1/strava/callback", params={"state": "bogus", "code": "x"})
    cleared = next(v for k, v in r.headers.multi_items() if "terminator_after_connect=" in v)
    assert "Secure" in cleared and "Max-Age=0" in cleared


# --- Home -----------------------------------------------------------------------------------


def _week_of(strava_id: int) -> date:
    with sync_session() as s:
        row = s.exec(select(StravaActivity).where(StravaActivity.strava_id == strava_id)).one()
    assert row.start_date is not None
    return charts.period_start(row.start_date.date(), "week")  # tests run in UTC


async def test_home_is_the_main_page(client, fake):
    await signup(client)
    r = await client.get("/")
    assert r.status_code == 200 and 'href="/" aria-current="page">Home' in r.text
    await client.post("/logout", data={"csrf": csrf(client)})
    await client.get("/login")
    r = await client.post(
        "/login", data={"email": "runner@example.com", "password": PASSWORD, "csrf": csrf(client)}
    )
    assert r.headers["location"] == "/"


async def test_home_shows_a_weeks_totals_by_sport(client, fake):
    await signup(client)
    await link_strava(client)
    week = _week_of(3)  # the ride
    r = await client.get(f"/?week={(week + timedelta(days=3)).isoformat()}")  # any day works
    assert r.status_code == 200
    assert "Ride" in r.text and "Evening ride" in r.text
    assert "Run 1" not in r.text  # 40 days ago: another week
    link = f"sport=Ride&after={week.isoformat()}&before={(week + timedelta(days=6)).isoformat()}"
    assert link in r.text.replace("&amp;", "&")

    r = await client.get(f"/?week={_week_of(1).isoformat()}", headers={"HX-Request": "true"})
    assert "Run 1" in r.text and "<html" not in r.text  # paged in place
    assert f'hx-get="/?week={(_week_of(1) - timedelta(weeks=1)).isoformat()}"' in r.text


async def test_home_never_shows_future_weeks(client, clock):
    clock(datetime(2026, 12, 9, 12, tzinfo=UTC))  # a Wednesday
    await signup(client)
    this_week = date(2026, 12, 7)
    for week in ("2999-01-01", "not-a-date", None):
        r = await client.get("/" + (f"?week={week}" if week else ""))
        assert r.status_code == 200
        assert "This week" in r.text and "No activities this week" in r.text
        assert f"/?week={(this_week + timedelta(weeks=1)).isoformat()}" not in r.text


def test_sport_label():
    assert charts.sport_label("WeightTraining") == "Weight Training"
    assert charts.sport_label("Run") == "Run"
    assert charts.sport_label("EBikeRide") == "E Bike Ride"
    assert charts.sport_label(None) == "Other"


async def test_favicon(client):
    r = await client.get("/static/favicon.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    r = await client.get("/favicon.ico")
    assert r.status_code == 301 and r.headers["location"] == "/static/favicon.svg"
    assert 'rel="icon" href="/static/favicon.svg' in (await client.get("/login")).text


def _add_activity(strava_id: int, when: str, sport: str, minutes: int) -> None:
    from datetime import datetime

    with sync_session() as s:
        user = s.exec(select(User)).one()
        s.add(
            StravaActivity(
                user_id=user.id,
                strava_id=strava_id,
                name=f"{sport} {strava_id}",
                sport_type=sport,
                start_date=datetime.fromisoformat(when),
                moving_time_s=minutes * 60,
                raw={},
            )
        )
        s.commit()


async def test_week_start_is_a_preference(client):
    await signup(client)
    _add_activity(1, "2026-11-29T12:00:00+00:00", "Yoga", 30)  # a Sunday
    _add_activity(2, "2026-11-30T12:00:00+00:00", "Workout", 45)  # the Monday after
    _add_activity(3, "2026-12-06T12:00:00+00:00", "Yoga", 20)  # the next Sunday

    # Monday (the default): Mon 30 Nov to Sun 6 Dec has the workout and the second yoga.
    r = await client.get("/?week=2026-12-02")
    assert "Mon 30 Nov" in r.text and "Sun 6 Dec" in r.text
    assert "Workout 2" in r.text and "Yoga 3" in r.text and "Yoga 1" not in r.text
    assert "1:05:00" in r.text  # 45 + 20 minutes

    r = await client.post(
        "/settings/preferences", data={"week_start": "sunday", "csrf": csrf(client)}
    )
    assert r.headers["location"] == "/settings?msg=preferences_saved#preferences"
    assert 'value="sunday" checked' in (await client.get("/settings")).text

    # Sunday: Sun 29 Nov to Sat 5 Dec has the first yoga and the workout.
    r = await client.get("/?week=2026-12-02")
    assert "Sun 29 Nov" in r.text and "Sat 5 Dec" in r.text
    assert "Yoga 1" in r.text and "Workout 2" in r.text and "Yoga 3" not in r.text
    assert "1:15:00" in r.text  # 30 + 45 minutes
    assert 'hx-get="/?week=2026-11-22"' in r.text  # the previous Sunday

    r = await client.post(
        "/settings/preferences",
        data={"week_start": "friday", "csrf": csrf(client)},
        headers={"accept": "text/html"},
    )
    assert r.status_code == 400 and "<html" in r.text  # the GUI's error page


def test_period_start_with_a_week_start():
    sunday, monday = date(2026, 11, 29), date(2026, 11, 30)
    assert charts.period_start(sunday, "week") == date(2026, 11, 23)
    assert charts.period_start(sunday, "week", 6) == sunday
    assert charts.period_start(monday, "week", 6) == sunday
    assert charts.period_start(date(2026, 12, 5), "week", 6) == sunday  # Saturday


async def test_totals_page_weeks_follow_the_preference(client):
    await signup(client)
    _add_activity(1, "2026-11-29T12:00:00+00:00", "Yoga", 30)  # a Sunday
    r = await client.get("/totals?period=week&span=all")
    assert "Week of 2026-11-23" in r.text
    await client.post("/settings/preferences", data={"week_start": "sunday", "csrf": csrf(client)})
    r = await client.get("/totals?period=week&span=all")
    assert "Week of 2026-11-29" in r.text and "Week of 2026-11-23" not in r.text
    assert "29 Nov 2026" in r.text  # the chart's bar labels start on Sunday too


def test_fill_periods_with_sunday_weeks():
    weeks = charts.fill_periods({}, "week", date(2026, 12, 2), date(2026, 12, 14), 6)
    assert [d for d, _ in weeks] == [date(2026, 11, 29), date(2026, 12, 6), date(2026, 12, 13)]


async def test_welcome_card_pages_with_the_week(client):
    await signup(client)
    welcome = "Link your Strava account</a> to sync"
    assert welcome in (await client.get("/")).text
    r = await client.get("/?week=2026-01-05", headers={"HX-Request": "true"})
    assert welcome not in r.text  # an earlier week
    r = await client.get("/", headers={"HX-Request": "true"})
    assert welcome in r.text  # back to this week, in place


@pytest.mark.parametrize(
    "evil",
    [
        "https://evil.example",
        "//evil.example",
        "/\\evil.example",
        "/\t\\evil.example",
        "/\r\n\\evil.example",
        "/\n/evil.example",
        "\\\\evil.example",
        "/x\\..\\\\evil.example",
        " /evil",
        "javascript:alert(1)",
        "/\x7f/evil.example",
    ],
)
def test_safe_path_refuses_other_sites(evil):
    from app.core.urls import safe_path

    assert safe_path(evil, "/home") == "/home"


@pytest.mark.parametrize(
    "ok", ["/", "/activities?sport=Run&page=2", "/activities/abc", "/%5Cnot-a-backslash"]
)
def test_safe_path_keeps_our_paths(ok):
    from app.core.urls import safe_path

    assert safe_path(ok) == ok


async def test_rename_return_path_with_control_characters(client, fake):
    await signup(client)
    await link_strava(client)
    with sync_session() as s:
        activity = s.exec(select(StravaActivity)).first()
    assert activity is not None
    for evil in ("/\t\\evil.example", "/\r\n\\evil.example"):
        r = await client.post(
            f"/activities/{activity.id}/rename",
            data={"name": "X", "where": "local", "next": evil, "csrf": csrf(client)},
        )
        assert r.headers["location"] == f"/activities/{activity.id}?msg=renamed_here"
        r = await client.get(f"/activities/{activity.id}/rename", params={"next": evil})
        assert "evil.example" not in r.text
    client.cookies.set("terminator_after_connect", "/\t\\evil.example")
    r = await client.get("/api/v1/strava/callback", params={"state": "bogus", "code": "x"})
    assert r.status_code == 400  # ignored: answered as JSON, no redirect


async def test_risky_buttons_ask_first(client):
    """Log out, log out everywhere and revoking a key carry data-confirm, which app.js turns
    into an "Are you sure?" dialog (without JavaScript they just submit)."""
    from tests.test_admin import _make_superuser

    await signup(client)
    _make_superuser("runner@example.com")
    r = await client.post(
        "/settings/api-keys", data={"name": "grafana", "scopes": "metrics", "csrf": csrf(client)}
    )
    assert r.status_code == 200  # the new key, shown once
    page = (await client.get("/settings")).text
    assert 'id="confirm"' in page
    assert 'data-confirm="Log out?"' in page
    assert 'data-confirm="Log out everywhere?"' in page
    assert 'data-confirm="Revoke “grafana”?"' in page


def test_clock_formatting():
    evening = datetime(2026, 12, 7, 18, 14)
    assert charts.when(evening) == "2026-12-07 18:14"
    assert charts.when(evening, "12h") == "2026-12-07 6:14 PM"
    assert charts.when(datetime(2026, 12, 7, 0, 5), "12h") == "2026-12-07 12:05 AM"
    assert charts.when(datetime(2026, 12, 7, 12, 0), "12h") == "2026-12-07 12:00 PM"


async def test_clock_is_a_display_preference(client):
    await signup(client)
    _add_activity(1, "2026-11-30T18:14:00+00:00", "Workout", 45)
    with sync_session() as s:  # the local start time the activity pages show
        a = s.exec(select(StravaActivity)).one()
        a.start_date_local = datetime(2026, 11, 30, 18, 14)
        s.add(a)
        s.commit()
    assert "2026-11-30 18:14" in (await client.get("/activities")).text  # 24-hour by default
    await client.post("/settings/preferences", data={"time_format": "12h", "csrf": csrf(client)})
    assert 'value="12h" checked' in (await client.get("/settings")).text
    page = (await client.get("/activities")).text
    assert "2026-11-30 6:14 PM" in page and "18:14" not in page
    me = (await client.get("/api/v1/users/me", headers=await _api_headers(client))).json()
    assert me["time_format"] == "12h"


async def test_admin_link_stands_out_for_superusers(client):
    from tests.test_admin import _make_superuser

    await signup(client)
    assert "admin-link" not in (await client.get("/")).text
    _make_superuser("runner@example.com")
    assert 'class="admin-link"' in (await client.get("/")).text


async def test_profile_menu(client):
    """Integrations, Settings, Admin and Log out sit in the menu behind the avatar at the top
    right, not among the pages."""
    from tests.test_admin import _make_superuser

    await signup(client)
    page = (await client.get("/")).text
    nav = page.split("<nav>")[1].split("</nav>")[0]
    menu = page.split('<details class="profile">')[1].split("</details>")[0]
    for href in ('href="/integrations"', 'href="/settings"', 'action="/logout"'):
        assert href not in nav and href in menu
    # In this order, and not in the bar.
    order = [
        "/integrations",
        "/rotation",
        "/gear",
        "/workouts",
        "/exercises",
        "/injuries",
        "/settings",
    ]
    assert [menu.index(f'href="{h}"') for h in order] == sorted(
        menu.index(f'href="{h}"') for h in order
    )
    for href in order:
        assert f'href="{href}"' not in nav
    assert 'class="avatar current"' in (await client.get("/gear")).text
    assert 'href="/admin"' not in menu
    assert '<span aria-hidden="true">R</span>' in menu  # the email's first letter, no name
    assert "runner@example.com" in menu
    assert 'class="avatar current"' not in page  # Home is a page in the bar
    assert 'class="avatar current"' in (await client.get("/settings")).text
    _make_superuser("runner@example.com")
    menu = (await client.get("/admin")).text.split('<details class="profile">')[1]
    assert 'href="/admin" class="admin-link" aria-current="page"' in menu


def test_initials():
    def user(name: str | None, email: str = "runner@example.com") -> User:
        return User(email=email, full_name=name, hashed_password="x")

    assert routes._initials(user(None)) == "R"
    assert routes._initials(user("  ")) == "R"
    assert routes._initials(user("ada")) == "A"
    assert routes._initials(user("Ada Byron Lovelace")) == "AL"


async def test_account_moved_to_integrations(client):
    """Integrations was Account: the old address (where a browser that went to Strava from the
    old page comes back) goes there, keeping its query."""
    await signup(client)
    r = await client.get("/account?msg=strava_linked")
    assert r.status_code == 303 and r.headers["location"] == "/integrations?msg=strava_linked"
    r = await client.get("/account")
    assert r.headers["location"] == "/integrations"
    page = (await client.get("/integrations")).text
    assert "<h1>Integrations" in page and '<section class="card" id="strava">' in page


async def test_settings_links_the_api_docs_and_github(client):
    await signup(client)
    r = await client.get("/settings")
    assert 'href="/docs"' in r.text and 'href="/redoc"' in r.text
    assert 'href="/api/v1/openapi.json"' in r.text
    assert 'class="github-link"' in r.text and 'aria-label="Source code on GitHub"' in r.text
    assert ">Source code<" not in r.text
    for path in ("/docs", "/redoc", "/api/v1/openapi.json"):
        assert (await client.get(path)).status_code == 200


async def test_every_page_links_the_docs_site(client, monkeypatch):
    docs = "https://jzucker2.github.io/terminator/"
    assert f'href="{docs}"' in (await client.get("/login")).text  # logged out too
    await signup(client)
    r = await client.get("/settings")
    assert r.text.count(f'href="{docs}"') == 2  # the footer, and About's "Documentation"
    assert f'href="{docs}webhooks/#checking-the-signature"' in r.text
    monkeypatch.setattr(get_settings(), "docs_url", "https://docs.example.com/fork")
    r = await client.get("/settings")
    assert 'href="https://docs.example.com/fork/webhooks/#checking-the-signature"' in r.text


def _heading_anchors(markdown: str) -> set[str]:
    """GitHub-style anchors for a page's headings, as the docs build makes them
    (myst_heading_anchors): lower case, punctuation dropped, spaces as dashes."""
    anchors = set()
    for line in markdown.splitlines():
        if match := re.match(r"#{1,4} (.+)", line):
            text = re.sub(r"[^\w\- ]", "", match.group(1).strip().lower())
            anchors.add(text.replace(" ", "-"))
    return anchors


def test_the_docs_pages_templates_link_to_exist():
    """Every docs_url("page", "anchor") in a template names a page in docs/ and a heading on it,
    so a renamed page or heading fails here rather than in someone's browser."""
    root = Path(__file__).resolve().parent.parent
    calls = []
    for template in (root / "app" / "web" / "templates").rglob("*"):
        if template.is_file():
            calls += re.findall(
                r"docs_url\(\s*'([^']*)'(?:\s*,\s*'([^']*)')?\s*\)", template.read_text()
            )
    assert ("webhooks", "checking-the-signature") in calls
    generated = (root / "docs" / "_ext" / "generate.py").read_text()
    for page, anchor in calls:
        if page.startswith("reference/"):  # written at build time by docs/_ext/generate.py
            assert f'"{page.removeprefix("reference/")}.md"' in generated, page
            assert not anchor, f"{page}: its headings aren't checked here"
            continue
        md = root / "docs" / f"{page}.md"
        if not md.exists():
            md = root / "docs" / page / "index.md"
        assert md.exists(), page
        if anchor:
            assert anchor in _heading_anchors(md.read_text()), f"{page}#{anchor}"


def test_stacked_bar_chart_segments():
    chart = charts.stacked_bar_chart(
        [(date(2026, 1, 1), [60.0, 0.0, 40.0]), (date(2026, 2, 1), [0.0, 0.0, 0.0])],
        ["Run", "Workout", charts.OTHER],
        "month",
        lambda v: f"{v:.0f} min",
    )
    assert chart is not None and chart.max_label == "100 min"
    full, empty = chart.bars
    assert empty.segments == [] and empty.title == "Feb 2026: 0 min"
    assert full.title == "Jan 2026: 100 min"
    bottom, top = full.segments  # Workout is 0, so it has no segment
    assert (bottom.css, top.css) == ("s1", "s-other")
    assert (bottom.title, top.title) == ("Jan 2026, Run: 60 min", "Jan 2026, Other: 40 min")
    assert "Q" not in bottom.path and "Q" in top.path  # only the top of a bar is rounded
    # The bottom segment stops GAP short of the one above it.
    scale = (chart.baseline - 8) / 100
    bottom_top = float(bottom.path.split("V")[1].split("H")[0])
    assert bottom_top == pytest.approx(chart.baseline - (60 * scale - charts.GAP), abs=0.1)
    assert charts.stacked_bar_chart([], ["Run"], "month", str) is None


async def test_totals_split_by_sport(client):
    await signup(client)
    # By all-time count: Run 4, Workout 3, Ride 2, then one each; "unknown" is always Other.
    sports = ["Run"] * 4 + ["Workout"] * 3 + ["Ride"] * 2 + ["Yoga", "Hike", "Swim", "Walk", ""]
    for n, sport in enumerate(sports, 1):
        _add_activity(n, f"2026-0{1 + n % 3}-10T12:00:00+00:00", sport, 10 * n)
    r = await client.get("/totals?period=month&metric=time&span=all")
    assert r.status_code == 200
    assert "Moving time per month, by sport" in r.text
    legend = r.text.split('<ul class="legend"')[1].split("</ul>")[0]
    items = re.findall(
        r'<li><span class="swatch ([\w-]+)".*?#([\w-]+)"/></svg>([^<]+)</li>', legend
    )
    names = [name for _, _, name in items]
    assert names == ["Run", "Workout", "Ride", "Hike", "Swim", "Other"]  # ties by name
    # Each with its colour and its sport's icon ("Other" mixes sports: the generic one).
    assert items[0] == ("s1", "run", "Run")
    assert [icon for _, icon, _ in items] == ["run", "workout", "ride", "hike", "swim", "activity"]
    assert 'class="s-other"' in r.text and "<title>Feb 2026, Run: " in r.text
    assert "Moving time by sport, as a table" in r.text
    # A sport keeps its colour whatever the metric.
    r = await client.get("/totals?period=year&metric=count&span=all")
    swatch = r'<span class="swatch s1" aria-hidden="true"></span>'
    assert re.search(swatch + r'<svg[^>]*><use [^>]*#run"/></svg>Run', r.text)
    # One sport: plain bars, no legend.
    r = await client.get("/totals?period=month&metric=time&span=all&sport=Yoga")
    assert "Yoga only" in r.text and 'class="legend"' not in r.text and "<rect" in r.text


async def test_page_banner_can_go_away(client):
    """The ?msg= banner: green is a status, red an alert; both get a close button that app.js
    shows (hidden without JavaScript, where the banner simply stays)."""
    await signup(client)
    page = (await client.get("/activities?msg=columns_saved")).text
    assert '<p class="flash ok page-flash" role="status"><span>Columns saved.</span>' in page
    assert '<button type="button" class="flash-close" aria-label="Dismiss" hidden>' in page
    assert (
        'class="flash error page-flash" role="alert"'
        in (await client.get("/activities?msg=strava_denied")).text
    )


async def test_static_urls_carry_a_content_hash(client, tmp_path, monkeypatch):
    """Scripts and styles are addressed by their contents, so a changed file is fetched again
    even within a version (browsers may otherwise keep using a cached copy)."""
    import hashlib

    from app.web import routes

    page = (await client.get("/login")).text
    for name in ("app.js", "app.css", "htmx.min.js", "manifest.webmanifest"):
        digest = hashlib.sha256((routes.STATIC_DIR / name).read_bytes()).hexdigest()[:10]
        assert f'/static/{name}?v={digest}"' in page

    monkeypatch.setattr(routes, "STATIC_DIR", tmp_path)
    (tmp_path / "x.js").write_text("one")
    first = routes.static_url("x.js")
    (tmp_path / "x.js").write_text("two, longer")  # a new mtime and contents
    assert routes.static_url("x.js") != first
    assert routes.static_url("missing.js") == "/static/missing.js"


@pytest.mark.parametrize(
    ("path", "page"),
    [
        ("/activities", "web-gui/"),
        ("/totals", "api/#totals"),
        ("/gear", "api/#gear"),
        ("/rotation", "api/#workout-rotation"),
        ("/exercises", "exercises/"),
        ("/workouts", "workouts/"),
        ("/injuries", "injuries/"),
        ("/integrations", "web-gui/#integrations"),
        ("/settings", "web-gui/"),
    ],
)
async def test_pages_link_their_docs(client, path, page):
    """A small Docs link beside the title, to the page's own docs."""
    await signup(client)
    text = (await client.get(path)).text
    title = text.split("<h1>")[1].split("</h1>")[0]
    assert re.search(r'<a class="docs-link" href="[^"]*/' + re.escape(page) + '"', title), title


DISABLED_CLEAR = 'aria-disabled="true" title="No filters are set">'


@pytest.mark.parametrize(
    ("path", "filtered", "label"),
    [
        ("/activities", "/activities?sport=Run", "Clear filters"),
        ("/totals", "/totals?period=week", "Reset"),
    ],
)
async def test_clear_filters_greys_out_until_a_filter_is_set(client, path, filtered, label):
    await signup(client)
    page = (await client.get(path)).text
    assert f"{DISABLED_CLEAR}{label}</span>" in page
    page = (await client.get(filtered)).text
    assert f'<a class="button small secondary" href="{path}">{label}</a>' in page
    assert DISABLED_CLEAR not in page


@pytest.mark.parametrize(
    ("path", "filtered", "label"),
    [
        ("/activities", "/activities?sport=Run", "Clear filters"),
        ("/totals", "/totals?sport=Run", "Reset"),
    ],
)
async def test_clear_filters_follows_in_place_updates(client, path, filtered, label):
    """htmx swaps the results; the button comes along, out of band, to follow the filters."""
    await signup(client)
    headers = {"HX-Request": "true"}
    part = (await client.get(filtered, headers=headers)).text
    assert '<span id="clear-filters" class="clear-filters" hx-swap-oob="true">' in part
    assert f'href="{path}">{label}</a>' in part
    part = (await client.get(path, headers=headers)).text
    assert f"{DISABLED_CLEAR}{label}</span>" in part
    assert "<html" not in part  # still a fragment


async def test_every_page_in_the_menu_marks_it(client):
    """The initials are ringed on each page behind them, so a new one isn't forgotten."""
    await signup(client)
    menu = (await client.get("/")).text.split('class="profile-head"', 1)[1].split("</details>")[0]
    links = re.findall(r'<a href="(/[a-z]+)"', menu)
    assert len(links) >= 9
    for link in links:
        page = (await client.get(link)).text
        assert 'class="avatar current"' in page, link
