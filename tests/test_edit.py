"""Editing activities on Strava (sport type, gear, description, flags): API and GUI."""

import pytest
from sqlmodel import select
from stravalib import exc

from app.core.db import sync_session
from app.core.version import get_version
from app.models import User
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


def _allow_gear_removal() -> None:
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.allow_gear_removal = True
        s.add(user)
        s.commit()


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


async def test_removing_gear_is_off_until_allowed(linked, fake):
    _allow_edits()
    fake.detail_extra = {"gear_id": "g1"}
    url, headers = f"{API}/activities/{_activity(2).id}", await _headers(linked)
    r = await linked.patch(url, headers=headers, json={"gear_id": None})
    assert r.status_code == 422 and "remove_gear" in r.json()["detail"]
    r = await linked.patch(url, headers=headers, json={"remove_gear": True})
    assert r.status_code == 403 and "turned off" in r.json()["detail"]
    r = await linked.patch(url, headers=headers, json={"remove_gear": True, "gear_id": "g2"})
    assert r.status_code == 422
    assert _updates(fake) == [] and _activity(2).gear_id == "g1"


async def test_api_edit_removes_gear_and_replaces_the_description(linked, fake):
    _allow_edits()
    _allow_gear_removal()
    fake.detail_extra = {"description": f"Old words\n\n{NOTE}", "gear_id": "g1"}
    activity = _activity(2)
    r = await linked.patch(
        f"{API}/activities/{activity.id}",
        headers=await _headers(linked),
        json={"remove_gear": True, "description": "New words"},
    )
    assert r.status_code == 200, r.text
    assert _updates(fake)[-1] == {"id": 2, "gear_id": "none", "description": f"New words\n\n{NOTE}"}
    assert _activity(2).gear_id is None


async def test_api_edits_an_activity_without_gear(linked, fake):
    _allow_edits()
    _allow_gear_removal()
    fake.activities[0]["gear_id"] = None  # none on Strava
    with sync_session() as s:  # gear_id not sent and none stored must not count as "unchanged"
        row = s.get(type(_activity(2)), _activity(2).id)
        assert row is not None
        row.gear_id = None
        s.add(row)
        s.commit()
    url, headers = f"{API}/activities/{_activity(2).id}", await _headers(linked)
    r = await linked.patch(url, headers=headers, json={"commute": True})
    assert r.status_code == 200, r.text
    assert _updates(fake)[-1] == {"id": 2, "commute": True, "description": NOTE}
    r = await linked.patch(url, headers=headers, json={"remove_gear": True})
    assert r.status_code == 200, r.text
    assert "gear_id" not in _updates(fake)[-1]  # none on Strava either: nothing to remove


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
    assert "Remove gear" not in r.text and "first allow it" in r.text

    r = await linked.post(
        f"/activities/{activity.id}/edit",
        data={
            "sport_type": "Run",
            "gear_id": "g2",
            "has_description": "true",
            "description": "Hilly\r\nand windy",
            "trainer": "true",
            "csrf": csrf(linked),
        },
    )
    assert r.status_code == 303 and r.headers["location"].endswith("msg=edited")
    assert _updates(fake)[-1] == {
        "id": 2,
        "gear_id": "g2",
        "trainer": True,
        "description": f"Hilly\nand windy\n\n{NOTE}",
    }
    stored = _activity(2)
    assert stored.gear_id == "g2" and stored.trainer is True


async def test_gui_keeps_gear_it_has_not_fetched(linked, fake):
    """The activity's gear is the selected option even when it isn't stored here, so saving
    other changes never sends "no gear"."""
    _allow_edits()
    fake.detail_extra = {"gear_id": "g777"}
    activity = _activity(2)
    with sync_session() as s:
        row = s.get(type(activity), activity.id)
        row.gear_id = "g777"
        s.add(row)
        s.commit()
    r = await linked.get(f"/activities/{activity.id}/edit")
    assert '<option value="g777" selected>g777</option>' in r.text
    assert "No gear" not in r.text
    r = await linked.post(
        f"/activities/{activity.id}/edit",
        data={"sport_type": "Run", "gear_id": "g777", "commute": "true", "csrf": csrf(linked)},
    )
    assert r.status_code == 303
    assert "gear_id" not in _updates(fake)[-1]


async def test_gui_removes_gear_only_when_allowed(linked, fake):
    _allow_edits()
    fake.detail_extra = {"gear_id": "g1"}
    activity = _activity(2)
    data = {"sport_type": "Run", "gear_id": "none", "csrf": csrf(linked)}
    r = await linked.post(f"/activities/{activity.id}/edit", data=data)
    assert r.status_code == 400 and "turned off" in r.text and _updates(fake) == []

    r = await linked.post(
        "/settings/strava-edits", data={"allow_gear_removal": "true", "csrf": csrf(linked)}
    )
    assert r.headers["location"].endswith("#strava-edits")
    assert "Remove gear</option>" in (await linked.get(f"/activities/{activity.id}/edit")).text
    r = await linked.post(f"/activities/{activity.id}/edit", data=data)
    assert r.status_code == 303 and _updates(fake)[-1]["gear_id"] == "none"
    assert _activity(2).gear_id is None
    # The API can't turn the protection off by itself.
    r = await linked.patch(
        f"{API}/users/me/preferences",
        headers=await _headers(linked),
        json={"allow_gear_removal": False},
    )
    assert r.json()["allow_gear_removal"] is True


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


# --- Dry runs (a sample notification's buttons, #66) -------------------------------------------


def _strava_calls(fake: FakeStrava) -> list[str]:
    """Calls a real edit makes: the activity, the update, and its gear fetched again after."""
    return [c[0] for c in fake.calls if c[0] in ("get_activity", "update_activity", "get_gear")]


async def test_a_dry_run_edit_answers_as_it_would_and_changes_nothing(linked, fake):
    _allow_edits()
    activity = _activity(2)
    headers = await _headers(linked)
    asked = len(_strava_calls(fake))
    r = await linked.patch(
        f"{API}/activities/{activity.id}?dry_run=true",
        headers=headers,
        json={"gear_id": "g2", "sport_type": "TrailRun", "commute": True},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["gear_id"], body["sport_type"], body["commute"]) == ("g2", "TrailRun", True)
    assert body["description"] == NOTE

    # Removing gear (allowed), as a dry run: no gear in the answer, the real one kept.
    _allow_gear_removal()
    r = await linked.patch(
        f"{API}/activities/{activity.id}?dry_run=true",
        headers=headers,
        json={"remove_gear": True},
    )
    assert r.status_code == 200 and r.json()["gear_id"] is None

    after = _activity(2)
    assert (after.gear_id, after.sport_type, after.commute) == (
        activity.gear_id,
        activity.sport_type,
        activity.commute,
    )
    assert len(_strava_calls(fake)) == asked  # Strava never asked, no gear fetched again


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"gear_id": "nope"}, 422),  # not theirs
        ({"sport_type": "Teleport"}, 422),
        ({"remove_gear": True}, 403),  # not allowed in Settings
        ({}, 422),  # nothing to change
    ],
)
async def test_a_dry_run_edit_refuses_as_the_real_one(linked, fake, body, code):
    _allow_edits()
    activity = _activity(2)
    url = f"{API}/activities/{activity.id}"
    headers = await _headers(linked)
    real = await linked.patch(url, headers=headers, json=body)
    dry = await linked.patch(f"{url}?dry_run=true", headers=headers, json=body)
    assert (real.status_code, real.json()) == (dry.status_code, dry.json())
    assert dry.status_code == code


async def test_a_dry_run_edit_needs_the_write_permission(linked, fake):
    r = await linked.patch(
        f"{API}/activities/{_activity(2).id}?dry_run=true",
        headers=await _headers(linked),
        json={"commute": True},
    )
    assert r.status_code == 403 and "activity:write" in r.json()["detail"]


async def test_a_nul_in_a_description_never_reaches_strava(linked, fake):
    """Postgres can't store one, so Strava would have changed and our copy not."""
    _allow_edits()
    url = f"{API}/activities/{_activity(2).id}"
    r = await linked.patch(url, headers=await _headers(linked), json={"description": "a\0b"})
    assert r.status_code == 422 and "NUL" in r.json()["detail"]
    assert not _updates(fake)
