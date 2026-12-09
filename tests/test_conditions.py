"""Follow-ups for new activities: weather (NWS) and air quality (AirNow) at the start of outdoor
activities, for users who turned it on. NWS and AirNow are never called: their clients get an
httpx.MockTransport that answers like they do."""

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import fakeredis
import httpx
import pytest
from pydantic import SecretStr
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import ActivityAirQuality, ActivityWeather, User
from app.services import airnow, conditions, nws, strava
from app.web import charts
from app.worker import followups
from tests.fakes import FakeStrava, make_activity
from tests.test_activities import _add, _user_id
from tests.test_web import _api_headers, csrf, link_strava, signup

NOW = datetime(2026, 12, 7, 18, tzinfo=UTC)
START = NOW - timedelta(hours=1)
WHERE = {"start_lat": 40.7812, "start_lng": -73.9665}


def _obs(at: datetime, temp_f: float, wind_kmh: float, text: str = "Clear") -> dict[str, Any]:
    return {
        "properties": {
            "timestamp": at.isoformat(),
            "textDescription": text,
            "temperature": {"unitCode": "wmoUnit:degF", "value": temp_f},
            "dewpoint": {"unitCode": "wmoUnit:degC", "value": 2.0},
            "relativeHumidity": {"unitCode": "wmoUnit:percent", "value": 61.5},
            "windSpeed": {"unitCode": "wmoUnit:km_h-1", "value": wind_kmh},
            "windGust": {"unitCode": "wmoUnit:km_h-1", "value": None},
            "windDirection": {"unitCode": "wmoUnit:degree_(angle)", "value": 315},
        }
    }


def _aq(aqi: int, name: str = "Good", number: int = 1, pollutant: str = "O3") -> dict[str, Any]:
    return {
        "DateObserved": "2026-12-07 ",
        "HourObserved": 12,
        "LocalTimeZone": "EST",
        "ReportingArea": "New York City",
        "StateCode": "NY",
        "ParameterName": pollutant,
        "AQI": aqi,
        "Category": {"Number": number, "Name": name},
    }


class FakeSources:
    """Answers NWS and AirNow requests from canned data, and records them."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.point_status = 200
        self.stations = [("KNYC", "New York City, Central Park"), ("KJFK", "JFK Airport")]
        # Station id -> status, or observations.
        self.observations: dict[str, int | list[dict[str, Any]]] = {
            "KNYC": [_obs(START - timedelta(minutes=40), 50, 18), _obs(START, 41, 18)],
        }
        self.air: list[dict[str, Any]] = [_aq(31), _aq(57, "Moderate", 2, "PM2.5"), _aq(-1)]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.startswith("/points/"):
            if self.point_status != 200:
                return httpx.Response(self.point_status, json={})
            props = {"observationStations": "https://api.weather.gov/gridpoints/OKX/33,37/stations"}
            return httpx.Response(200, json={"properties": props})
        if path.endswith("/stations") and path.startswith("/gridpoints/"):
            features = [
                {"properties": {"stationIdentifier": s, "name": n}} for s, n in self.stations
            ]
            return httpx.Response(200, json={"features": features})
        if path.startswith("/stations/"):
            found = self.observations.get(path.split("/")[2], 404)
            if isinstance(found, int):
                return httpx.Response(found, json={})
            return httpx.Response(200, json={"features": found})
        if path.startswith("/aq/observation/latLong/"):
            return httpx.Response(200, json=self.air)
        return httpx.Response(404, json={})

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def client(self, base_url: str) -> Callable[[], httpx.Client]:
        return lambda: httpx.Client(base_url=base_url, transport=httpx.MockTransport(self))


@pytest.fixture
def redis():
    return fakeredis.FakeRedis()


@pytest.fixture
def sources(monkeypatch, queue, redis, clock) -> FakeSources:
    """Both sources set up and faked, the clock at NOW, and follow-up jobs on the test queue."""
    clock(NOW)
    fake = FakeSources()
    settings = get_settings()
    monkeypatch.setattr(settings, "nws_user_agent", "terminator-tests (ops@example.test)")
    monkeypatch.setattr(settings, "airnow_api_key", SecretStr("airnow-test-key"))
    monkeypatch.setattr(nws, "new_client", fake.client(nws.BASE_URL))
    monkeypatch.setattr(airnow, "new_client", fake.client(airnow.BASE_URL))
    monkeypatch.setattr(conditions, "get_redis", lambda: redis)
    monkeypatch.setattr(followups, "get_queue", lambda: queue)
    return fake


def _opt_in(on: bool = True, email: str = "runner@example.com") -> None:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == email)).one()
        user.look_up_conditions = on
        s.add(user)
        s.commit()


def _rows(table: Any) -> list[Any]:
    with sync_session() as s:
        return list(s.exec(select(table)).all())


# --- NWS ------------------------------------------------------------------------------


def test_weather_is_the_nearest_observation_in_si_units(sources, redis):
    with nws.new_client() as client:
        found = nws.weather_at(client, redis, 40.7812, -73.9665, START)
    assert (found.station_id, found.station_name) == ("KNYC", "New York City, Central Park")
    assert found.observed_at == START
    assert found.temperature_c == pytest.approx(5.0)  # 41 °F
    assert found.wind_speed_mps == pytest.approx(5.0)  # 18 km/h
    assert (found.dewpoint_c, found.relative_humidity_pct) == (2.0, 61.5)
    assert (found.wind_gust_mps, found.wind_direction_deg) == (None, 315.0)
    assert sources.paths() == [
        "/points/40.7812,-73.9665",
        "/gridpoints/OKX/33,37/stations",
        "/stations/KNYC/observations",
    ]
    params = sources.requests[-1].url.params
    assert datetime.fromisoformat(params["start"]) == START - nws.WINDOW
    assert datetime.fromisoformat(params["end"]) == START + nws.WINDOW

    # The stations for a point are kept in Redis.
    with nws.new_client() as client:
        nws.weather_at(client, redis, 40.7812, -73.9665, START)
    assert sources.paths()[3:] == ["/stations/KNYC/observations"]


def test_weather_tries_the_next_station(sources, redis):
    sources.observations = {"KNYC": [], "KJFK": [_obs(START, 32, 0)]}
    with nws.new_client() as client:
        found = nws.weather_at(client, redis, 40.7812, -73.9665, START)
    assert (found.station_id, found.temperature_c) == ("KJFK", pytest.approx(0.0))

    sources.observations = {"KNYC": 404, "KJFK": []}
    with nws.new_client() as client, pytest.raises(nws.WeatherNotFoundError):
        nws.weather_at(client, redis, 40.7812, -73.9665, START)


def test_weather_outside_the_us(sources, redis):
    sources.point_status = 404
    for _ in range(2):
        with nws.new_client() as client, pytest.raises(nws.WeatherNotFoundError):
            nws.weather_at(client, redis, 51.5, -0.12, START)
    assert sources.paths() == ["/points/51.5000,-0.1200"]  # remembered


def test_nws_failures_raise_so_jobs_retry(sources, redis):
    sources.observations = {"KNYC": 503}
    with nws.new_client() as client, pytest.raises(httpx.HTTPStatusError):
        nws.weather_at(client, redis, 40.7812, -73.9665, START)


def test_nws_needs_a_user_agent(monkeypatch):
    monkeypatch.setattr(get_settings(), "nws_user_agent", None)
    with pytest.raises(RuntimeError):
        nws.new_client()
    monkeypatch.setattr(get_settings(), "nws_user_agent", "terminator (ops@example.test)")
    with nws.new_client() as client:
        assert client.headers["User-Agent"] == "terminator (ops@example.test)"


# --- AirNow ---------------------------------------------------------------------------


def test_air_quality_now_is_the_worst_current_reading(sources):
    with airnow.new_client() as client:
        found = airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)
    assert (found.aqi, found.category, found.category_number) == (57, "Moderate", 2)
    assert (found.pollutant, found.hour_observed, found.local_time_zone) == ("PM2.5", 12, "EST")
    assert (found.reporting_area, found.state_code) == ("New York City", "NY")
    assert str(found.date_observed) == "2026-12-07"
    assert len(found.raw) == 2  # the -1 (no data) is dropped
    request = sources.requests[-1]
    assert request.url.path == "/aq/observation/latLong/current/"
    assert request.url.params["API_KEY"] == "airnow-test-key"
    assert request.url.params["distance"] == str(airnow.DISTANCE_MILES)


def test_air_quality_earlier_is_that_days_reading(sources):
    earlier = NOW - timedelta(days=2)
    with airnow.new_client() as client:
        found = airnow.air_quality_at(client, 40.7812, -73.9665, earlier, earlier.date(), NOW)
    assert found.hour_observed is None
    request = sources.requests[-1]
    assert request.url.path == "/aq/observation/latLong/historical/"
    assert request.url.params["date"] == "2026-12-05T00-0000"


def test_no_air_quality_nearby(sources):
    sources.air = [_aq(-1)]
    with airnow.new_client() as client, pytest.raises(airnow.AirQualityNotFoundError):
        airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)


def test_httpx_never_logs_request_urls():
    # The AirNow key travels in the URL, and httpx logs URLs at INFO.
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


# --- Which activities ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, True),
        ({"sport_type": "TrailRun"}, True),
        ({"trainer": True}, False),
        ({"sport_type": "VirtualRide"}, False),
        ({"sport_type": "Workout"}, False),
        ({"start_lat": None, "start_lng": None}, False),
        ({"start": NOW - timedelta(days=4)}, False),  # older than FOLLOWUP_MAX_AGE_DAYS (3)
        ({"start": NOW + timedelta(hours=1)}, False),
    ],
)
async def test_outdoors_and_recent(client, extra, expected):
    from app.models import StravaActivity

    await signup(client)
    extra = dict(extra)
    start = extra.pop("start", START)
    activity_id = _add(_user_id(), 1, start, **{**WHERE, **extra})
    with sync_session() as s:
        activity = s.get(StravaActivity, activity_id)
        assert activity is not None
        assert conditions.outdoors_and_recent(activity, NOW) is expected


# --- Jobs -------------------------------------------------------------------------------


async def test_new_outdoor_activities_get_weather_and_air_quality(client, sources):
    await signup(client)
    _opt_in()
    uid = _user_id()
    run = _add(uid, 1, START, start_date_local=START.replace(tzinfo=None), **WHERE)
    others = [
        _add(uid, 2, START, trainer=True, **WHERE),
        _add(uid, 3, START, sport_type="Workout", **WHERE),
        _add(uid, 4, NOW - timedelta(days=10), **WHERE),
        _add(uid, 5, START),  # no start location
    ]
    followups.new_activities(uid, [run, *others])  # the test queue runs jobs inline

    [weather] = _rows(ActivityWeather)
    assert (weather.activity_id, weather.station_id) == (run, "KNYC")
    assert weather.temperature_c == pytest.approx(5.0)
    [air] = _rows(ActivityAirQuality)
    assert (air.activity_id, air.aqi, air.category) == (run, 57, "Moderate")
    # One job per source per activity, and nothing asked about the others.
    assert sum(p.startswith("/aq/") for p in sources.paths()) == 1
    assert sum(p.startswith("/stations/") for p in sources.paths()) == 1

    # The API and the activity page show them.
    r = await client.get(f"/api/v1/activities/{run}/conditions")
    assert r.status_code == 401  # API routes take a token, not the cookie
    page = (await client.get(f"/activities/{run}")).text
    assert "Conditions at the start" in page
    assert "5.0 °C" in page or "5 °C" in page
    assert "18 km/h NW" in page
    assert 'class="aqi aqi-2"' in page and "Moderate" in page
    assert "station KNYC (New York City, Central Park)" in page

    nothing = (await client.get(f"/activities/{others[0]}")).text
    assert "Conditions at the start" not in nothing


async def test_conditions_api(client, auth_headers, sources):
    _opt_in()
    run = _add(_user_id(), 1, START, **WHERE)
    path = f"/api/v1/activities/{run}/conditions"
    assert (await client.get(path, headers=auth_headers)).json() == {
        "weather": None,
        "air_quality": None,
    }
    followups.fetch_weather(str(run))
    followups.fetch_air_quality(str(run))
    body = (await client.get(path, headers=auth_headers)).json()
    assert body["weather"]["station_id"] == "KNYC"
    assert body["weather"]["source"] == "National Weather Service"
    assert body["weather"]["wind_speed_mps"] == pytest.approx(5.0)
    assert (body["air_quality"]["aqi"], body["air_quality"]["pollutant"]) == (57, "PM2.5")
    assert "raw" not in body["weather"] and "raw" not in body["air_quality"]

    missing = f"/api/v1/activities/{uuid.uuid4()}/conditions"
    assert (await client.get(missing, headers=auth_headers)).status_code == 404


async def test_others_cant_see_your_conditions(client, auth_headers, sources):
    run = _add(_user_id(), 1, START, **WHERE)
    creds = {"email": "other@example.com", "password": "otherpass123"}
    await client.post("/api/v1/auth/register", json=creds)
    token = (
        await client.post(
            "/api/v1/auth/login", data={"username": creds["email"], "password": creds["password"]}
        )
    ).json()["access_token"]
    r = await client.get(
        f"/api/v1/activities/{run}/conditions", headers={"Authorization": f"Bearer {token}"}
    )
    assert r.status_code == 404


async def test_nothing_without_the_opt_in_or_a_source(client, sources, monkeypatch):
    await signup(client)
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])  # off by default
    assert sources.requests == []

    _opt_in()
    monkeypatch.setattr(get_settings(), "nws_user_agent", None)
    followups.new_activities(uid, [run])
    assert _rows(ActivityWeather) == [] and len(_rows(ActivityAirQuality)) == 1

    monkeypatch.setattr(get_settings(), "airnow_api_key", None)
    sources.requests.clear()
    followups.new_activities(uid, [run])
    assert sources.requests == []


async def test_jobs_check_again_when_they_run(client, sources):
    # Queued while lookups were on, run after they were turned off: nothing is sent.
    await signup(client)
    run = _add(_user_id(), 1, START, **WHERE)
    assert followups.fetch_weather(str(run)) == "skipped"
    assert followups.fetch_air_quality(str(run)) == "skipped"
    assert sources.requests == []


async def test_lookups_are_idempotent(client, sources):
    await signup(client)
    _opt_in()
    run = _add(_user_id(), 1, START, **WHERE)
    assert followups.fetch_weather(str(run)) == "stored"
    sources.observations = {"KNYC": [_obs(START, 50, 36, "Windy")]}
    assert followups.fetch_weather(str(run)) == "stored"
    [weather] = _rows(ActivityWeather)
    assert (weather.description, weather.wind_speed_mps) == ("Windy", pytest.approx(10.0))

    sources.observations = {"KNYC": [], "KJFK": []}
    assert followups.fetch_weather(str(run)) == "none"
    assert len(_rows(ActivityWeather)) == 1  # kept


async def test_new_activities_from_a_sync_are_followed_up(client, sources, monkeypatch):
    """End to end: a sync that stores a new outdoor activity leads to both lookups."""
    await signup(client)
    _opt_in()
    fake = FakeStrava(
        activities=[
            make_activity(
                7,
                start_date=START.isoformat(),
                start_date_local=START.replace(tzinfo=None).isoformat(),
                start_latlng=[40.7812, -73.9665],
            )
        ]
    )
    monkeypatch.setattr(strava, "new_client", fake)
    await link_strava(client)
    r = await client.post("/account/sync", data={"csrf": csrf(client)})
    assert r.status_code == 303
    [weather] = _rows(ActivityWeather)
    [air] = _rows(ActivityAirQuality)
    assert weather.activity_id == air.activity_id


# --- Settings ---------------------------------------------------------------------------


async def test_the_opt_in_from_settings_and_the_api(client, sources):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'id="conditions"' in page and 'name="look_up_conditions"' in page
    assert "checked" not in page.split('name="look_up_conditions"')[1].split(">")[0]

    r = await client.post(
        "/settings/conditions", data={"look_up_conditions": "true", "csrf": csrf(client)}
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/settings?msg=preferences_saved#conditions"
    with sync_session() as s:
        assert s.exec(select(User)).one().look_up_conditions is True

    r = await client.post("/settings/conditions", data={"csrf": csrf(client)})  # unticked
    with sync_session() as s:
        assert s.exec(select(User)).one().look_up_conditions is False

    headers = await _api_headers(client)
    r = await client.patch(
        "/api/v1/users/me/preferences", headers=headers, json={"look_up_conditions": True}
    )
    assert r.status_code == 200 and r.json()["look_up_conditions"] is True


async def test_settings_say_when_the_server_has_no_sources(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "nws_user_agent", None)
    monkeypatch.setattr(get_settings(), "airnow_api_key", None)
    await signup(client)
    page = (await client.get("/settings")).text
    assert "Weather (NWS)" in page and "Air quality (AirNow)" in page


def test_wind():
    assert charts.wind(None) == charts.DASH
    assert charts.wind(5.0, 315) == "18 km/h NW"
    assert charts.wind(5.0, 359, charts.IMPERIAL) == "11 mph N"
    assert charts.wind(0.0, 90) == "0 km/h"
    assert charts.wind(4.0) == "14 km/h"
