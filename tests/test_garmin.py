"""Garmin's attribution, as its API brand guidelines ask for data from its devices: "Garmin
[device model]" beside each activity recorded on one (pages, lists, the API and outbound
webhooks), and on totals built from them. Strava is FakeStrava."""

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import StravaActivity
from app.models.strava import garmin_attribution
from app.services import strava, webhooks
from tests.fakes import FakeStrava, make_activity
from tests.test_web import _api_headers, link_strava, signup

WATCH = "Garmin Forerunner 265"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=0, device_name=WATCH),
            make_activity(2, days_ago=0, sport_type="Ride", type="Ride", device_name="Wahoo"),
            make_activity(3, days_ago=0, name="Manual one"),  # no device known
        ]
    )
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


def _id(strava_id: int) -> str:
    with sync_session() as s:
        query = select(StravaActivity.id).where(StravaActivity.strava_id == strava_id)
        return str(s.exec(query).one())


@pytest.mark.parametrize(
    ("device", "expected"),
    [
        (WATCH, WATCH),
        ("  garmin   Edge 540 ", "Garmin Edge 540"),
        ("Garmin", "Garmin"),
        ("Garmington Bike", None),
        ("Wahoo ELEMNT", None),
        (None, None),
        ("", None),
    ],
)
def test_attribution(device, expected):
    assert garmin_attribution(device) == expected


async def test_the_api_and_webhooks_carry_it(linked):
    headers = await _api_headers(linked)
    items = (await linked.get("/api/v1/activities", headers=headers)).json()["items"]
    assert {a["strava_id"]: a["attribution"] for a in items} == {1: WATCH, 2: None, 3: None}
    with sync_session() as s:
        row = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 1)).one()
        assert webhooks.activity_data(s, row)["activity"]["attribution"] == WATCH


async def test_pages_show_it_beside_each_activity(linked):
    page = (await linked.get(f"/activities/{_id(1)}")).text
    assert f'<p class="title-attribution"><span class="attribution">{WATCH}</span></p>' in page
    assert "title-attribution" not in (await linked.get(f"/activities/{_id(2)}")).text
    listed = (await linked.get("/activities")).text
    assert listed.count('<span class="attribution">') == 1
    assert f'<span class="attribution">{WATCH}</span>' in listed


async def test_totals_name_the_garmin_devices_in_them(linked):
    headers = await _api_headers(linked)
    totals = (await linked.get("/api/v1/activities/totals", headers=headers)).json()
    assert totals["garmin_devices"] == [WATCH]
    rides = (await linked.get("/api/v1/activities/totals?sport_type=Ride", headers=headers)).json()
    assert rides["garmin_devices"] == []  # none of the rides came from one
    note = f'<p class="attribution garmin-note">Includes data from {WATCH}.</p>'
    assert note in (await linked.get("/")).text  # this week's totals
    assert note in (await linked.get("/totals")).text
    assert note not in (await linked.get("/totals?sport=Ride")).text


async def test_the_note_names_several_devices(linked, fake):
    with sync_session() as s:
        row = s.exec(select(StravaActivity).where(StravaActivity.strava_id == 3)).one()
        row.device_name = "Garmin Edge 540"
        s.add(row)
        s.commit()
    page = (await linked.get("/")).text
    assert f"Includes data from Garmin Edge 540 and {WATCH}." in page


async def test_an_injurys_course_shows_it(linked):
    from app.core import time as server_time

    headers = await _api_headers(linked)
    today = server_time.today().isoformat()
    r = await linked.post(
        "/api/v1/injuries", headers=headers, json={"name": "Sore knee", "started_on": today}
    )
    url = f"/api/v1/injuries/{r.json()['id']}"
    [day] = (await linked.get(f"{url}/course", headers=headers)).json()
    assert {a["name"]: a["attribution"] for a in day["activities"]} == {
        "Run 1": WATCH,
        "Run 2": None,
        "Manual one": None,
    }
    page = (await linked.get(f"/injuries/{r.json()['id']}")).text
    assert f'<span class="attribution">{WATCH}</span>' in page


async def test_the_rotation_shows_it(linked):
    headers = await _api_headers(linked)
    # None of today's activities is a workout, so all are under "Also".
    rules = {"days": [["Back & Bis"], ["Leg Day"]]}
    r = await linked.put("/api/v1/rotation/rules", headers=headers, json=rules)
    assert r.is_success, r.text
    today = (await linked.get("/api/v1/rotation", headers=headers)).json()["today"]
    assert {a["name"]: a["attribution"] for a in today["activities"]}[
        make_activity(1)["name"]
    ] == WATCH
    assert today["garmin_devices"] == [WATCH]
    page = (await linked.get("/rotation")).text
    assert f'<p class="attribution garmin-note">Includes data from {WATCH}.</p>' in page
    assert f' <span class="attribution">{WATCH}</span>' in page  # beside it, under "Also"
