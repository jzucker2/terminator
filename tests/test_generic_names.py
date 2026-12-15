"""Generic (not renamed) activity names, and activities linked to the name preset they got."""

import re

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import User
from app.models.strava import is_generic_name
from app.services import presets, strava
from tests.fakes import FakeStrava, make_activity
from tests.test_rename import _activity, _allow_edits, _updates
from tests.test_web import csrf, link_strava, signup

API = "/api/v1"
PASSWORD = "hunter2hunter2"


@pytest.mark.parametrize(
    ("name", "generic"),
    [
        ("Morning Activity", True),
        ("Lunch Run", True),
        ("Night Run", True),
        ("Evening Weight Training", True),
        ("Afternoon E-Bike Ride", True),
        ("Morning Run with Bob", False),
        ("morning run", False),  # Strava capitalises its names
        ("Back & Bis", False),
        ("Brunch Run", False),
        ("", False),
        (None, False),
    ],
)
def test_is_generic_name(name, generic):
    assert is_generic_name(name) is generic


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(2, days_ago=1, name="Morning Activity", sport_type="Workout"),
            make_activity(3, days_ago=2, name="Lunch Run"),
            make_activity(4, days_ago=3, name="Hill repeats"),
            make_activity(5, days_ago=4, name="Evening Activity", sport_type="Workout"),
        ]
    )
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


async def _headers(client) -> dict[str, str]:
    r = await client.post(
        f"{API}/auth/login", data={"username": "runner@example.com", "password": PASSWORD}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _names(client, headers, **params) -> list[str]:
    r = await client.get(f"{API}/activities", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return [a["local_name"] or a["name"] for a in r.json()["items"]]


async def test_api_filters_generic_names(linked):
    headers = await _headers(linked)
    assert await _names(linked, headers, generic_name="true") == [
        "Morning Activity",
        "Lunch Run",
        "Evening Activity",
    ]
    assert await _names(linked, headers, generic_name="false") == ["Hill repeats"]
    # With the other filters, and in the count.
    params = {"generic_name": "true", "sport_type": "Workout"}
    assert await _names(linked, headers, **params) == ["Morning Activity", "Evening Activity"]
    r = await linked.get(f"{API}/activities/count", headers=headers, params=params)
    assert r.json() == {"count": 2, "by_sport_type": {"Workout": 2}}
    items = (await linked.get(f"{API}/activities", headers=headers)).json()["items"]
    assert [a["generic_name"] for a in items] == [True, True, False, True]


async def test_a_local_rename_counts_as_renamed_and_links_a_preset(linked):
    headers = await _headers(linked)
    activity = _activity(2)
    url = f"{API}/activities/{activity.id}/rename"
    r = await linked.post(
        url, headers=headers, json={"name": " back & BIS", "strava": False, "preset": True}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # Spelled as the preset is, and linked to it.
    assert (body["local_name"], body["preset_name"], body["generic_name"]) == (
        "Back & Bis",
        "Back & Bis",
        False,
    )
    assert "Morning Activity" not in await _names(linked, headers, generic_name="true")
    # A custom name drops the link.
    r = await linked.post(url, headers=headers, json={"name": "Back & Bis", "strava": False})
    assert r.json()["preset_name"] is None
    r = await linked.post(
        url, headers=headers, json={"name": "Yoga", "strava": False, "preset": True}
    )
    assert r.status_code == 422 and "name presets" in r.json()["detail"]


async def test_renaming_on_strava_with_a_preset_links_it(linked, fake):
    _allow_edits()
    headers = await _headers(linked)
    activity = _activity(2)
    url = f"{API}/activities/{activity.id}/rename"
    r = await linked.post(url, headers=headers, json={"name": "Leg Day", "preset": True})
    assert r.status_code == 200, r.text
    assert _updates(fake)[-1]["name"] == "Leg Day"
    assert (_activity(2).name, _activity(2).preset_name) == ("Leg Day", "Leg Day")
    r = await linked.post(url, headers=headers, json={"name": "Leg day, heavy"})
    assert r.status_code == 200 and _activity(2).preset_name is None


async def test_gui_preset_button_links_and_filter(linked):
    activity = _activity(5)
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"preset": "Planks & Abs", "where": "local", "csrf": csrf(linked)},
    )
    assert r.status_code == 303
    assert _activity(5).preset_name == "Planks & Abs"
    page = (await linked.get(f"/activities/{activity.id}")).text
    # With the preset's icon (a default preset) before its name.
    icon = r'<svg [^>]*><use [^>]*#plank"/></svg>'
    assert re.search("Renamed with your name preset " + icon + "“Planks &amp; Abs”\\.", page)
    r = await linked.get("/activities?named=generic")
    assert "Lunch Run" in r.text and "Hill repeats" not in r.text and "Planks" not in r.text
    assert "Not renamed" in r.text and '<option value="generic" selected>' in r.text
    r = await linked.get("/activities?named=renamed")
    assert "Hill repeats" in r.text and "Planks &amp; Abs" in r.text and "Lunch Run" not in r.text
    assert 'class="tag preset-tag"' in r.text
    assert (await linked.get("/activities?named=bogus")).status_code == 422
    # Typed in the box rather than picked: not linked.
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "Planks & Abs", "where": "local", "csrf": csrf(linked)},
    )
    assert _activity(5).preset_name is None


def _store_presets(stored: dict[str, list[str]]) -> None:
    """Presets as an older server may have saved them, before they were tidied."""
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.name_presets = stored
        s.add(user)
        s.commit()


async def test_a_preset_saved_with_invisible_padding_still_matches(linked):
    _store_presets({"Workout": ["\u200bCore\ufeff", "Legs"]})
    with sync_session() as s:
        user = s.exec(select(User)).one()
    assert presets.presets(user) == {"Workout": ["Core", "Legs"]}
    headers = await _headers(linked)
    activity = _activity(2)
    r = await linked.post(
        f"{API}/activities/{activity.id}/rename",
        headers=headers,
        json={"name": "core\u200b ", "strava": False, "preset": True},
    )
    assert r.status_code == 200, r.text
    assert (r.json()["local_name"], r.json()["preset_name"]) == ("Core", "Core")
    # The GUI's button sends the preset as stored; it's saved tidied and linked too.
    activity = _activity(5)
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"preset": "\u200bCore\ufeff", "where": "local", "csrf": csrf(linked)},
    )
    assert r.status_code == 303
    assert (_activity(5).local_name, _activity(5).preset_name) == ("Core", "Core")
    # Both count as the preset in its totals.
    r = await linked.get(f"{API}/activities/totals", headers=headers, params={"by_preset": "true"})
    assert r.status_code == 200, r.text
    buckets = r.json()["buckets"]
    assert sum(b["count"] for b in buckets if b["preset"] == "Core") == 2


async def test_presets_are_saved_tidied(linked):
    r = await linked.post(
        "/settings/presets",
        data={
            "sport": "Run",
            "names": "\u200bTempo\n Long\u2060 run \nTempo\ufeff",
            "csrf": csrf(linked),
        },
    )
    assert r.status_code == 303
    with sync_session() as s:
        assert s.exec(select(User)).one().name_presets["Run"] == ["Tempo", "Long\u2060 run"]


async def test_rotation_counts_the_linked_preset(linked):
    headers = await _headers(linked)
    r = await linked.put(
        f"{API}/rotation/rules",
        headers=headers,
        json={"days": [["Back & Bis", "Planks & Abs"], ["Chest & Tris", "Leg Day"]]},
    )
    assert r.status_code == 200, r.text
    # Yesterday's "Morning Activity": named like nothing, so nothing done and a rename offered.
    y = (await linked.get(f"{API}/rotation", headers=headers)).json()["yesterday"]
    assert y["rotation_day"] is None and y["activities"][0]["generic_name"] is True
    page = (await linked.get("/rotation")).text
    assert 'aria-label="Rename Morning Activity with a preset"' in page
    # Linked to Leg Day, though its name says otherwise (say, renamed on Strava since).
    with sync_session() as s:
        row = s.get(type(_activity(2)), _activity(2).id)
        assert row is not None
        row.preset_name = "Leg Day"
        s.add(row)
        s.commit()
    body = (await linked.get(f"{API}/rotation", headers=headers)).json()
    y = body["yesterday"]
    assert (y["rotation_day"], y["done"]) == (2, ["Leg Day"])
    assert y["activities"][0]["workout"] == "Leg Day"
    assert y["activities"][0]["preset_name"] == "Leg Day"
    assert body["today"]["rotation_day"] == 1
