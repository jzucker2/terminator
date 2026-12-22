"""The web app's words and icons for the phone app (GET /labels): what it lists, and that the web
app's pages use the same words."""

from typing import get_args

from stravalib.strava_model import SportType

from app.models.strava import GearKind
from app.models.user import Preferences
from app.services import labels, push, sports
from app.services.presets import DEFAULT_PRESETS
from app.web import charts
from tests.test_web import signup

API = "/api/v1"


async def _labels(client, auth_headers) -> dict:
    r = await client.get(f"{API}/labels", headers=auth_headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_it_needs_a_login(client):
    assert (await client.get(f"{API}/labels")).status_code == 401


async def test_sport_types_are_written_and_drawn_as_the_web_app_does(client, auth_headers):
    body = await _labels(client, auth_headers)
    assert body["generic_icon"] == "activity"
    sports = {s["sport_type"]: s for s in body["sports"]}
    assert sports["TrailRun"] == {"sport_type": "TrailRun", "label": "Trail Run", "icon": "run"}
    assert sports["WeightTraining"]["label"] == "Weight Training"
    assert set(sports) == set(labels.SPORT_ICONS)  # every one with an icon of its own
    assert [s["label"] for s in body["sports"]] == sorted(s["label"] for s in body["sports"])
    for sport_type, s in sports.items():
        assert s["label"] == charts.sport_label(sport_type)  # as pages write them
    assert "Pickleball" not in sports  # no icon of its own: the generic one


async def test_gear_kinds_and_presets(client, auth_headers):
    body = await _labels(client, auth_headers)
    assert body["gear_kinds"] == [
        {
            "kind": "shoe",
            "label": "Shoes",
            "icon": "shoe",
            "sport_types": ["Run", "TrailRun", "VirtualRun", "Walk", "Hike"],
        },
        {
            "kind": "bike",
            "label": "Bikes",
            "icon": "ride",
            "sport_types": [
                "Ride",
                "GravelRide",
                "MountainBikeRide",
                "EBikeRide",
                "EMountainBikeRide",
                "VirtualRide",
                "Handcycle",
                "Velomobile",
            ],
        },
        {"kind": "other", "label": "Other", "icon": "gear-other", "sport_types": []},
    ]
    assert [k["kind"] for k in body["gear_kinds"]] == [k.value for k in GearKind]
    names = [n for names in DEFAULT_PRESETS.values() for n in names]
    assert [p["name"] for p in body["presets"]] == names
    assert body["presets"][0] == {"name": "Planks & Abs", "icon": "plank"}


def test_each_sport_type_is_done_in_one_kind_of_gear_at_most():
    """Strava's own sport types, none in two kinds; those in none are done without gear."""
    strava_types = set(get_args(SportType.model_fields["root"].annotation))
    every = [t for sports in sports.GEAR_SPORTS.values() for t in sports]
    assert len(every) == len(set(every)) and set(every) <= strava_types
    assert set(sports.GEAR_SPORTS) == set(GearKind)
    assert sports.gear_kind_for("Walk") == GearKind.shoe
    assert sports.gear_kind_for("Handcycle") == GearKind.bike
    for none in ("Yoga", "Workout", "Snowshoe", "Wheelchair", "StairStepper", None, "Nope"):
        assert sports.gear_kind_for(none) is None


async def test_every_kind_of_notification(client, auth_headers):
    kinds = {k["category"]: k for k in (await _labels(client, auth_headers))["notification_kinds"]}
    assert set(kinds) == {c.value for c in push.Category}
    assert kinds["terminator.run.shoes"] == {
        "category": "terminator.run.shoes",
        "label": "A run's shoes",
        "preference": "notify_run_shoes",
    }
    # The iOS app's words (#80).
    assert kinds["terminator.yoga"]["label"] == "A yoga session's name"
    assert kinds["terminator.run.stretch"]["label"] == "Stretch after a run"
    assert kinds["terminator.run.stretch"]["preference"] == "stretch_reminders"
    assert kinds["terminator.test"]["preference"] is None  # always sent when asked for
    for kind in kinds.values():  # each is a preference the app can change
        assert kind["preference"] is None or kind["preference"] in Preferences.model_fields


async def test_the_web_app_uses_the_same_words(client):
    await signup(client)
    settings = (await client.get("/settings")).text
    for category in (
        push.Category.run_shoes,
        push.Category.run_rename,
        push.Category.workout,
        push.Category.yoga,
    ):
        assert push.KIND_LABELS[category].replace("'", "&#39;") in settings


async def test_exercises_words(client, auth_headers):
    body = (await _labels(client, auth_headers))["exercises"]
    assert [k["kind"] for k in body["kinds"]] == ["exercise", "pose"]
    pose = body["kinds"][1]
    assert (pose["label"], pose["icon"]) == ("Yoga pose", "yoga")
    assert {"value": "arm_balance", "label": "Arm balance"} in pose["categories"]
    assert {"value": "lower_back", "label": "Lower back"} in body["muscles"]
    assert {"value": "ez_curl_bar", "label": "EZ curl bar"} in body["equipment"]
    assert [c["value"] for c in body["levels"]] == ["beginner", "intermediate", "expert"]
