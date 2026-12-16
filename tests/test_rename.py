"""Renaming activities from the GUI (on Strava and here, or here only) and name presets."""

from urllib.parse import parse_qs, urlparse

import pytest
from sqlmodel import select
from stravalib import exc

from app.core.db import sync_session
from app.core.version import get_version
from app.models import StravaAccount, StravaActivity, User
from app.services import names, presets, strava
from tests.fakes import FakeStrava, make_activity
from tests.test_web import csrf, link_strava, signup


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=2, sport_type="Workout", type="Workout", name="Workout"),
            make_activity(2, days_ago=1, name="Morning Run"),
        ]
    )
    monkeypatch.setattr(strava, "new_client", f)
    return f


def _activity(strava_id: int) -> StravaActivity:
    with sync_session() as s:
        return s.exec(select(StravaActivity).where(StravaActivity.strava_id == strava_id)).one()


def _allow_edits() -> None:
    with sync_session() as s:
        account = s.exec(select(StravaAccount)).one()
        account.scope = "read,activity:read_all,activity:write"
        s.add(account)
        s.commit()


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


def _updates(fake: FakeStrava) -> list[dict]:
    return [c[1] for c in fake.calls if c[0] == "update_activity"]


# --- The description note ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, "Updated by terminator v1.2.3"),
        ("", "Updated by terminator v1.2.3"),
        ("Felt good", "Felt good\n\nUpdated by terminator v1.2.3"),
        ("Felt good\n\nUpdated by terminator v0.6.0", "Felt good\n\nUpdated by terminator v1.2.3"),
        ("Updated by terminator v0.6.0\n", "Updated by terminator v1.2.3"),
        # Only our note at the very end is replaced; the words elsewhere are the user's.
        (
            "Updated by terminator v0.1.0 was a lie\nok",
            "Updated by terminator v0.1.0 was a lie\nok\n\nUpdated by terminator v1.2.3",
        ),
    ],
)
def test_note_is_added_once(before, after):
    assert strava.with_note(before, "1.2.3") == after


# --- Renaming -----------------------------------------------------------------------------


async def test_rename_on_strava_and_here(linked, fake):
    _allow_edits()
    fake.detail_extra = {"description": "Felt good"}
    activity = _activity(2)
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "  Easy   miles ", "where": "strava", "csrf": csrf(linked)},
    )
    assert r.headers["location"] == f"/activities/{activity.id}?msg=renamed"
    assert _updates(fake) == [
        {
            "id": 2,
            "name": "Easy miles",
            "description": f"Felt good\n\nUpdated by terminator v{get_version()}",
        }
    ]
    stored = _activity(2)
    assert stored.name == "Easy miles" and stored.local_name is None
    assert stored.raw["description"].endswith(f"v{get_version()}")
    page = await linked.get(f"/activities/{activity.id}")
    assert "Easy miles" in page.text and "Updated by terminator" in page.text


async def test_strava_is_the_default(linked, fake):
    _allow_edits()
    activity = _activity(2)
    await linked.post(
        f"/activities/{activity.id}/rename", data={"name": "Tempo", "csrf": csrf(linked)}
    )
    assert _updates(fake)[0]["name"] == "Tempo"


async def test_rename_here_only_survives_syncs(linked, fake):
    activity = _activity(2)
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "Mine", "where": "local", "csrf": csrf(linked)},
    )
    assert r.headers["location"] == f"/activities/{activity.id}?msg=renamed_here"
    assert _updates(fake) == []
    page = await linked.get(f"/activities/{activity.id}")
    assert "Mine" in page.text and "On Strava it" in page.text

    # A full sync rewrites Strava's fields, but not the local name.
    await linked.post("/integrations/strava/sync", data={"csrf": csrf(linked), "full": "true"})
    stored = _activity(2)
    assert stored.name == "Morning Run" and stored.local_name == "Mine"
    assert "Mine" in (await linked.get("/activities")).text

    # Giving Strava's name back clears it; renaming on Strava clears it too.
    await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "Morning Run", "where": "local", "csrf": csrf(linked)},
    )
    assert _activity(2).local_name is None
    await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "Mine", "where": "local", "csrf": csrf(linked)},
    )
    _allow_edits()
    await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "Ours", "where": "strava", "csrf": csrf(linked)},
    )
    stored = _activity(2)
    assert stored.name == "Ours" and stored.local_name is None


async def test_renaming_on_strava_needs_the_write_scope(linked, fake):
    activity = _activity(2)
    r = await linked.get(f"/activities/{activity.id}/rename")
    assert "Allow editing" in r.text
    assert 'value="strava" disabled' in r.text and 'value="local" checked' in r.text

    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "X", "where": "strava", "csrf": csrf(linked)},
    )
    assert r.headers["location"].endswith("msg=edit_scope")
    assert _updates(fake) == [] and _activity(2).name == "Morning Run"


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (exc.ObjectNotFound("Not Found"), "edit_not_found"),
        (exc.AccessUnauthorized("Unauthorized"), "edit_refused"),
        (exc.Fault("500 Server Error"), "edit_failed"),
    ],
)
async def test_strava_errors_change_nothing(linked, fake, error, code):
    _allow_edits()
    fake.update_error = error
    activity = _activity(2)
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "X", "where": "strava", "csrf": csrf(linked)},
    )
    assert r.headers["location"].endswith(f"msg={code}")
    assert _activity(2).name == "Morning Run"


# Names with nothing visible: refused as blank, in the API and the GUI.
BLANK_NAMES = (
    "",
    "   ",
    "\t\n",
    "\u200b",
    "\ufeff \u200b",
    "\u200b\u2060\x00",
    "\u202e\u2066\u061c",  # a bidi override, an isolate, the Arabic letter mark
    "\U000e0067\U000e007f",  # tag characters with no flag
)
FAMILY = "\U0001f468\u200d\U0001f469\u200d\U0001f467"  # one emoji, held by zero-width joiners
# Scotland's flag: a black flag, then tag characters (format characters) ending in a cancel tag.
SCOTLAND = "\U0001f3f4\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"
SCOTLAND_VS = SCOTLAND.replace("\U0001f3f4", "\U0001f3f4\ufe0f")


@pytest.mark.parametrize(
    ("given", "tidied"),
    [
        ("  Morning   Run  ", "Morning Run"),
        ("Morning Run\n", "Morning Run"),
        ("Tempo\t\tintervals", "Tempo intervals"),
        ("\ufeffLong run\u200b", "Long run"),  # a BOM and a zero-width space at the ends
        ("Run \u200b ", "Run"),
        ("Hill\x00 repeats\x07", "Hill repeats"),  # control characters, anywhere
        (f"{FAMILY} Park run", f"{FAMILY} Park run"),  # joiners inside are kept
        (f"Park run {SCOTLAND}", f"Park run {SCOTLAND}"),  # a flag ending in tag characters
        (f"Park run {SCOTLAND}\u200b ", f"Park run {SCOTLAND}"),
        (f"Run {SCOTLAND_VS}", f"Run {SCOTLAND_VS}"),  # a variation selector before the tags
        (f"{SCOTLAND}", f"{SCOTLAND}"),  # the flag alone is a name
        ("Run \u2764\ufe0f\U000e0067\U000e007f", "Run \u2764\ufe0f"),  # tags after a heart
        ("Easy run\u202c\u2069\u200f", "Easy run"),  # bidi marks at the end
        ("\u2067Easy run", "Easy run"),
        ("Easy run \U000e0067\U000e007f", "Easy run"),  # tags, but no flag before them
        ("\U000e0067\U000e007fEasy run", "Easy run"),
        *((name, "") for name in BLANK_NAMES),
    ],
)
def test_tidy_name(given, tidied):
    assert names.tidy(given) == tidied


async def test_rename_validation_and_ownership(linked, fake, app):
    activity = _activity(2)
    for name in (*BLANK_NAMES, "x" * 256):
        r = await linked.post(
            f"/activities/{activity.id}/rename",
            data={"name": name, "where": "local", "csrf": csrf(linked)},
        )
        assert r.status_code == 400 and "1 to 255" in r.text, repr(name)
    assert _activity(2).local_name is None  # none of them was kept
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "\u200b Easy run \n", "where": "local", "csrf": csrf(linked)},
    )
    assert r.status_code == 303 and _activity(2).local_name == "Easy run"
    r = await linked.post(f"/activities/{activity.id}/rename", data={"name": "X"})
    assert r.status_code == 403  # no CSRF token

    from tests.test_web import other_client

    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        assert (await other.get(f"/activities/{activity.id}/rename")).status_code == 404
        r = await other.post(
            f"/activities/{activity.id}/rename",
            data={"name": "X", "where": "local", "csrf": csrf(other)},
        )
        assert r.status_code == 404
    assert _activity(2).local_name == "Easy run"  # the other user's "X" changed nothing


async def test_dialog_for_htmx_page_without(linked, fake):
    activity = _activity(2)
    r = await linked.get(f"/activities/{activity.id}/rename", headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith("<dialog")
    r = await linked.get(f"/activities/{activity.id}/rename")
    assert "<html" in r.text and 'aria-labelledby="rename-title"' not in r.text


async def test_allowing_edits_relinks_without_a_backfill(linked, fake):
    activity = _activity(2)
    r = await linked.get(f"/integrations/strava/connect?write=true&next=/activities/{activity.id}")
    url = r.headers["location"]
    assert fake.calls[-1][1]["scope"][-1] == "activity:write"
    state = parse_qs(urlparse(url).query)["state"][0]
    fake.calls.clear()
    r = await linked.get(
        "/api/v1/strava/callback",
        params={"code": "abc", "state": state, "scope": "read,activity:read_all,activity:write"},
    )
    assert r.headers["location"] == f"/activities/{activity.id}?msg=strava_relinked"
    syncs = [c for c in fake.calls if c[0] == "get_activities"]
    assert syncs and syncs[0][1]["after"] is not None  # incremental, not a backfill
    with sync_session() as s:
        assert strava.can_write(s.exec(select(StravaAccount)).one())


# --- Presets ------------------------------------------------------------------------------


async def test_preset_buttons_rename_in_one_click(linked, fake):
    workout = _activity(1)
    r = await linked.get(f"/activities/{workout.id}/rename")
    for name in presets.DEFAULT_PRESETS["Workout"]:
        assert f'value="{name.replace("&", "&amp;")}"' in r.text
    r = await linked.post(
        f"/activities/{workout.id}/rename",
        data={"preset": "Leg Day", "name": "", "where": "local", "csrf": csrf(linked)},
    )
    assert r.status_code == 303
    assert _activity(1).local_name == "Leg Day"

    run = _activity(2)
    r = await linked.get(f"/activities/{run.id}/rename")
    assert "Quick names" not in r.text  # runs take a custom name


async def test_editing_presets(linked, fake):
    page = await linked.get("/settings")
    assert "Planks &amp; Abs" in page.text and "the defaults until you change them" in page.text

    r = await linked.post(
        "/settings/presets",
        data={"sport": "Run", "names": "Tempo\n\n  Long   run \nTempo\n", "csrf": csrf(linked)},
    )
    assert r.headers["location"] == "/settings?msg=presets_saved#presets"
    r = await linked.post(
        "/settings/presets", data={"sport": "Workout", "names": "", "csrf": csrf(linked)}
    )
    with sync_session() as s:
        user = s.exec(select(User)).one()
    assert user.name_presets == {"Run": ["Tempo", "Long run"]}

    r = await linked.get(f"/activities/{_activity(2).id}/rename")
    assert 'value="Long run"' in r.text
    r = await linked.get(f"/activities/{_activity(1).id}/rename")
    assert "Quick names" not in r.text

    r = await linked.post(
        "/settings/presets", data={"sport": "Run", "names": "x" * 256, "csrf": csrf(linked)}
    )
    assert r.status_code == 400 and "at most 255" in r.text

    r = await linked.post("/settings/presets/reset", data={"csrf": csrf(linked)})
    assert r.headers["location"] == "/settings?msg=presets_reset#presets"
    with sync_session() as s:
        assert s.exec(select(User)).one().name_presets is None


# --- API ----------------------------------------------------------------------------------


async def _api_link(client, auth_headers) -> None:
    from tests.test_strava import _link

    await _link(client, auth_headers, None)


async def test_api_rename(client, auth_headers, fake):
    await _api_link(client, auth_headers)
    activity = _activity(2)
    url = f"/api/v1/activities/{activity.id}/rename"

    r = await client.post(url, json={"name": "Here only", "strava": False}, headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["local_name"] == "Here only" and r.json()["name"] == "Morning Run"

    r = await client.post(url, json={"name": "Both"}, headers=auth_headers)
    assert r.status_code == 403 and "activity:write" in r.json()["detail"]
    assert _updates(fake) == []

    _allow_edits()
    r = await client.post(url, json={"name": " Both  ways "}, headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "Both ways" and body["local_name"] is None
    assert body["raw"]["description"] == f"Updated by terminator v{get_version()}"

    fake.update_error = exc.RateLimitExceeded("slow down")
    r = await client.post(url, json={"name": "Again"}, headers=auth_headers)
    assert r.status_code == 429


async def test_api_rename_validation_and_ownership(client, auth_headers, fake):
    await _api_link(client, auth_headers)
    url = f"/api/v1/activities/{_activity(2).id}/rename"
    for name in (*BLANK_NAMES, "x" * 256):
        r = await client.post(url, json={"name": name, "strava": False}, headers=auth_headers)
        assert r.status_code == 422, repr(name)
    assert _activity(2).local_name is None  # none of them was kept
    r = await client.post(
        url, json={"name": " Easy run\u200b\t", "strava": False}, headers=auth_headers
    )
    assert r.status_code == 200 and r.json()["local_name"] == "Easy run"
    assert (await client.post(url, json={"name": "X"})).status_code == 401

    await client.post(
        "/api/v1/auth/register", json={"email": "b@example.com", "password": "hunter2hunter2"}
    )
    r = await client.post(
        "/api/v1/auth/login", data={"username": "b@example.com", "password": "hunter2hunter2"}
    )
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.post(url, json={"name": "X", "strava": False}, headers=other)
    assert r.status_code == 404


async def test_api_connect_can_ask_for_write(client, auth_headers, fake):
    await client.get("/api/v1/strava/connect?write=true", headers=auth_headers)
    assert "activity:write" in fake.calls[-1][1]["scope"]
    await client.get("/api/v1/strava/connect", headers=auth_headers)
    assert "activity:write" not in fake.calls[-1][1]["scope"]


async def test_api_name_presets(client, auth_headers):
    url = "/api/v1/users/me/name-presets"
    r = await client.get(url, headers=auth_headers)
    assert r.json() == {"presets": presets.DEFAULT_PRESETS, "defaults": True}
    assert (await client.get(url)).status_code == 401

    r = await client.put(
        f"{url}/Run", json={"names": ["Tempo", " Long  run", "", "Tempo"]}, headers=auth_headers
    )
    assert r.status_code == 200
    assert r.json() == {
        "presets": {"Run": ["Tempo", "Long run"], **presets.DEFAULT_PRESETS},
        "defaults": False,
    }

    r = await client.delete(f"{url}/Workout", headers=auth_headers)
    assert r.json()["presets"] == {"Run": ["Tempo", "Long run"]}

    r = await client.put(f"{url}/Run", json={"names": ["x" * 256]}, headers=auth_headers)
    assert r.status_code == 422 and "255" in r.json()["detail"]
    r = await client.put(
        f"{url}/Run", json={"names": [str(i) for i in range(31)]}, headers=auth_headers
    )
    assert r.status_code == 422

    r = await client.delete(url, headers=auth_headers)
    assert r.json() == {"presets": presets.DEFAULT_PRESETS, "defaults": True}


async def test_settings_and_api_share_presets(client, auth_headers):
    """The settings page shows what the API set, for the same user."""
    await client.put(
        "/api/v1/users/me/name-presets/Ride",
        json={"names": ["Coffee ride"]},
        headers=auth_headers,
    )
    await client.get("/login")
    await client.post(
        "/login",
        data={"email": "runner@example.com", "password": "hunter2hunter2", "csrf": csrf(client)},
    )
    page = await client.get("/settings")
    assert "Coffee ride" in page.text and "Save Ride" in page.text


async def test_no_op_preset_changes_keep_the_defaults(client, auth_headers):
    url = "/api/v1/users/me/name-presets"
    r = await client.delete(f"{url}/Yoga", headers=auth_headers)
    assert r.json()["defaults"] is True
    r = await client.put(f"{url}/Yoga", json={"names": ["", " "]}, headers=auth_headers)
    assert r.json()["defaults"] is True
    same = presets.DEFAULT_PRESETS["Workout"]
    r = await client.put(f"{url}/Workout", json={"names": same}, headers=auth_headers)
    assert r.json()["defaults"] is True
    with sync_session() as s:
        assert s.exec(select(User)).one().name_presets is None


async def test_delete_preset_with_a_blank_sport_type_is_422(client, auth_headers):
    r = await client.delete("/api/v1/users/me/name-presets/%20", headers=auth_headers)
    assert r.status_code == 422


async def test_enter_in_the_name_field_renames_with_the_typed_name(linked, fake):
    """Enter submits with the form's first submit button, which must be Rename, not a
    quick name."""
    r = await linked.get(f"/activities/{_activity(1).id}/rename")
    form = r.text[r.text.index('<form method="post"') :]
    first_submit = form[form.index('type="submit"') - 40 : form.index('type="submit"') + 60]
    assert 'name="preset"' not in first_submit
    assert form.index(">Rename</button>") < form.index('name="preset"')


async def test_quick_rename_from_the_activities_list(linked, fake):
    activity = _activity(2)
    r = await linked.get("/activities?sport=Run")
    rename_url = f"/activities/{activity.id}/rename?next=%2Factivities%3Fsport%3DRun%26page%3D1"
    assert f'hx-get="{rename_url}"' in r.text.replace("&amp;", "&")

    r = await linked.get(rename_url, headers={"HX-Request": "true"})
    assert r.text.lstrip().startswith("<dialog")
    assert 'name="next" value="/activities?sport=Run&amp;page=1"' in r.text

    # Back to the same list page, with the message (an older one is replaced).
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={
            "name": "Tempo",
            "where": "local",
            "next": "/activities?sport=Run&page=1&msg=renamed",
            "csrf": csrf(linked),
        },
    )
    assert r.headers["location"] == "/activities?sport=Run&page=1&msg=renamed_here"
    page = await linked.get(r.headers["location"])
    assert "Tempo" in page.text and "Renamed here only" in page.text


@pytest.mark.parametrize("evil", ["https://evil.example", "//evil.example", "/\\evil.example"])
async def test_rename_never_returns_to_another_site(linked, fake, evil):
    activity = _activity(2)
    r = await linked.post(
        f"/activities/{activity.id}/rename",
        data={"name": "X", "where": "local", "next": evil, "csrf": csrf(linked)},
    )
    assert r.headers["location"] == f"/activities/{activity.id}?msg=renamed_here"
    r = await linked.get(f"/activities/{activity.id}/rename?next={evil}")
    assert "evil.example" not in r.text


# --- Dry runs (a sample notification's buttons, #66) -------------------------------------------


def _strava_calls(fake: FakeStrava) -> list[str]:
    return [c[0] for c in fake.calls if c[0] in ("get_activity", "update_activity")]


async def test_a_dry_run_rename_answers_as_it_would_and_changes_nothing(client, auth_headers, fake):
    await _api_link(client, auth_headers)
    _allow_edits()
    before = _activity(2)
    url = f"/api/v1/activities/{before.id}/rename?dry_run=true"
    asked = len(_strava_calls(fake))  # linking fetched full details

    r = await client.post(url, json={"name": "  Tempo​ "}, headers=auth_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["name"], body["local_name"], body["preset_name"]) == ("Tempo", None, None)
    assert body["description"] == f"Updated by terminator v{get_version()}"
    assert "name" not in body["missing"] and body["generic_name"] is False  # worked out again

    # Here only: no Strava permission needed (but it was given), and nothing kept.
    r = await client.post(url, json={"name": "Here", "strava": False}, headers=auth_headers)
    assert (r.json()["name"], r.json()["local_name"]) == ("Morning Run", "Here")

    # A preset, on a workout: linked to it, as the real one would be.
    workout = _activity(1)
    r = await client.post(
        f"/api/v1/activities/{workout.id}/rename?dry_run=true",
        json={"name": "leg  day", "preset": True},
        headers=auth_headers,
    )
    assert (r.json()["name"], r.json()["preset_name"]) == ("Leg Day", "Leg Day")
    assert r.json()["missing"] == []

    # Nothing changed, and Strava was never asked.
    after, after_workout = _activity(2), _activity(1)
    assert (after.name, after.local_name, after.description) == ("Morning Run", None, None)
    assert (after_workout.name, after_workout.preset_name) == ("Workout", None)
    assert len(_strava_calls(fake)) == asked


async def test_a_dry_run_rename_refuses_as_the_real_one(client, auth_headers, fake):
    await _api_link(client, auth_headers)
    url = f"/api/v1/activities/{_activity(2).id}/rename?dry_run=true"
    asked = len(_strava_calls(fake))
    # No write permission yet: the same 403.
    r = await client.post(url, json={"name": "Both"}, headers=auth_headers)
    assert r.status_code == 403 and "activity:write" in r.json()["detail"]
    _allow_edits()
    assert (await client.post(url, json={"name": " ​ "}, headers=auth_headers)).status_code == (422)
    r = await client.post(url, json={"name": "Not one", "preset": True}, headers=auth_headers)
    assert r.status_code == 422 and "presets" in r.json()["detail"]
    # Someone else's activity: 404, as for the real one.
    await client.post(
        "/api/v1/auth/register", json={"email": "b@example.com", "password": "hunter2hunter2"}
    )
    r = await client.post(
        "/api/v1/auth/login", data={"username": "b@example.com", "password": "hunter2hunter2"}
    )
    other = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert (await client.post(url, json={"name": "X"}, headers=other)).status_code == 404
    assert len(_strava_calls(fake)) == asked
