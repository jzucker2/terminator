"""What each activity is missing, in the API (`missing`, #56): the rules of a new activity's
notification (`push.gaps`), for the iOS app's Home tab."""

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
