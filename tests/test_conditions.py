"""Follow-ups for new activities: weather (NWS) and air quality (AirNow) at the start of outdoor
activities, for users who turned it on. NWS and AirNow are never called: their clients get an
httpx.MockTransport that answers like they do."""

import itertools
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
from app.models import ActivityAirQuality, ActivityWeather, ServerSetting, StravaActivity, User
from app.services import airnow, conditions, nws, open_meteo, server_settings, strava
from app.web import charts
from app.worker import followups
from tests.fakes import FakeStrava, make_activity
from tests.test_activities import _add, _user_id
from tests.test_web import _api_headers, csrf, link_strava, make_superuser, signup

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


def _aq_now(aqi: int, name: str = "Good", pollutant: str = "OZONE") -> dict[str, Any]:
    """A current observation as the 2026 API spells it (from pyairnow's test fixtures)."""
    return {
        "dateObserved": "2026-12-07",
        "hourObserved": "12:00",
        "localTimeZone": "EST",
        "reportingAreaName": "New York City",
        "siteID": "360610135",
        "siteName": "CCNY",
        "parameterName": pollutant,
        "nowcastAQI": aqi,
        "aqiCategoryName": name,
        "reportingAgency": "New York State DEC",
        "lookupBehavior": "Closest Reading By Pollutant",
        "consideredMonitors": "All",
        "lookupBoundary": "25 Miles",
    }


def _aq(aqi: int, name: str = "Good", number: int = 1, pollutant: str = "O3") -> dict[str, Any]:
    """A historical observation, as the old API spells it."""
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


CCNY = (40.8198, -73.9483)  # about 3 miles from WHERE


def _daily(
    aqi: int,
    pollutant: str = "Ozone",
    name: str = "Good",
    number: int = 1,
    site: tuple[float, float] = CCNY,
    site_name: str = "CCNY",
) -> dict[str, Any]:
    """A past day's reading from /aq/dailydata/, one site's (as AirNow answered in 2026)."""
    return {
        "dateObserved": "2026-12-05",
        "localTimeZone": "EST",
        "siteID": "360610135",
        "siteName": site_name,
        "siteLat": site[0],
        "siteLon": site[1],
        "siteAgency": "New York State DEC",
        "stateCode": "NY",
        "parameterName": pollutant,
        "aqi": aqi,
        "categoryNumber": number,
        "categoryName": name,
    }


OM_WEATHER = {  # Open-Meteo's weather for every hour, as it answers (wind in m/s, asked for)
    "temperature_2m": 4.2,
    "dew_point_2m": -1.5,
    "relative_humidity_2m": 68,
    "wind_speed_10m": 3.4,
    "wind_gusts_10m": 7.9,
    "wind_direction_10m": 300,
    "weather_code": 2,
    "apparent_temperature": 1.0,
    "precipitation": 0.0,
    "cloud_cover": 40,
}
OM_AIR = {  # and its air quality (US AQIs)
    "us_aqi": 74,
    "us_aqi_pm2_5": 74,
    "us_aqi_pm10": 20,
    "us_aqi_ozone": 31,
    "us_aqi_nitrogen_dioxide": 25,
    "us_aqi_sulphur_dioxide": 3,
    "us_aqi_carbon_monoxide": 4,
}


def _om_answer(request: httpx.Request, values: dict[str, Any] | None) -> dict:
    """Open-Meteo's answer, asked in GMT: every hour of the days asked for, with `values` at
    each (None: nulls, as before its data starts)."""
    p = request.url.params
    day, last = datetime.fromisoformat(p["start_date"]), datetime.fromisoformat(p["end_date"])
    times = []
    while day <= last:
        times += [f"{day:%Y-%m-%d}T{h:02d}:00" for h in range(24)]
        day += timedelta(days=1)
    fields = p["hourly"].split(",")
    hourly = {"time": times} | {
        f: [None if values is None else values.get(f) for _ in times] for f in fields
    }
    return {
        "latitude": 40.78,
        "longitude": -73.97,
        "utc_offset_seconds": 0,
        "timezone": "GMT",
        "timezone_abbreviation": "GMT",
        "elevation": 39.0,
        "hourly": hourly,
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
        self.air: list[dict[str, Any]] = [
            _aq_now(31),
            _aq_now(57, "Moderate", "PM2.5"),
            _aq_now(-1),
        ]
        self.air_status = 200
        self.history: list[dict[str, Any]] = [_daily(44), _daily(61, "PM25", "Moderate", 2)]
        self.history_status = 200
        self.om_weather: dict[str, Any] | None = dict(OM_WEATHER)
        self.om_air: dict[str, Any] | None = dict(OM_AIR)
        self.om_status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.startswith("/points/"):
            spelled = path.removeprefix("/points/").split(",")
            canonical = [f"{float(v):.4f}".rstrip("0").rstrip(".") for v in spelled]
            if spelled != canonical:  # as NWS does
                where = f"{nws.BASE_URL}/points/{','.join(canonical)}"
                return httpx.Response(301, headers={"Location": where})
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
        if path == airnow.CURRENT_PATH:
            if not self.air_status:  # httpx puts the URL in some messages; ours would hold it
                raise httpx.ConnectError(f"can't reach {request.url}", request=request)
            return httpx.Response(self.air_status, json=self.air)
        if path == airnow.DAILY_PATH:
            return httpx.Response(self.history_status, json=self.history)
        if path in (open_meteo.WEATHER_PATH, open_meteo.AIR_QUALITY_PATH):
            if self.om_status != 200:
                return httpx.Response(self.om_status, json={"error": True, "reason": "nope"})
            # Both asked in GMT: its local times use a zone's standard offset all year.
            if request.url.params.get("timezone") != "GMT":
                return httpx.Response(400, json={"error": True, "reason": "asked in GMT only"})
            values = self.om_weather if path == open_meteo.WEATHER_PATH else self.om_air
            return httpx.Response(200, json=_om_answer(request, values))
        return httpx.Response(404, json={})

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]

    def client(self, new_client: Callable[..., httpx.Client]) -> Callable[[], httpx.Client]:
        """The real client (headers, redirects, ...), sending to this fake."""
        return lambda: new_client(transport=httpx.MockTransport(self))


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
    monkeypatch.setattr(nws, "new_client", fake.client(nws.new_client))
    monkeypatch.setattr(airnow, "new_client", fake.client(airnow.new_client))
    monkeypatch.setattr(open_meteo, "new_client", fake.client(open_meteo.new_client))
    monkeypatch.setattr(conditions, "get_redis", lambda: redis)
    monkeypatch.setattr(followups, "get_queue", lambda: queue)
    return fake


def _opt_in(
    weather: bool = True,
    air_quality: bool = True,
    email: str = "runner@example.com",
    open_meteo: bool = False,
) -> None:
    with sync_session() as s:
        user = s.exec(select(User).where(User.email == email)).one()
        user.look_up_weather, user.look_up_air_quality = weather, air_quality
        user.look_up_open_meteo = open_meteo
        s.add(user)
        s.commit()


def _admin_switches(weather: bool | None = None, air_quality: bool | None = None) -> None:
    """What a superuser set on the Admin page (None: never set, so the default, on)."""
    values = {server_settings.WEATHER: weather, server_settings.AIR_QUALITY: air_quality}
    with sync_session() as s:
        for key, value in values.items():
            if value is not None:
                s.merge(ServerSetting(key=key, value=value))
        s.commit()


def _configure(monkeypatch, weather: bool, air_quality: bool) -> None:
    """Whether the server set each source up (NWS_USER_AGENT, AIRNOW_API_KEY)."""
    if not weather:
        monkeypatch.setattr(get_settings(), "nws_user_agent", None)
    if not air_quality:
        monkeypatch.setattr(get_settings(), "airnow_api_key", None)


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
    assert sources.paths() == ["/points/51.5,-0.12"]  # remembered


def test_nws_redirects_are_followed(sources, redis):
    # NWS redirects /points/ to its own spelling of the coordinates. We already ask with it...
    with nws.new_client() as client:
        nws.weather_at(client, redis, 40.7, -74.0, START)
    assert sources.paths()[0] == "/points/40.7,-74"
    # ...and any other redirect is followed.
    with nws.new_client() as client:
        assert client.get("/points/40.7000,-74.0000").status_code == 200
    assert sources.paths()[-2:] == ["/points/40.7000,-74.0000", "/points/40.7,-74"]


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
    # The 2026 API names the category without a number; the number comes from the name.
    assert (found.aqi, found.category, found.category_number) == (57, "Moderate", 2)
    assert (found.pollutant, found.hour_observed, found.local_time_zone) == ("PM2.5", 12, "EST")
    assert (found.reporting_area, found.state_code) == ("New York City", None)
    assert str(found.date_observed) == "2026-12-07"
    assert len(found.raw) == 2  # the -1 (no data) is dropped
    request = sources.requests[-1]
    assert request.url.path == "/aq/observation/current/ziplatlong"
    assert request.url.params["API_KEY"] == "airnow-test-key"
    assert request.url.params["latitude"] == "40.7812"
    assert "distance" not in request.url.params  # gone in the 2026 API


def test_2026_spellings(sources):
    sources.air = [_aq_now(162, "Unhealthy")]  # ozone, spelled OZONE
    with airnow.new_client() as client:
        found = airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)
    assert (found.pollutant, found.category, found.category_number) == ("O3", "Unhealthy", 4)

    sources.air = [{**_aq_now(40), "aqiCategoryName": "Something new"}]
    with airnow.new_client() as client:
        found = airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)
    assert (found.category, found.category_number) == ("Something new", 0)  # grey dot

    sources.air = [_aq(48)]  # the old spelling still parses, should it come back
    with airnow.new_client() as client:
        found = airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)
    assert (found.aqi, found.hour_observed, found.state_code) == (48, 12, "NY")


def test_air_quality_earlier_is_that_days_reading(sources):
    earlier = NOW - timedelta(days=2)
    with airnow.new_client() as client:
        found = airnow.air_quality_at(client, 40.7812, -73.9665, earlier, earlier.date(), NOW)
    assert (found.aqi, found.pollutant, found.hour_observed) == (61, "PM2.5", None)
    assert (found.category, found.category_number, found.state_code) == ("Moderate", 2, "NY")
    assert (found.reporting_area, found.local_time_zone) == ("CCNY", "EST")
    request = sources.requests[-1]
    assert request.url.path == "/aq/dailydata/"
    params = request.url.params
    assert params["startDate"] == params["endDate"] == "2026-12-05"
    assert (params["parameters"], params["datatype"]) == ("ozone,pm25,pm10", "A")
    # A box about 25 miles each way: wider in longitude, as degrees of it are shorter there.
    lat_span = float(params["maxlat"]) - float(params["minlat"])
    lon_span = float(params["maxlon"]) - float(params["minlon"])
    assert lat_span == pytest.approx(2 * 25 / 69, abs=0.001)
    assert lon_span == pytest.approx(lat_span / 0.7579, abs=0.01)  # cos(40.78 degrees)
    assert float(params["minlat"]) < 40.7812 < float(params["maxlat"])
    assert float(params["minlon"]) < -73.9665 < float(params["maxlon"])


def test_a_past_day_is_the_nearest_sites_worst_pollutant(sources):
    near, other = (40.79, -73.97), (40.70, -73.80)  # under a mile, about 10 miles
    corner = (40.7812 + 0.3, -73.9665 + 0.4)  # inside the box, but about 30 miles away
    sources.history = [
        _daily(150, "PM25", "Unhealthy", 4, site=other, site_name="Queens"),
        _daily(35, "PM25", site=near, site_name="Central Park"),  # nearer: this PM2.5
        _daily(55, "Ozone", "Moderate", 2, site=other, site_name="Queens"),
        _daily(190, "Ozone", "Unhealthy", 4, site=corner, site_name="Too far"),
        _daily(-999, "PM10", site=near, site_name="Central Park"),  # no reading
        {**_daily(170, "PM10"), "siteLat": None},  # nowhere
    ]
    earlier = NOW - timedelta(days=200)
    with airnow.new_client() as client:
        found = airnow.air_quality_at(client, 40.7812, -73.9665, earlier, earlier.date(), NOW)
    assert (found.aqi, found.pollutant, found.reporting_area) == (55, "O3", "Queens")
    assert sorted(o["siteName"] for o in found.raw) == ["Central Park", "Queens"]

    sources.history = [_daily(190, "Ozone", site=corner)]  # only too far away
    with (
        airnow.new_client() as client,
        pytest.raises(airnow.AirQualityNotFoundError),
    ):
        airnow.air_quality_at(client, 40.7812, -73.9665, earlier, earlier.date(), NOW)


@pytest.mark.parametrize("status", [404, 410])
def test_a_retired_daily_endpoint_is_an_error(sources, status):
    # As the old historical endpoint was retired: storing "nothing nearby" for every activity
    # would hide it, so it fails (and is retried) where Admin > Jobs shows it.
    sources.history_status = status
    earlier = NOW - timedelta(days=2)
    with airnow.new_client() as client, pytest.raises(airnow.AirNowGoneError):
        airnow.air_quality_at(client, 40.7812, -73.9665, earlier, earlier.date(), NOW)


def test_a_missing_current_endpoint_is_an_error(sources):
    # The current endpoint is the one we know is right; a 404 there should show (and retry).
    sources.air_status = 404
    with airnow.new_client() as client, pytest.raises(airnow.AirNowError):
        airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_airnow_errors_never_hold_the_key(sources, status):
    import traceback

    sources.air_status = status
    with airnow.new_client() as client, pytest.raises(airnow.AirNowError) as caught:
        airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)
    shown = "".join(traceback.format_exception(caught.value))
    assert str(status) in str(caught.value)
    assert "airnow-test-key" not in shown and "API_KEY" not in shown


def test_airnow_connection_errors_never_hold_the_key(sources):
    import traceback

    sources.air_status = 0  # can't connect
    with airnow.new_client() as client, pytest.raises(airnow.AirNowError) as caught:
        airnow.air_quality_at(client, 40.7812, -73.9665, START, START.date(), NOW)
    assert "airnow-test-key" not in "".join(traceback.format_exception(caught.value))


def test_blank_settings_leave_the_sources_off(monkeypatch):
    from app.core.config import Settings

    monkeypatch.setenv("AIRNOW_API_KEY", "")
    monkeypatch.setenv("NWS_USER_AGENT", "  ")
    settings = Settings()
    assert settings.airnow_api_key is None and settings.nws_user_agent is None


def test_no_air_quality_nearby(sources):
    sources.air = [_aq_now(-1)]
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
        "weather_sources": [],
        "air_quality_sources": [],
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


# Each source is looked up only when the server set it up, no superuser turned it off, and the
# activity's owner turned it on: every combination of the three, for both sources at once.
SWITCHES = list(itertools.product([True, False], repeat=6))


@pytest.mark.parametrize(
    ("w_configured", "w_admin", "w_user", "a_configured", "a_admin", "a_user"), SWITCHES
)
async def test_every_combination_of_switches(
    client, sources, monkeypatch, w_configured, w_admin, w_user, a_configured, a_admin, a_user
):
    await signup(client)
    _configure(monkeypatch, w_configured, a_configured)
    _admin_switches(w_admin, a_admin)
    _opt_in(weather=w_user, air_quality=a_user)
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])  # the test queue runs the jobs it queues inline

    weather = w_configured and w_admin and w_user
    air = a_configured and a_admin and a_user
    assert len(_rows(ActivityWeather)) == int(weather)
    assert len(_rows(ActivityAirQuality)) == int(air)
    # Nothing is even asked of a source that's off.
    assert any(p.startswith("/stations/") for p in sources.paths()) is weather
    assert any(p.startswith("/aq/") for p in sources.paths()) is air
    # And the jobs themselves, if they were run anyway (queued earlier, say), agree.
    assert (followups.fetch_weather(str(run)) == "stored") is weather
    assert (followups.fetch_air_quality(str(run)) == "stored") is air


async def test_admin_switches_default_to_on(client, sources):
    await signup(client)
    _opt_in()
    run = _add(_user_id(), 1, START, **WHERE)
    followups.new_activities(_user_id(), [run])  # no server_settings rows at all
    assert len(_rows(ActivityWeather)) == len(_rows(ActivityAirQuality)) == 1


@pytest.mark.parametrize("source", ["weather", "air_quality"])
@pytest.mark.parametrize("turned_off", ["configured", "admin", "user"])
async def test_jobs_check_again_when_they_run(client, sources, monkeypatch, source, turned_off):
    """Queued while everything was on, run after one switch was turned off: that source skips,
    sends nothing, and the other one still works."""
    await signup(client)
    _opt_in()
    run = _add(_user_id(), 1, START, **WHERE)
    other = "air_quality" if source == "weather" else "weather"
    if turned_off == "configured":
        _configure(monkeypatch, weather=source != "weather", air_quality=source != "air_quality")
    elif turned_off == "admin":
        _admin_switches(**{source: False})
    else:
        _opt_in(**{source: False})
    jobs = {"weather": followups.fetch_weather, "air_quality": followups.fetch_air_quality}
    assert jobs[source](str(run)) == "skipped"
    sent_to = {"weather": "/stations/", "air_quality": "/aq/"}
    assert not any(p.startswith(sent_to[source]) for p in sources.paths())
    assert jobs[other](str(run)) == "stored"


async def test_nothing_is_queued_for_anyone_who_hasnt_opted_in(client, sources):
    await signup(client)
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])  # both off by default
    assert sources.requests == []
    assert followups.fetch_weather(str(run)) == followups.fetch_air_quality(str(run)) == "skipped"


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
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client)})
    assert r.status_code == 303
    [weather] = _rows(ActivityWeather)
    [air] = _rows(ActivityAirQuality)
    assert weather.activity_id == air.activity_id


async def test_a_syncs_history_gets_none_even_with_airnow_history(client, sources, monkeypatch):
    """AIRNOW_HISTORY is for "Look up missing" only: a sync's older activities queue nothing."""
    monkeypatch.setattr(get_settings(), "airnow_history", True)
    await signup(client)
    _opt_in()
    old = NOW - timedelta(days=30)
    fake = FakeStrava(
        activities=[
            make_activity(
                8,
                start_date=old.isoformat(),
                start_date_local=old.replace(tzinfo=None).isoformat(),
                start_latlng=[40.7812, -73.9665],
            )
        ]
    )
    monkeypatch.setattr(strava, "new_client", fake)
    await link_strava(client)
    r = await client.post("/integrations/strava/sync", data={"csrf": csrf(client)})
    assert r.status_code == 303
    assert len(_rows(StravaActivity)) == 1  # stored
    assert _rows(ActivityAirQuality) == [] and _rows(ActivityWeather) == []
    assert not any(p.startswith("/aq/") for p in sources.paths())


# --- Settings ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("weather", "air_quality"), [(True, True), (True, False), (False, True), (False, False)]
)
async def test_each_switch_from_settings(client, sources, weather, air_quality):
    await signup(client)
    page = (await client.get("/settings")).text
    for name in ("look_up_weather", "look_up_air_quality"):
        assert f'name="{name}"' in page
        assert "checked" not in page.split(f'name="{name}"')[1].split(">")[0]  # off at first

    form = {"csrf": csrf(client)}
    if weather:
        form["look_up_weather"] = "true"
    if air_quality:
        form["look_up_air_quality"] = "true"
    r = await client.post("/settings/conditions", data=form)
    assert r.status_code == 303
    assert r.headers["location"] == "/settings?msg=preferences_saved#conditions"
    with sync_session() as s:
        user = s.exec(select(User)).one()
        assert (user.look_up_weather, user.look_up_air_quality) == (weather, air_quality)
    page = (await client.get("/settings")).text
    for name, on in (("look_up_weather", weather), ("look_up_air_quality", air_quality)):
        assert ("checked" in page.split(f'name="{name}"')[1].split(">")[0]) is on


async def test_each_switch_from_the_api(client, sources):
    await signup(client)
    headers = await _api_headers(client)
    me = (await client.get("/api/v1/users/me", headers=headers)).json()
    assert (me["look_up_weather"], me["look_up_air_quality"]) == (False, False)
    path = "/api/v1/users/me/preferences"
    r = await client.patch(path, headers=headers, json={"look_up_air_quality": True})
    assert (r.json()["look_up_weather"], r.json()["look_up_air_quality"]) == (False, True)
    r = await client.patch(path, headers=headers, json={"look_up_weather": True})
    assert (r.json()["look_up_weather"], r.json()["look_up_air_quality"]) == (True, True)
    r = await client.patch(path, headers=headers, json={"look_up_air_quality": False})
    assert (r.json()["look_up_weather"], r.json()["look_up_air_quality"]) == (True, False)


@pytest.mark.parametrize(
    ("configured", "admin", "hint", "server_row"),
    [
        (True, None, None, "on"),
        (True, True, None, "on"),
        (True, False, "an admin turned it off for everyone", "off (turned off by an admin)"),
        (False, None, "this server hasn't set up", "off (not set up)"),
        (False, False, "this server hasn't set up", "off (not set up)"),
    ],
)
async def test_settings_say_why_a_source_is_unavailable(
    client, sources, monkeypatch, configured, admin, hint, server_row
):
    _configure(monkeypatch, weather=configured, air_quality=True)
    _admin_switches(weather=admin)
    await signup(client)
    page = (await client.get("/settings")).text
    section = page.split('id="conditions"')[1].split("</section>")[0]
    weather_part = section.split('name="look_up_air_quality"')[0]
    air_part = section.split('name="look_up_air_quality"')[1]
    if hint:
        assert hint in weather_part
    else:
        assert "Unavailable" not in weather_part
    assert "Unavailable" not in air_part  # the other source is unaffected
    assert server_row in page.split("Weather (NWS)")[1][:200]


# --- Admin ------------------------------------------------------------------------------


async def test_admin_api_switches(client, auth_headers, sources, monkeypatch):
    path = "/api/v1/admin/conditions"
    assert (await client.get(path, headers=auth_headers)).status_code == 403  # not a superuser
    patch = await client.patch(path, headers=auth_headers, json={"weather": False})
    assert patch.status_code == 403
    make_superuser()

    body = (await client.get(path, headers=auth_headers)).json()
    on = {"configured": True, "enabled": True, "on": True}
    unset = {"configured": False, "enabled": True, "on": False}  # OPEN_METEO isn't set
    assert body == {"weather": on, "air_quality": on, "open_meteo": unset}

    r = await client.patch(path, headers=auth_headers, json={"weather": False})
    assert r.status_code == 200
    assert r.json()["weather"] == {"configured": True, "enabled": False, "on": False}
    assert r.json()["air_quality"] == on  # left out: unchanged
    with sync_session() as s:
        row = s.get(ServerSetting, server_settings.WEATHER)
        assert row is not None and row.value is False and row.updated_by == _user_id()

    r = await client.patch(path, headers=auth_headers, json={"weather": True, "air_quality": False})
    assert r.json()["weather"] == on
    assert r.json()["air_quality"] == {"configured": True, "enabled": False, "on": False}

    # Not set up on the server: off whatever the switch says.
    _configure(monkeypatch, weather=False, air_quality=True)
    body = (await client.get(path, headers=auth_headers)).json()
    assert body["weather"] == {"configured": False, "enabled": True, "on": False}


async def test_admin_page_switches(client, sources, monkeypatch):
    await signup(client)
    assert (await client.get("/admin")).status_code == 403
    make_superuser()
    page = (await client.get("/admin")).text
    section = page.split('id="conditions"')[1].split("</section>")[0]
    for name in ("weather", "air_quality"):
        assert "checked" in section.split(f'name="{name}"')[1].split(">")[0]  # on by default

    r = await client.post("/admin/conditions", data={"air_quality": "true", "csrf": csrf(client)})
    assert r.status_code == 303
    assert r.headers["location"] == "/admin?msg=conditions_saved#conditions"
    with sync_session() as s:
        switches = conditions.switches(s)
    assert (switches.weather.enabled, switches.air_quality.enabled) == (False, True)
    page = (await client.get("/admin")).text
    section = page.split('id="conditions"')[1].split("</section>")[0]
    assert "checked" not in section.split('name="weather"')[1].split(">")[0]

    # A user who opted in gets no weather now, and their choice is kept.
    _opt_in()
    run = _add(_user_id(), 1, START, **WHERE)
    followups.new_activities(_user_id(), [run])
    assert _rows(ActivityWeather) == [] and len(_rows(ActivityAirQuality)) == 1
    with sync_session() as s:
        assert s.exec(select(User)).one().look_up_weather is True

    _configure(monkeypatch, weather=False, air_quality=True)
    page = (await client.get("/admin")).text
    assert "Not set up on this server (NWS_USER_AGENT)" in page


async def test_admin_posts_need_a_superuser_and_csrf(client, sources):
    await signup(client)
    r = await client.post("/admin/conditions", data={"csrf": csrf(client)})
    assert r.status_code == 403
    make_superuser()
    r = await client.post("/admin/conditions", data={"weather": "true"})  # no CSRF token
    assert r.status_code == 403
    with sync_session() as s:
        assert s.exec(select(ServerSetting)).all() == []


def test_wind():
    assert charts.wind(None) == charts.DASH
    assert charts.wind(5.0, 315) == "18 km/h NW"
    assert charts.wind(5.0, 359, charts.IMPERIAL) == "11 mph N"
    assert charts.wind(0.0, 90) == "0 km/h"
    assert charts.wind(4.0) == "14 km/h"
