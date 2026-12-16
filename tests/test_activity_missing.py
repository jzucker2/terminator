"""What each activity is missing, in the API (`missing`, #56): the rules of a new activity's
notification (`push.gaps`), for the iOS app's Home tab."""

import uuid
from datetime import timedelta

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import StravaActivity, StravaGear, User
from app.services import push
from tests.test_activities import _add, _user_id
from tests.test_push import START, _setup

API = "/api/v1"


@pytest.mark.parametrize(
    ("extra", "missing"),
    [
        ({"name": "Morning Run"}, ["shoes", "name"]),  # no shoes, Strava's name
        ({"name": "Tempo", "gear_id": "g1"}, ["shoes"]),  # Strava's primary
        ({"name": "Tempo", "gear_id": "g2"}, []),
        ({"name": "Lunch Run", "gear_id": "g2"}, ["name"]),
        ({"name": "Tempo", "gear_id": "g2", "local_name": "Afternoon Run"}, ["name"]),
        ({"sport_type": "Workout", "name": "Evening Weight Training"}, ["preset"]),
        ({"sport_type": "Workout", "name": "leg  day"}, []),  # named like a preset
        ({"sport_type": "Workout", "name": "Gym", "preset_name": "Leg Day"}, []),
        ({"sport_type": "Yoga", "name": "Morning Yoga"}, ["name"]),
        ({"sport_type": "Yoga", "name": "Sun salutations"}, []),
        ({"sport_type": "Ride", "name": "Morning Ride"}, []),  # no notifications, nothing
        ({"sport_type": None, "name": None}, []),
    ],
)
async def test_each_activity_says_what_its_missing(client, auth_headers, extra, missing):
    _setup()
    activity_id = _add(_user_id(), 1, START, **extra)
    (listed,) = (await client.get(f"{API}/activities", headers=auth_headers)).json()["items"]
    assert listed["missing"] == missing
    one = (await client.get(f"{API}/activities/{activity_id}", headers=auth_headers)).json()
    assert one["missing"] == missing
    # The same as a notification would say.
    with sync_session() as s:
        activity = s.get(StravaActivity, activity_id)
        assert push.missing(s, s.get(User, activity.user_id), activity) == missing


async def test_our_default_and_stravas_primary_both_count(client, auth_headers):
    _setup()
    with sync_session() as s:
        g2 = s.exec(select(StravaGear).where(StravaGear.strava_id == "g2")).one()
        g2.local_default = True
        s.add(g2)
        s.commit()
    user_id = _user_id()
    for strava_id, gear_id in ((1, "g1"), (2, "g2"), (3, "b1")):
        _add(
            user_id, strava_id, START - timedelta(minutes=strava_id), name="Tempo", gear_id=gear_id
        )
    items = (await client.get(f"{API}/activities", headers=auth_headers)).json()["items"]
    assert [(a["gear_id"], a["missing"]) for a in items] == [
        ("g1", ["shoes"]),  # Strava's primary still counts
        ("g2", ["shoes"]),  # ours
        ("b1", []),
    ]


async def test_renaming_and_editing_answer_with_whats_left(client, auth_headers):
    _setup()
    activity_id = _add(_user_id(), 1, START, name="Morning Run")
    r = await client.post(
        f"{API}/activities/{activity_id}/rename",
        json={"name": "Tempo", "strava": False},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json()["missing"] == ["shoes"]
    # The older listing under /strava says the same.
    (listed,) = (await client.get(f"{API}/strava/activities", headers=auth_headers)).json()["items"]
    assert listed["missing"] == ["shoes"]


async def test_one_query_for_the_gear_of_a_whole_page(client, auth_headers, monkeypatch):
    _setup()
    user_id = _user_id()
    for strava_id in range(1, 21):
        _add(user_id, strava_id, START - timedelta(minutes=strava_id), name="Morning Run")
    asked: list[object] = []
    real = push.default_gear

    def counted(uid):
        asked.append(uid)
        return real(uid)

    monkeypatch.setattr(push, "default_gear", counted)
    r = await client.get(f"{API}/activities?limit=20", headers=auth_headers)
    assert len(r.json()["items"]) == 20 and len(asked) == 1


# --- Filtering by what's missing (?missing=) ---------------------------------------------------

CASES = [
    {"name": "Morning Run"},
    {"name": "Tempo", "gear_id": "g1"},
    {"name": "Tempo", "gear_id": "g2"},
    {"name": "Lunch Run", "gear_id": "g2"},
    {"name": "Tempo", "gear_id": "g2", "local_name": "Afternoon Run"},
    {"name": "Morning Run", "gear_id": "g2", "local_name": "Hill reps"},
    {"name": "Morning Run", "gear_id": "g2", "local_name": ""},  # an empty rename: Strava's
    {"sport_type": "TrailRun", "name": "Evening Trail Run", "gear_id": "b1"},  # a bike: not shoes
    {"sport_type": "VirtualRun", "name": "Zwift", "gear_id": "g2"},
    {"sport_type": "Workout", "name": "Evening Weight Training"},
    {"sport_type": "Workout", "name": "leg  day"},  # named like a preset
    {"sport_type": "Workout", "name": "  LEG DAY "},
    {"sport_type": "Workout", "name": "Gym", "preset_name": "Leg Day"},
    {"sport_type": "Workout", "name": "Gym", "local_name": "Planks & Abs"},
    {"sport_type": "WeightTraining", "name": "Lift"},
    {"sport_type": "Workout", "name": "\u200bLeg Day\u200f"},  # invisible at the ends
    {"sport_type": "Workout", "name": "Leg\u00a0Day\ufeff"},
    {"sport_type": "Workout", "name": "Leg\u200bDay"},  # inside: not the preset
    {"sport_type": "Workout", "name": None},
    {"sport_type": "Yoga", "name": "Morning Yoga"},
    {"sport_type": "Yoga", "name": "Sun salutations"},
    {"sport_type": "Ride", "name": "Morning Ride"},
    {"sport_type": None, "name": None},
]
KINDS = [["shoes"], ["name"], ["preset"], ["shoes", "name"], ["shoes", "name", "preset"]]


async def _listed(client, headers, **params) -> dict[str, list[str]]:
    r = await client.get(f"{API}/activities", headers=headers, params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    return {a["id"]: a["missing"] for a in r.json()["items"]}


async def test_the_filter_agrees_with_each_activitys_missing(client, auth_headers):
    """The SQL (`activities.missing_clause`) and `push.gaps` are the same rules written twice:
    every case, every combination of kinds, the same activities."""
    _setup()
    user_id = _user_id()
    for strava_id, extra in enumerate(CASES, start=1):
        _add(user_id, strava_id, START + timedelta(minutes=strava_id), **extra)
    everything = await _listed(client, auth_headers)
    assert len(everything) == len(CASES)
    for kinds in KINDS:
        expected = {i for i, gaps in everything.items() if set(gaps) & set(kinds)}
        filtered = await _listed(client, auth_headers, missing=kinds)
        assert set(filtered) == expected, kinds
        r = await client.get(
            f"{API}/activities/count", headers=auth_headers, params={"missing": kinds}
        )
        assert r.json()["count"] == len(expected)


async def test_the_filter_follows_the_users_presets_and_default(client, auth_headers):
    _setup()
    user_id = _user_id()
    custom = _add(user_id, 1, START, sport_type="Workout", name="Kettlebells")
    default_run = _add(user_id, 2, START, name="Tempo", gear_id="g2")
    assert custom in {_uuid(i) for i in await _listed(client, auth_headers, missing="preset")}
    assert not await _listed(client, auth_headers, missing="shoes")
    with sync_session() as s:
        user = s.get(User, user_id)
        user.name_presets = {"Workout": ["Kettlebells"]}
        s.add(user)
        g2 = s.exec(select(StravaGear).where(StravaGear.strava_id == "g2")).one()
        g2.local_default = True
        s.add(g2)
        s.commit()
    assert not await _listed(client, auth_headers, missing="preset")
    assert {_uuid(i) for i in await _listed(client, auth_headers, missing="shoes")} == {default_run}


async def test_the_filter_with_the_others_and_bad_values(client, auth_headers):
    _setup()
    user_id = _user_id()
    _add(user_id, 1, START, name="Morning Run")
    _add(user_id, 2, START, sport_type="TrailRun", name="Morning Trail Run")
    found = await _listed(client, auth_headers, missing="shoes", sport_type="TrailRun")
    assert list(found.values()) == [["shoes", "name"]]
    r = await client.get(f"{API}/activities", headers=auth_headers, params={"missing": "socks"})
    assert r.status_code == 422
    r = await client.get(
        f"{API}/activities/totals", headers=auth_headers, params={"missing": "name"}
    )
    assert r.status_code == 200, r.text


def _uuid(value: str) -> uuid.UUID:
    return uuid.UUID(value)


def test_the_kinds_are_pushs():
    # stretch is checked with the stretch on, in tests/test_stretch.py.
    assert {k for kinds in KINDS for k in kinds} | {"stretch"} == {m.value for m in push.Missing}
