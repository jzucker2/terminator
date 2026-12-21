"""Local gear fields (active, running, local default), all gear from the athlete profile, and
the Gear page's columns, filters and bulk changes."""

import re

import pytest
from requests import ConnectionError as RequestsConnectionError
from sqlmodel import select

from app.core.db import sync_session
from app.models import StravaActivity, StravaGear
from app.services import strava
from app.worker import jobs
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_rename import _activity
from tests.test_strava import _link
from tests.test_web import csrf, link_strava, signup

GEAR = "/api/v1/gear"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=3, gear_id="g1"),
            make_activity(2, days_ago=2, gear_id="b1", sport_type="Ride", type="Ride"),
            make_activity(3, days_ago=1, gear_id="g2"),
        ]
    )
    f.gear = {
        "g1": make_gear("g1", name="Daily trainers", primary=True),
        "g2": make_gear("g2", name="Racers"),
        "b1": make_gear("b1", name="Road bike", primary=True),
        # On the profile only: no synced activity uses these.
        "g3": make_gear("g3", name="New pair, unworn"),
        "g4": make_gear("g4", name="Old pair", retired=True),
    }
    f.athlete_shoes = [
        {"id": "g1", "name": "Daily trainers", "primary": True, "distance": 1000.0},
        {"id": "g2", "name": "Racers", "primary": False, "distance": 2000.0},
        {"id": "g3", "name": "New pair, unworn", "primary": False, "distance": 0},
        {"id": "g4", "name": "Old pair", "primary": False, "distance": 9, "retired": True},
    ]
    f.athlete_bikes = [{"id": "b1", "name": "Road bike", "primary": True, "distance": 5.0}]
    monkeypatch.setattr(strava, "new_client", f)
    return f


def _gear(strava_id: str) -> StravaGear:
    with sync_session() as session:
        row = session.exec(select(StravaGear).where(StravaGear.strava_id == strava_id)).one()
        session.expunge(row)
        return row


async def _items(client, headers, **params) -> dict[str, dict]:
    r = await client.get(GEAR, headers=headers, params=params)
    assert r.status_code == 200
    return {g["strava_id"]: g for g in r.json()}


# --- Sync -----------------------------------------------------------------------------


async def test_sync_stores_all_profile_gear_with_retired(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    items = await _items(client, auth_headers)
    assert set(items) == {"g1", "g2", "g3", "g4", "b1"}  # unused gear too
    assert items["g3"]["activity_count"] == 0 and items["g3"]["active"] is True
    # Strava's "retired" (which stravalib's model drops) is kept, and makes it not active.
    assert (items["g4"]["retired"], items["g4"]["active"], items["g4"]["is_active"]) == (
        True,
        False,
        None,
    )
    assert _gear("g4").raw["retired"] is True
    assert items["g1"]["running"] is True and items["b1"]["running"] is False  # guessed

    # A default changed on Strava (and a rename) shows after the next sync, without a full
    # fetch of that gear; our own fields stay as they were.
    await client.patch(f"{GEAR}/g2", json={"is_running": False}, headers=auth_headers)
    fake.athlete_shoes[0]["primary"] = False
    fake.athlete_shoes[1] |= {"primary": True, "name": "Racers v2"}
    fake.activities = []
    fake.calls.clear()
    jobs.sync_strava_activities(str(_activity(1).user_id))
    assert not [c for c in fake.calls if c[0] == "get_gear"]
    assert (_gear("g1").primary, _gear("g2").primary, _gear("g2").name) == (
        False,
        True,
        "Racers v2",
    )
    assert _gear("g2").is_running is False


async def test_profile_failure_never_fails_the_sync(client, auth_headers, fake):
    fake.athlete_error = RequestsConnectionError("down")
    body = await _link(client, auth_headers, fake)
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["status"] == "finished" and r.json()["result"]["gear"] == 3
    assert set(await _items(client, auth_headers)) == {"g1", "g2", "b1"}


# --- API ------------------------------------------------------------------------------


async def test_local_fields_filters_and_defaults(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    assert set(await _items(client, auth_headers, active=False)) == {"g4"}
    assert set(await _items(client, auth_headers, running=True, active=True)) == {
        "g1",
        "g2",
        "g3",
    }

    r = await client.patch(
        f"{GEAR}/g4", json={"is_active": True, "is_running": False}, headers=auth_headers
    )
    assert (r.json()["active"], r.json()["running"]) == (True, False)
    r = await client.patch(f"{GEAR}/g4", json={"is_active": None}, headers=auth_headers)
    assert (r.json()["is_active"], r.json()["active"], r.json()["is_running"]) == (
        None,
        False,  # follows Strava again: retired
        False,  # untouched
    )
    r = await client.patch(f"{GEAR}/nope", json={"is_active": False}, headers=auth_headers)
    assert r.status_code == 404

    # Defaults: Strava's primary, until a local default of that kind replaces it.
    r = await client.get(f"{GEAR}/default", headers=auth_headers)
    assert (r.json()["shoe"]["strava_id"], r.json()["bike"]["strava_id"]) == ("g1", "b1")
    await client.patch(f"{GEAR}/g2", json={"local_default": True}, headers=auth_headers)
    await client.patch(f"{GEAR}/g3", json={"local_default": True}, headers=auth_headers)
    items = await _items(client, auth_headers)
    assert [g for g, v in items.items() if v["local_default"]] == ["g3"]  # one per kind
    assert {g for g, v in items.items() if v["default"]} == {"b1", "g3"}
    assert items["g1"]["primary"] is True and items["g1"]["default"] is False
    assert set(await _items(client, auth_headers, default=True)) == {"b1", "g3"}
    r = await client.get(f"{GEAR}/default", headers=auth_headers)
    assert (r.json()["shoe"]["strava_id"], r.json()["bike"]["strava_id"]) == ("g3", "b1")
    await client.patch(f"{GEAR}/g3", json={"local_default": False}, headers=auth_headers)
    r = await client.get(f"{GEAR}/default", headers=auth_headers)
    assert r.json()["shoe"]["strava_id"] == "g1"  # Strava's again

    # A sync changes none of our fields.
    await client.patch(f"{GEAR}/b1", json={"local_default": True}, headers=auth_headers)
    jobs.sync_strava_activities(str(_activity(1).user_id), full=True)
    assert (_gear("b1").local_default, _gear("g4").is_running) == (True, False)


async def test_bulk_update(client, auth_headers, fake):
    await _link(client, auth_headers, fake)
    r = await client.patch(
        GEAR,
        json={"gear_ids": ["g1", "g2", "someone-elses"], "is_active": False},
        headers=auth_headers,
    )
    assert r.json() == {"updated": 2}
    assert set(await _items(client, auth_headers, active=False)) == {"g1", "g2", "g4"}
    r = await client.patch(GEAR, json={"gear_ids": []}, headers=auth_headers)
    assert r.status_code == 422


# --- GUI ------------------------------------------------------------------------------


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


def _names(page: str) -> list[str]:
    return re.findall(r'<td><a href="/gear/[^"]+">([^<]+)</a></td>', page)


async def test_gear_page_hides_inactive_and_bulk_marks(linked):
    page = (await linked.get("/gear")).text
    assert "Old pair" not in _names(page) and "1 not active hidden" in page
    # Per table, a header checkbox that app.js shows (it needs JavaScript).
    assert '<input type="checkbox" class="select-all" aria-label="Select all shoes" hidden>' in page
    assert "New pair, unworn" in _names(page)
    assert "Old pair" in _names((await linked.get("/gear?show=all")).text)
    assert _names((await linked.get("/gear?show=inactive")).text) == ["Old pair"]

    r = await linked.post(
        "/gear/bulk",
        data={
            "csrf": csrf(linked),
            "action": "inactive",
            "gear_id": ["g2", "g3"],
            "next": "/gear?show=all",
        },
    )
    assert r.headers["location"] == "/gear?show=all&msg=gear_updated"
    page = (await linked.get("/gear")).text
    assert "Racers" not in _names(page) and "3 not active hidden" in page

    r = await linked.post("/gear/bulk", data={"csrf": csrf(linked), "action": "active"})
    assert r.headers["location"] == "/gear?msg=gear_none_selected"
    r = await linked.post("/gear/bulk", data={"action": "inactive", "gear_id": ["g1"]})
    assert r.status_code == 403  # CSRF


async def test_local_default_is_explained_everywhere(linked):
    page = (await linked.get("/gear/g2")).text
    assert "Make this the local default" in page
    assert "used only in this app" in page and "Strava keeps its own" in page
    assert "Daily trainers</a> (Strava&#39;s default)" in page
    assert 'data-confirm="Make Racers the local default?" data-confirm-plain' in page

    r = await linked.post("/gear/g2/default", data={"csrf": csrf(linked), "make": "true"})
    assert r.headers["location"] == "/gear/g2?msg=local_default_set"
    page = (await linked.get(r.headers["location"])).text
    assert "Strava&#39;s own default hasn&#39;t changed" in page  # the banner
    assert "This is your <strong>local default</strong> for shoes" in page
    assert "Local default</span>" in page and "Stop using as local default" in page
    assert 'data-confirm="Stop using Racers as the local default?"' in page
    assert "Daily trainers, your default on Strava, becomes the default shoe here again." in page

    gear_page = (await linked.get("/gear")).text
    assert "Local defaults in use" in gear_page
    assert 'href="/gear/g2">Racers</a> (shoes)' in gear_page
    # Strava's default is still shown, marked as overridden here.
    assert ">Strava default</span>" in gear_page

    r = await linked.post("/gear/g2/default", data={"csrf": csrf(linked), "make": "false"})
    assert r.headers["location"] == "/gear/g2?msg=local_default_cleared"
    assert "Local defaults in use" not in (await linked.get("/gear")).text


async def test_gear_settings_form(linked):
    r = await linked.post(
        "/gear/b1/settings",
        data={"csrf": csrf(linked), "is_active": "no", "is_running": "yes"},
    )
    assert r.headers["location"] == "/gear/b1?msg=gear_updated"
    assert (_gear("b1").is_active, _gear("b1").is_running) == (False, True)
    await linked.post(
        "/gear/b1/settings",
        data={"csrf": csrf(linked), "is_active": "follow", "is_running": "auto"},
    )
    assert (_gear("b1").is_active, _gear("b1").is_running) == (None, None)
    r = await linked.post("/gear/nope/settings", data={"csrf": csrf(linked)})
    assert r.status_code == 404


async def test_edit_dialog_offers_active_gear_defaults_first(linked):
    await linked.post(
        "/gear/bulk", data={"csrf": csrf(linked), "action": "inactive", "gear_id": ["g1"]}
    )
    # Activity 1 uses g1, now not active: still offered (and selected), marked.
    page = (await linked.get(f"/activities/{_activity(1).id}/edit")).text
    options = re.findall(r'<option value="([gb]\d)"[^>]*>([^<]+)</option>', page)
    # A run: running gear first, the default (its own, though not active) first among it.
    assert options == [
        ("g1", "Daily trainers (default) (not active)"),
        ("g2", "Racers"),
        ("g3", "New pair, unworn"),
        ("b1", "Road bike (default)"),
    ]  # g4, retired on Strava, isn't offered
    assert "Only active gear is listed" in page
    # A ride: the default bike first; g1 isn't active and isn't its gear.
    ride = (await linked.get(f"/activities/{_activity(2).id}/edit")).text
    options = re.findall(r'<option value="([gb]\d)"[^>]*>([^<]+)</option>', ride)
    assert [v for v, _ in options] == ["b1", "g2", "g3"]
    # A walk isn't a run, but is done in shoes: they come before the default bike.
    with sync_session() as session:
        walk = session.get(StravaActivity, _activity(1).id)
        assert walk is not None
        walk.sport_type = "Walk"
        session.add(walk)
        session.commit()
    page = (await linked.get(f"/activities/{_activity(1).id}/edit")).text
    options = re.findall(r'<option value="([gb]\d)"[^>]*>([^<]+)</option>', page)
    assert [v for v, _ in options] == ["g1", "g2", "g3", "b1"]


async def test_gear_columns(linked, auth_headers):
    page = (await linked.get("/gear")).text
    head = page.split("<thead>", 1)[1].split("</thead>", 1)[0]
    assert re.sub(r"<[^>]+>", " ", head).split() == [
        "Select", "Name", "Make", "and", "model", "Strava", "distance", "Activities",
        "Last", "used", "Status", "Default",
    ]  # fmt: skip
    r = await linked.post(
        "/gear/columns",
        data={
            "csrf": csrf(linked),
            "column": ["active", "running", "activities"],
            "next": "/gear?show=all",
        },
    )
    assert r.headers["location"] == "/gear?show=all&msg=columns_saved"
    page = (await linked.get("/gear")).text
    head = page.split("<thead>", 1)[1].split("</thead>", 1)[0]
    assert re.sub(r"<[^>]+>", " ", head).split() == [
        "Select", "Name", "Active", "Running", "Activities", "Status", "Default",
    ]  # fmt: skip
    # Both follow Strava until set here: active unless retired.
    assert page.count('Yes <span class="muted">(auto)</span>') >= 2
    await linked.post("/gear/columns", data={"csrf": csrf(linked), "reset": "true"})
    assert "Make and model" in (await linked.get("/gear")).text


async def test_gear_columns_through_the_api(client, auth_headers):
    me = (await client.get("/api/v1/users/me", headers=auth_headers)).json()
    assert me["gear_columns"] == ["make_model", "strava_distance", "activities", "last_used"]
    r = await client.patch(
        "/api/v1/users/me/preferences",
        json={"gear_columns": ["description"]},
        headers=auth_headers,
    )
    assert r.json()["gear_columns"] == ["description"]
    assert r.json()["activity_columns"][0] == "date"  # untouched


def _tinted(page: str) -> list[str]:
    """The ids of the gear rows tinted as the default of their kind."""
    return re.findall(r'<tr class="default-row">\s*<td><input [^>]*value="([^"]+)"', page)


async def test_local_default_from_the_gear_list(linked):
    page = (await linked.get("/gear")).text
    assert _tinted(page) == ["b1", "g1"]  # Strava's default bike and shoe
    row = page.split('<td><a href="/gear/g2">Racers</a></td>', 1)[1].split("</tr>", 1)[0]
    assert 'formaction="/gear/g2/default" name="make" value="true"' in row
    assert "Make default" in row
    # Changing the default asks first, saying what it replaces (and that Strava keeps its own).
    assert 'data-confirm="Make Racers the local default?" data-confirm-plain' in row
    assert "It replaces Daily trainers (your default on Strava) in this app." in row
    # Strava's default, in effect: nothing to make.
    trainers = page.split('<td><a href="/gear/g1">Daily trainers</a></td>', 1)[1].split("</tr>", 1)[
        0
    ]
    assert "formaction" not in trainers

    # The row buttons post the whole bulk form (checkboxes too) and come back to the list.
    r = await linked.post(
        "/gear/g2/default",
        data={
            "csrf": csrf(linked),
            "make": "true",
            "next": "/gear?show=all",
            "gear_id": ["g3"],
        },
    )
    assert r.headers["location"] == "/gear?show=all&msg=local_default_set"
    assert (_gear("g2").local_default, _gear("g3").is_active) == (True, None)
    page = (await linked.get("/gear")).text
    row = page.split('<td><a href="/gear/g2">Racers</a></td>', 1)[1].split("</tr>", 1)[0]
    assert "Local default</span>" in row and 'name="make" value="false"' in row
    assert 'data-confirm="Stop using Racers as the local default?"' in row
    assert _tinted(page) == ["b1", "g2"]  # the local default shoe replaces Strava's
    assert "Daily trainers, your default on Strava, becomes the default shoe here again." in row
    trainers = page.split('<td><a href="/gear/g1">Daily trainers</a></td>', 1)[1].split("</tr>", 1)[
        0
    ]
    assert ">Strava default</span>" in trainers and "Make default" in trainers


async def test_gear_pages_show_the_kind_s_icon(linked):
    page = (await linked.get("/gear")).text
    headings = re.findall(r"<h2>(.*?)</h2>", page)
    shoes = next(h for h in headings if h.endswith("Shoes"))
    bikes = next(h for h in headings if h.endswith("Bikes"))
    assert '#shoe"/></svg>' in shoes and '#ride"/></svg>' in bikes
    item = (await linked.get("/gear/g2")).text
    assert '#shoe"/></svg>shoe' in item.split('<p class="muted">', 1)[1].split("</p>", 1)[0]
    # An activity's page shows its gear with the gear's icon.
    page = (await linked.get("/activities")).text
    run = re.search(r'<a href="/activities/([0-9a-f-]{36})">[^<]*</a>', page)
    assert run
    page = (await linked.get(f"/activities/{run.group(1)}")).text
    gear = page.split("<dt>Gear</dt>", 1)[1].split("</dd>", 1)[0]
    assert re.search(r'#(shoe|ride)"/></svg>', gear)


async def test_gear_clear_filters_greys_out_until_a_filter_is_set(client, fake):
    from tests.test_web import DISABLED_CLEAR

    await signup(client)
    await link_strava(client)
    page = (await client.get("/gear")).text
    assert f"{DISABLED_CLEAR}Clear filters</span>" in page
    page = (await client.get("/gear?show=all")).text
    assert '<a class="button small secondary" href="/gear">Clear filters</a>' in page
