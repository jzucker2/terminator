"""Open-Meteo, a source of weather and air quality beside NWS and AirNow: each source's answer is
stored (a row per activity and `provider`) and shown. Open-Meteo is never called: its client
gets the fake in tests/test_conditions.py (an httpx.MockTransport answering as it does)."""

import traceback
from datetime import date, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr

from app.core import counters
from app.core.config import get_settings
from app.models import ActivityAirQuality, ActivityWeather
from app.services import conditions, open_meteo
from app.worker import followups
from tests.test_activities import _add, _user_id
from tests.test_conditions import (  # noqa: F401 (fixtures)
    NOW,
    OM_AIR,
    START,
    WHERE,
    _admin_switches,
    _opt_in,
    _rows,
    redis,
    sources,
)
from tests.test_web import csrf, make_superuser, signup

Lookup = conditions.Lookup


@pytest.fixture
def offered(monkeypatch):
    """The server offers Open-Meteo (OPEN_METEO)."""
    monkeypatch.setattr(get_settings(), "open_meteo", True)


def _om_paths(sources) -> list[str]:
    return [p for p in sources.paths() if p.startswith("/v1/")]


# --- The client -----------------------------------------------------------------------


def test_weather_is_the_nearest_hours_in_si_units(sources):
    start = datetime.fromisoformat("2026-12-07T16:40:00+00:00")  # nearest hour: 17:00 GMT
    with open_meteo.new_client() as client:
        found = open_meteo.weather_at(client, 40.7812, -73.9665, start)
    assert found.observed_at == datetime.fromisoformat("2026-12-07T17:00:00+00:00")
    assert (found.description, found.temperature_c, found.dewpoint_c) == (
        "Partly Cloudy",
        4.2,
        -1.5,
    )
    assert (found.wind_speed_mps, found.wind_gust_mps, found.wind_direction_deg) == (3.4, 7.9, 300)
    assert found.relative_humidity_pct == 68
    assert found.raw["hour"] == "2026-12-07T17:00:00+00:00" and found.raw["cloud_cover"] == 40
    request = sources.requests[-1]
    assert request.url.host == "archive-api.open-meteo.com"
    params = request.url.params
    assert (params["latitude"], params["longitude"]) == ("40.7812", "-73.9665")
    assert (params["start_date"], params["end_date"]) == ("2026-12-06", "2026-12-07")
    assert (params["wind_speed_unit"], params["timezone"]) == ("ms", "GMT")
    assert "apikey" not in params  # the free API


EST = timedelta(hours=-5)


def test_air_quality_is_the_nearest_hours_worst_pollutant(sources):
    start = datetime.fromisoformat("2026-12-07T17:20:00+00:00")  # 12:20 in New York
    with open_meteo.new_client() as client:
        found = open_meteo.air_quality_at(client, 40.7812, -73.9665, start, EST)
    assert (found.date_observed, found.hour_observed, found.local_time_zone) == (
        date(2026, 12, 7),
        12,
        "GMT-5",
    )
    assert found.raw[0]["hour"] == "2026-12-07T17:00:00+00:00"
    assert (found.aqi, found.category, found.category_number, found.pollutant) == (
        74,
        "Moderate",
        2,
        "PM2.5",
    )
    params = sources.requests[-1].url.params
    assert sources.requests[-1].url.host == "air-quality-api.open-meteo.com"
    assert (params["start_date"], params["end_date"], params["timezone"]) == (
        "2026-12-07",
        "2026-12-07",
        "GMT",
    )
    assert params["hourly"].split(",")[0] == "us_aqi"

    sources.om_air = {**OM_AIR, "us_aqi": 180, "us_aqi_ozone": 180}
    with open_meteo.new_client() as client:
        found = open_meteo.air_quality_at(client, 40.7812, -73.9665, start, EST)
    assert (found.aqi, found.category_number, found.pollutant) == (180, 4, "O3")


@pytest.mark.parametrize(
    ("start", "offset", "local"),
    [
        # Los Angeles in July: daylight time, though Open-Meteo's own local times there are GMT-8
        ("2025-07-14T21:10:00+00:00", timedelta(hours=-7), (date(2025, 7, 14), 14, "GMT-7")),
        # Ahead of UTC, over midnight
        ("2026-12-07T19:40:00+00:00", timedelta(hours=9), (date(2026, 12, 8), 5, "GMT+9")),
        # A half-hour offset (India): the model's hours are UTC's, so it'd be half past
        # locally; given in GMT instead, which is exact
        (
            "2026-12-07T19:40:00+00:00",
            timedelta(hours=5, minutes=30),
            (date(2026, 12, 7), 20, "GMT"),
        ),
        (
            "2026-12-07T19:40:00+00:00",
            timedelta(hours=-3, minutes=-30),
            (date(2026, 12, 7), 20, "GMT"),
        ),
        # No local start time: the hour in GMT
        ("2026-12-07T23:50:00+00:00", None, (date(2026, 12, 8), 0, "GMT")),
    ],
)
def test_air_quality_hour_is_the_activitys_local_one(sources, start, offset, local):
    with open_meteo.new_client() as client:
        found = open_meteo.air_quality_at(
            client, 34.0522, -118.2437, datetime.fromisoformat(start), offset
        )
    assert (found.date_observed, found.hour_observed, found.local_time_zone) == local
    # The UTC day of the nearest hour is what's asked for.
    utc_day = (open_meteo._nearest_hour(datetime.fromisoformat(start))).date().isoformat()
    assert sources.requests[-1].url.params["start_date"] == utc_day


@pytest.mark.parametrize("which", ["weather", "air"])
def test_no_values_is_nothing_found(sources, which):
    # As before its data starts (air quality before about 2023): the hours come back empty.
    setattr(sources, f"om_{which}", None)
    with open_meteo.new_client() as client, pytest.raises(open_meteo.NothingFoundError):
        if which == "weather":
            open_meteo.weather_at(client, 40.7812, -73.9665, START)
        else:
            open_meteo.air_quality_at(client, 40.7812, -73.9665, START, EST)


@pytest.mark.parametrize("status", [400, 429, 500, 503])
def test_errors_never_hold_the_key(sources, monkeypatch, status):
    """With a key (its paid API), requests go to its customer servers with the key in the URL;
    no failure may carry it (or the URL) in its message or traceback."""
    monkeypatch.setattr(get_settings(), "open_meteo_api_key", SecretStr("om-test-key-1234"))
    sources.om_status = status
    with open_meteo.new_client() as client, pytest.raises(open_meteo.OpenMeteoError) as caught:
        open_meteo.weather_at(client, 40.7812, -73.9665, START)
    request = sources.requests[-1]
    assert request.url.host == "customer-archive-api.open-meteo.com"
    assert request.url.params["apikey"] == "om-test-key-1234"
    shown = "".join(traceback.format_exception(caught.value))
    assert "om-test-key-1234" not in shown and "open-meteo.com" not in shown
    assert str(status) in str(caught.value)


def test_connection_errors_never_hold_the_key(monkeypatch):
    monkeypatch.setattr(get_settings(), "open_meteo_api_key", SecretStr("om-test-key-1234"))

    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"can't reach {request.url}", request=request)

    with (
        open_meteo.new_client(transport=httpx.MockTransport(unreachable)) as client,
        pytest.raises(open_meteo.OpenMeteoError) as caught,
    ):
        open_meteo.air_quality_at(client, 40.7812, -73.9665, START, EST)
    shown = "".join(traceback.format_exception(caught.value))
    assert "om-test-key-1234" not in shown and "ConnectError" in shown


# --- Who gets it ----------------------------------------------------------------------


async def test_new_activities_get_every_sources_and_pages_show_them(client, sources, offered):
    await signup(client)
    _opt_in(open_meteo=True)
    uid = _user_id()
    run = _add(uid, 1, START, start_date_local=START.replace(tzinfo=None), **WHERE)
    followups.new_activities(uid, [run])

    weather = {w.provider: w for w in _rows(ActivityWeather)}
    air = {a.provider: a for a in _rows(ActivityAirQuality)}
    assert set(weather) == {"nws", "open_meteo"} and set(air) == {"airnow", "open_meteo"}
    assert weather["open_meteo"].station_id is None
    assert weather["open_meteo"].temperature_c == pytest.approx(4.2)
    assert (air["open_meteo"].aqi, air["airnow"].aqi) == (74, 57)
    assert len(_om_paths(sources)) == 2  # one request each

    page = (await client.get(f"/activities/{run}")).text
    section = page.split('id="conditions-title"')[1].split("</section>")[0]
    assert "observed (National Weather Service)" in section
    assert "modelled (Open-Meteo)" in section
    assert "Air quality (AirNow)" in section and "Air quality (Open-Meteo)" in section
    assert "AQI 57" in section and "AQI 74" in section
    # Open-Meteo's data is CC BY 4.0: named, with CAMS's, wherever it's shown.
    assert 'href="https://open-meteo.com/"' in section and "CC BY 4.0" in section
    assert "CAMS" in section
    assert section.index("observed (National") < section.index("modelled (Open-Meteo)")


async def test_air_qualitys_hour_is_where_the_activity_started(client, sources, offered):
    """The job gives Open-Meteo's air quality the activity's own local hour, worked out from
    Strava's local start time (New York in December here: GMT-5)."""
    await signup(client)
    _opt_in(open_meteo=True)
    uid = _user_id()
    local = START.replace(tzinfo=None) - timedelta(hours=5)
    run = _add(uid, 1, START, start_date_local=local, **WHERE)
    followups.new_activities(uid, [run])
    (found,) = [a for a in _rows(ActivityAirQuality) if a.provider == "open_meteo"]
    assert (found.date_observed, found.hour_observed, found.local_time_zone) == (
        local.date(),
        local.hour,
        "GMT-5",
    )


async def test_api_and_webhook_payload_list_every_source(client, auth_headers, sources, offered):
    from app.core.db import sync_session
    from app.models import StravaActivity
    from app.services import webhooks

    _opt_in(open_meteo=True)
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])
    body = (await client.get(f"/api/v1/activities/{run}/conditions", headers=auth_headers)).json()
    assert [w["provider"] for w in body["weather_sources"]] == ["nws", "open_meteo"]
    assert [a["provider"] for a in body["air_quality_sources"]] == ["airnow", "open_meteo"]
    assert body["weather"]["provider"] == "nws"  # the first, as before
    assert body["weather_sources"][1]["source"].startswith("Open-Meteo.com (CC BY 4.0)")
    assert "CAMS" in body["air_quality_sources"][1]["source"]
    with sync_session() as s:
        payload = webhooks.activity_data(s, s.get(StravaActivity, run))
    assert payload["weather"]["provider"] == "nws"
    assert [a["provider"] for a in payload["air_quality_sources"]] == ["airnow", "open_meteo"]


async def test_only_where_nws_and_airnow_have_nothing_is_one_shown(client, sources, offered):
    """Outside the US, NWS and AirNow find nothing: Open-Meteo's are the only ones, shown as
    they are, without a heading per source."""
    await signup(client)
    _opt_in(open_meteo=True)
    sources.point_status = 404  # NWS: not a point it covers
    sources.air = []  # AirNow: nothing nearby
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])
    assert [w.provider for w in _rows(ActivityWeather)] == ["open_meteo"]
    assert [a.provider for a in _rows(ActivityAirQuality)] == ["open_meteo"]
    section = (await client.get(f"/activities/{run}")).text.split('id="conditions-title"')[1]
    assert "modelled (Open-Meteo)" not in section  # no heading for a single source
    assert "<dt>Air quality</dt>" in section and "Open-Meteo.com" in section


async def test_weather_and_air_quality_stay_nws_and_airnows(client, auth_headers, sources, offered):
    """`weather` and `air_quality` (API and webhooks) are NWS's and AirNow's only, as before
    Open-Meteo, so their fields keep their meaning (a station id, AirNow's reporting area):
    with only Open-Meteo's, they're null, and Open-Meteo's are in the lists."""
    from app.core.db import sync_session
    from app.models import StravaActivity
    from app.services import webhooks

    _opt_in(open_meteo=True)
    sources.point_status = 404
    sources.air = []
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])
    body = (await client.get(f"/api/v1/activities/{run}/conditions", headers=auth_headers)).json()
    assert body["weather"] is None and body["air_quality"] is None
    assert [w["provider"] for w in body["weather_sources"]] == ["open_meteo"]
    assert [a["provider"] for a in body["air_quality_sources"]] == ["open_meteo"]
    with sync_session() as s:
        payload = webhooks.activity_data(s, s.get(StravaActivity, run))
    assert payload["weather"] is None and payload["air_quality"] is None
    assert [w["provider"] for w in payload["weather_sources"]] == ["open_meteo"]


@pytest.mark.parametrize("configured", [True, False])
@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("chose", [True, False])
@pytest.mark.parametrize(("weather", "air"), [(True, True), (True, False), (False, True)])
async def test_every_combination_of_its_switches(
    client, sources, monkeypatch, configured, admin, chose, weather, air
):
    """Server (OPEN_METEO), superusers (the Admin switch) and the user (its checkbox, for
    whichever of weather and air quality they have on), at queue time and when jobs run."""
    monkeypatch.setattr(get_settings(), "open_meteo", configured)
    await signup(client)
    with_meteo = configured and admin and chose
    if not admin:
        from app.core.db import sync_session
        from app.models import ServerSetting
        from app.services import server_settings

        with sync_session() as s:
            s.merge(ServerSetting(key=server_settings.OPEN_METEO, value=False))
            s.commit()
    _opt_in(weather=weather, air_quality=air, open_meteo=chose)
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])

    providers = {w.provider for w in _rows(ActivityWeather)} | {
        f"{a.provider}-air" for a in _rows(ActivityAirQuality)
    }
    expected = {
        name
        for name, on in (
            ("nws", weather),
            ("airnow-air", air),
            ("open_meteo", with_meteo and weather),
            ("open_meteo-air", with_meteo and air),
        )
        if on
    }
    assert providers == expected
    assert bool(_om_paths(sources)) is with_meteo  # nothing even asked otherwise
    # The jobs themselves, run anyway (queued earlier, say), agree.
    assert (followups.fetch_open_meteo_weather(str(run)) == "stored") is (with_meteo and weather)
    assert (followups.fetch_open_meteo_air_quality(str(run)) == "stored") is (with_meteo and air)


# --- Settings, Admin, privacy ---------------------------------------------------------


async def test_its_checkbox_only_where_the_server_offers_it(client, sources, monkeypatch):
    await signup(client)
    page = (await client.get("/settings")).text
    assert 'name="look_up_open_meteo"' not in page and "Open-Meteo" not in page
    assert "Open-Meteo" not in (await client.get("/privacy")).text

    monkeypatch.setattr(get_settings(), "open_meteo", True)
    page = (await client.get("/settings")).text
    assert 'name="look_up_open_meteo"' in page
    r = await client.post(
        "/settings/conditions",
        data={"csrf": csrf(client), "look_up_air_quality": "true", "look_up_open_meteo": "true"},
    )
    assert r.status_code == 303
    from app.core.db import sync_session
    from app.models import User

    with sync_session() as s:
        user = s.get(User, _user_id())
        assert (user.look_up_weather, user.look_up_air_quality, user.look_up_open_meteo) == (
            False,
            True,
            True,
        )
    assert "<strong>Open-Meteo</strong>" in (await client.get("/privacy")).text

    # The server stops offering it: the checkbox goes, and saving the rest keeps the choice
    # (the form can't say), ready for when it's back.
    monkeypatch.setattr(get_settings(), "open_meteo", False)
    assert 'name="look_up_open_meteo"' not in (await client.get("/settings")).text
    r = await client.post(
        "/settings/conditions", data={"csrf": csrf(client), "look_up_weather": "true"}
    )
    assert r.status_code == 303
    with sync_session() as s:
        user = s.get(User, _user_id())
        assert (user.look_up_weather, user.look_up_air_quality, user.look_up_open_meteo) == (
            True,
            False,
            True,
        )


async def test_admin_switch(client, auth_headers, sources, offered):
    make_superuser()
    r = await client.patch(
        "/api/v1/admin/conditions", headers=auth_headers, json={"open_meteo": False}
    )
    assert r.json()["open_meteo"] == {"configured": True, "enabled": False, "on": False}
    assert r.json()["weather"]["enabled"] is True  # left out: unchanged


async def test_admin_page_switch(client, sources, offered):
    await signup(client)
    make_superuser()
    assert 'name="open_meteo"' in (await client.get("/admin")).text
    r = await client.post(
        "/admin/conditions", data={"csrf": csrf(client), "weather": "true", "air_quality": "true"}
    )
    assert r.status_code == 303
    from app.core.db import sync_session

    with sync_session() as s:
        on = conditions.switches(s)
    assert (on.weather.on, on.air_quality.on, on.open_meteo.on) == (True, True, False)


# --- Look up missing ------------------------------------------------------------------


async def test_look_up_missing_fills_in_each_source_on_its_own(client, sources, offered):
    """An activity with AirNow's air quality but not Open-Meteo's gets Open-Meteo's only."""
    await signup(client)
    _opt_in()  # NWS and AirNow first, as before Open-Meteo was offered
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])
    assert len(_rows(ActivityWeather)) == len(_rows(ActivityAirQuality)) == 1
    sources.requests.clear()

    _opt_in(open_meteo=True)  # then turned Open-Meteo on
    assert followups.lookup_missing(str(uid)) == {
        "activities": 1,
        "queued": 2,
        "deferred": 0,
        "tried_before": 0,
    }
    assert {w.provider for w in _rows(ActivityWeather)} == {"nws", "open_meteo"}
    assert {a.provider for a in _rows(ActivityAirQuality)} == {"airnow", "open_meteo"}
    assert sorted(sources.paths()) == ["/v1/air-quality", "/v1/archive"]  # NWS, AirNow: not again
    assert followups.lookup_missing(str(uid))["activities"] == 0  # all there now


async def test_its_history_has_its_own_setting_and_hourly_number(client, sources, monkeypatch):
    from tests.test_counters import count

    settings = get_settings()
    for name, value in (
        ("open_meteo", True),
        ("open_meteo_history", True),
        ("open_meteo_history_per_hour", 3),
        ("airnow_history", True),
        ("airnow_history_per_hour", 1),
    ):
        monkeypatch.setattr(settings, name, value)
    await signup(client)
    _opt_in(open_meteo=True)
    uid = _user_id()
    older = [_add(uid, n, NOW - timedelta(days=20 * n), **WHERE) for n in (1, 2)]
    _add(uid, 9, NOW - timedelta(days=400), **WHERE)  # past both settings' year

    # Open-Meteo: weather and air quality for each (4 lookups, 3 an hour); AirNow: 1 of 2.
    # NWS: never (about a week).
    assert followups.lookup_missing(str(uid)) == {
        "activities": 2,
        "queued": 4,
        "deferred": 2,
        "tried_before": 0,
    }
    # Newest first, and each activity's in turn: the older one's AirNow and Open-Meteo
    # weather wait for a later press.
    assert {(w.activity_id, w.provider) for w in _rows(ActivityWeather)} == {
        (older[0], "open_meteo")
    }
    assert {(a.activity_id, a.provider) for a in _rows(ActivityAirQuality)} == {
        (older[0], "airnow"),
        (older[0], "open_meteo"),
        (older[1], "open_meteo"),
    }
    redis = followups.counter_redis()
    assert count(redis, counters.OPEN_METEO_HISTORY, result="queued") == 3
    assert count(redis, counters.OPEN_METEO_HISTORY, result="deferred") == 1
    assert count(redis, counters.AIR_QUALITY_HISTORY, result="queued") == 1
    assert int(redis.get(followups.history_key(NOW, followups.OPEN_METEO_HISTORY))) == 3
    assert int(redis.get(followups.history_key(NOW))) == 1  # AirNow's own

    # Off again: older activities' Open-Meteo lookups stop, even ones already queued.
    monkeypatch.setattr(settings, "open_meteo_history", False)
    assert followups.fetch_open_meteo_air_quality(str(older[1])) == "skipped"
    assert redis.get(followups.history_tried_key(older[1], Lookup.open_meteo_air_quality)) is None


async def test_a_syncs_history_gets_none_even_with_open_meteo_history(client, sources, monkeypatch):
    monkeypatch.setattr(get_settings(), "open_meteo", True)
    monkeypatch.setattr(get_settings(), "open_meteo_history", True)
    await signup(client)
    _opt_in(open_meteo=True)
    uid = _user_id()
    old = _add(uid, 1, NOW - timedelta(days=30), **WHERE)
    followups.new_activities(uid, [old])  # as a full sync's history arrives
    assert _rows(ActivityWeather) == [] and _rows(ActivityAirQuality) == []
    assert _om_paths(sources) == []


async def test_look_up_missing_from_settings_shows_open_meteo_alone(client, sources, offered):
    """Someone who has only Open-Meteo working (NWS and AirNow not set up) still gets the
    button."""
    from tests.test_conditions import _configure

    _configure(pytest.MonkeyPatch(), weather=True, air_quality=True)
    await signup(client)
    _opt_in(open_meteo=True)
    assert "/settings/conditions/missing" in (await client.get("/settings")).text
