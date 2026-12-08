"""Editing activities on Strava (sport type, gear, description, flags): API and GUI."""

import pytest
from stravalib import exc

from app.core.version import get_version
from app.services import strava
from tests.fakes import FakeStrava, make_activity, make_gear
from tests.test_rename import _activity, _allow_edits, _updates
from tests.test_web import csrf, link_strava, signup

API = "/api/v1"
PASSWORD = "hunter2hunter2"
NOTE = f"Updated by terminator v{get_version()}"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(2, days_ago=1, name="Morning Run", gear_id="g1"),
            make_activity(3, days_ago=3, name="Easy Run", gear_id="g2"),  # so g2 is stored
        ]
    )
    f.gear = {"g1": make_gear("g1", name="Old pair"), "g2": make_gear("g2", name="New pair")}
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


async def test_api_edit_sends_only_changes(linked, fake):
    _allow_edits()
    fake.detail_extra = {"description": "Felt good", "gear_id": "g1"}
    activity = _activity(2)
    r = await linked.patch(
        f"{API}/activities/{activity.id}",
        headers=await _headers(linked),
        json={"sport_type": "TrailRun", "gear_id": "g2", "commute": True, "trainer": False},
    )
    assert r.status_code == 200, r.text
    # trainer was already false, so it isn't sent; our note is added to the kept description.
    assert _updates(fake) == [
        {
            "id": 2,
            "sport_type": "TrailRun",
            "gear_id": "g2",
            "commute": True,
            "description": f"Felt good\n\n{NOTE}",
        }
    ]
    body = r.json()
    assert (body["sport_type"], body["gear_id"], body["commute"]) == ("TrailRun", "g2", True)
    assert body["raw"]["description"] == f"Felt good\n\n{NOTE}"


async def test_api_edit_removes_gear_and_replaces_the_description(linked, fake):
    _allow_edits()
    fake.detail_extra = {"description": f"Old words\n\n{NOTE}", "gear_id": "g1"}
    activity = _activity(2)
    r = await linked.patch(
        f"{API}/activities/{activity.id}",
        headers=await _headers(linked),
        json={"gear_id": None, "description": "New words"},
    )
    assert r.status_code == 200, r.text
    assert _updates(fake)[-1] == {"id": 2, "gear_id": "none", "description": f"New words\n\n{NOTE}"}
    assert _activity(2).gear_id is None


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({}, "Nothing to change."),
        ({"sport_type": "Quidditch"}, "That isn't one of Strava's sport types."),
        ({"gear_id": "g999"}, "That isn't one of your shoes or bikes."),
    ],
)
async def test_api_edit_checks_the_changes(linked, fake, body, detail):
    _allow_edits()
    r = await linked.patch(
        f"{API}/activities/{_activity(2).id}", headers=await _headers(linked), json=body
    )
    assert (r.status_code, r.json()["detail"]) == (422, detail)
    assert _updates(fake) == []


async def test_api_edit_needs_the_write_permission(linked, fake):
    r = await linked.patch(
        f"{API}/activities/{_activity(2).id}",
        headers=await _headers(linked),
        json={"commute": True},
    )
    assert r.status_code == 403 and _updates(fake) == []


async def test_a_refused_edit_changes_nothing_here(linked, fake):
    _allow_edits()
    fake.update_error = exc.Fault("boom")
    r = await linked.patch(
        f"{API}/activities/{_activity(2).id}",
        headers=await _headers(linked),
        json={"sport_type": "Walk"},
    )
    assert r.status_code == 502 and _activity(2).sport_type == "Run"


async def test_gui_edit_dialog_and_save(linked, fake):
    _allow_edits()
    fake.detail_extra = {"description": f"Hilly\n\n{NOTE}", "gear_id": "g1"}
    activity = _activity(2)
    page = (await linked.get(f"/activities/{activity.id}")).text
    assert f'hx-get="/activities/{activity.id}/edit"' in page

    r = await linked.get(f"/activities/{activity.id}/edit", headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith("<dialog")
    assert ">Hilly</textarea>" in r.text  # fetched from Strava, our note taken off
    assert '<option value="g1" selected>Old pair</option>' in r.text
    assert '<option value="Run" selected>Run</option>' in r.text

    r = await linked.post(
        f"/activities/{activity.id}/edit",
        data={
            "sport_type": "Run",
            "gear_id": "",
            "has_description": "true",
            "description": "Hilly\r\nand windy",
            "trainer": "true",
            "csrf": csrf(linked),
        },
    )
    assert r.status_code == 303 and r.headers["location"].endswith("msg=edited")
    assert _updates(fake)[-1] == {
        "id": 2,
        "gear_id": "none",
        "trainer": True,
        "description": f"Hilly\nand windy\n\n{NOTE}",
    }
    stored = _activity(2)
    assert stored.gear_id is None and stored.trainer is True


async def test_gui_edit_without_a_description_keeps_it(linked, fake):
    _allow_edits()
    fake.detail_extra = {"description": "Keep me", "gear_id": "g1"}
    activity = _activity(2)
    fake.missing.add(2)  # Strava can't be asked for the description...
    r = await linked.get(f"/activities/{activity.id}/edit")
    assert "couldn't be loaded" in r.text and 'name="description"' not in r.text
    fake.missing.discard(2)
    r = await linked.post(
        f"/activities/{activity.id}/edit",
        data={"sport_type": "Run", "gear_id": "g1", "commute": "true", "csrf": csrf(linked)},
    )
    assert r.status_code == 303
    assert _updates(fake)[-1] == {"id": 2, "commute": True, "description": f"Keep me\n\n{NOTE}"}


async def test_gui_edit_without_permission_says_how(linked, fake):
    r = await linked.get(f"/activities/{_activity(2).id}/edit")
    assert "Allow editing" in r.text and "disabled>Save on Strava" in r.text
