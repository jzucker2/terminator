"""A short weather and air quality summary on every activity the API returns
(`conditions_summary`, #125), for the phone app's lists and Home, and GET /changes sending an
activity again once its conditions are stored or replaced. The sources are the fakes in
tests/test_conditions.py; nothing calls NWS, AirNow or Open-Meteo."""

import pytest
from sqlmodel import text

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaActivity
from app.worker import followups
from tests.test_activities import _add, _user_id
from tests.test_conditions import (  # noqa: F401 (fixtures)
    START,
    WHERE,
    _aq_now,
    _opt_in,
    redis,
    sources,
)

API = "/api/v1"
NWS_NAME = "National Weather Service"
AIRNOW_NAME = "AirNow (preliminary data)"


@pytest.fixture
def offered(monkeypatch):
    """The server offers Open-Meteo too (OPEN_METEO)."""
    monkeypatch.setattr(get_settings(), "open_meteo", True)


async def _listed(client, headers) -> dict[str, dict]:
    page = (await client.get(f"{API}/activities", headers=headers)).json()
    return {item["id"]: item for item in page["items"]}


async def test_each_activity_has_a_summary_of_its_conditions(
    client, auth_headers, sources, offered
):
    """The first of each in the order shown (observations first), with its source's name for
    the credit; null where nothing was found, and for indoor activities."""
    _opt_in(open_meteo=True)
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    indoor = _add(uid, 2, START, sport_type="WeightTraining", **WHERE)
    nowhere = _add(uid, 3, START)  # no start location: nothing looked up
    followups.new_activities(uid, [run, indoor, nowhere])
    items = await _listed(client, auth_headers)
    summary = items[str(run)]["conditions_summary"]
    assert summary["weather_provider"] == "nws" and summary["weather_source"] == NWS_NAME
    assert summary["air_quality_provider"] == "airnow"
    assert summary["air_quality_source"] == AIRNOW_NAME
    assert summary["aqi"] == 57 and summary["aqi_category_number"] == 2
    assert isinstance(summary["temperature_c"], float) and summary["description"]
    assert items[str(indoor)]["conditions_summary"] is None
    assert items[str(nowhere)]["conditions_summary"] is None
    # The same on one activity.
    one = (await client.get(f"{API}/activities/{run}", headers=auth_headers)).json()
    assert one["conditions_summary"] == summary


async def test_where_only_open_meteo_has_an_answer_its_is_the_summary(
    client, auth_headers, sources, offered
):
    _opt_in(open_meteo=True)
    sources.point_status = 404  # NWS: not a point it covers
    sources.air = []  # AirNow: nothing nearby
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])
    summary = (await _listed(client, auth_headers))[str(run)]["conditions_summary"]
    assert summary["weather_provider"] == "open_meteo"
    assert summary["weather_source"].startswith("Open-Meteo.com (CC BY 4.0)")
    assert summary["air_quality_provider"] == "open_meteo" and summary["aqi"] == 74
    assert "CAMS" in summary["air_quality_source"]


async def test_one_without_the_other(client, auth_headers, sources):
    _opt_in(weather=False)  # air quality only
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])
    summary = (await _listed(client, auth_headers))[str(run)]["conditions_summary"]
    assert summary["temperature_c"] is None and summary["weather_source"] is None
    assert summary["aqi"] == 57


async def test_webhooks_leave_it_out(client, auth_headers, sources):
    """A webhook's payload has the full readings beside the activity, never the summary."""
    from app.services import webhooks

    _opt_in()
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    followups.new_activities(uid, [run])
    with sync_session() as s:
        payload = webhooks.activity_data(s, s.get(StravaActivity, run))
    assert "conditions_summary" not in payload["activity"]
    assert payload["weather"]["provider"] == "nws"


def _age(hours: int = 2) -> None:
    """Make every activity and reading look as if it last changed `hours` ago, before the next
    cursor's overlap."""
    statements = (
        "UPDATE strava_activities SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE activity_weather SET updated_at = now() - make_interval(hours => :h)",
        "UPDATE activity_air_quality SET updated_at = now() - make_interval(hours => :h)",
    )
    with sync_session() as s:
        for statement in statements:
            s.exec(text(statement).bindparams(h=hours))
        s.commit()


async def _pull(client, headers, since: str | None = None) -> dict:
    r = await client.get(
        f"{API}/changes", headers=headers, params={"since": since} if since else {}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def test_changes_sends_an_activity_again_once_its_conditions_arrive(
    client, auth_headers, sources
):
    """A phone that pulled the activity before its lookups ran gets it again, with its summary,
    and again when a reading is replaced. The activity itself isn't touched: its `updated_at`
    also decides which gear syncs fetch again from Strava."""
    _opt_in()
    uid = _user_id()
    run = _add(uid, 1, START, **WHERE)
    _age()
    cursor = (await _pull(client, auth_headers))["cursor"]
    assert (await _pull(client, auth_headers, cursor))["activities"] == []
    with sync_session() as s:
        touched = s.get(StravaActivity, run).updated_at

    followups.new_activities(uid, [run])  # its weather and air quality arrive
    changed = await _pull(client, auth_headers, cursor)
    assert [a["id"] for a in changed["activities"]] == [str(run)]
    assert changed["activities"][0]["conditions_summary"]["aqi"] == 57
    with sync_session() as s:
        # Not touched, so syncs don't take it for an activity written since its gear's fetch.
        assert s.get(StravaActivity, run).updated_at == touched

    # A reading replaced (Look up missing, or a retried lookup): sent again.
    _age()
    cursor = (await _pull(client, auth_headers))["cursor"]
    assert (await _pull(client, auth_headers, cursor))["activities"] == []
    sources.air = [_aq_now(101, "Unhealthy for Sensitive Groups", "PM2.5")]
    followups.fetch_air_quality(str(run))
    again = await _pull(client, auth_headers, cursor)
    assert [a["id"] for a in again["activities"]] == [str(run)]
    assert again["activities"][0]["conditions_summary"]["aqi"] == 101
