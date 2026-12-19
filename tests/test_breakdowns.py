"""An activity's breakdowns: laps and splits from its full details, best efforts stored from
them, and records (GET /activities/records, the Records page)."""

import importlib.util
import json
import re
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from sqlalchemy import text
from sqlmodel import col, select

from app.core.db import sync_session
from app.models import StravaActivity, StravaBestEffort
from app.services import breakdowns, strava
from app.worker import jobs
from tests.fakes import FakeStrava, make_activity
from tests.test_rename import _activity
from tests.test_web import PASSWORD, csrf, link_strava, other_client, signup

API = "/api/v1"


def effort(name: str, distance: float, seconds: float, **extra: Any) -> dict[str, Any]:
    return {
        "id": abs(hash((name, seconds))) % 10**9,
        "name": name,
        "distance": distance,
        "elapsed_time": seconds,
        "moving_time": seconds,
        **extra,
    }


def split(n: int, distance: float, seconds: int, **extra: Any) -> dict[str, Any]:
    return {
        "split": n,
        "distance": distance,
        "elapsed_time": seconds,
        "moving_time": seconds,
        "average_speed": distance / seconds,
        "elevation_difference": -2.4,
        **extra,
    }


# --- Reading Strava's payload (no database) ------------------------------------------------


@pytest.mark.no_database
def test_best_efforts_in_skips_what_cant_be_stored():
    raw = {
        "best_efforts": [
            effort("5K", 5000, 1500.4, pr_rank=1),
            {"name": "1K", "distance": 1000},  # no time
            {"distance": 400, "elapsed_time": 80},  # no name
            {"name": "", "distance": 400, "elapsed_time": 80},
            {"name": 5, "distance": 400, "elapsed_time": 80},
            "not an effort",
            effort("1 mile", 1609, 420, moving_time=None),
            {"name": "2 mile", "distance": "3219", "elapsed_time": 800},  # not a number
            {"name": "10K", "distance": 10000, "elapsed_time": True},
            effort("15K", 15000, 4000, moving_time="x", pr_rank="1"),
            effort("20K", 20000, 2**31),  # too big for the column
            effort("Half-Marathon", 21097, -5),
        ]
    }
    assert strava.best_efforts_in(raw) == [
        {
            "name": "5K",
            "distance_m": 5000.0,
            "elapsed_time_s": 1500,
            "moving_time_s": 1500,
            "pr_rank": 1,
        },
        {
            "name": "1 mile",
            "distance_m": 1609.0,
            "elapsed_time_s": 420,
            "moving_time_s": None,
            "pr_rank": None,
        },
        {
            "name": "15K",
            "distance_m": 15000.0,
            "elapsed_time_s": 4000,
            "moving_time_s": None,
            "pr_rank": None,
        },
    ]
    assert strava.best_efforts_in({}) == []
    assert strava.best_efforts_in({"best_efforts": None}) == []


@pytest.mark.no_database
def test_laps_and_splits_from_raw():
    raw = {
        "laps": [
            {"name": "Lap 1", "distance": 2000, "elapsed_time": 600, "moving_time": 590,
             "total_elevation_gain": 12, "average_heartrate": 150.4},
            {"name": "Lap 2", "distance": 1500, "elapsed_time": 450, "moving_time": 450},
        ],
        "splits_metric": [split(1, 1000, 300), split(2, 1000, 290), split(3, 500, 160)],
        "splits_standard": [split(1, 1609.3, 480), split(2, 890.7, 270)],
    }  # fmt: skip
    laps = breakdowns.laps(raw)
    assert [(lap.number, lap.name, lap.moving_time_s, lap.elevation_m) for lap in laps] == [
        (1, "Lap 1", 590, 12.0),
        (2, "Lap 2", 450, None),
    ]
    assert laps[0].average_heartrate == 150.4
    metric = breakdowns.splits(raw, imperial=False)
    assert [(s.number, s.distance_m, s.elevation_m) for s in metric] == [
        (1, 1000.0, -2.4),
        (2, 1000.0, -2.4),
        (3, 500.0, -2.4),
    ]
    assert [s.distance_m for s in breakdowns.splits(raw, imperial=True)] == [1609.3, 890.7]
    # One lap or split is the whole activity: nothing to break down.
    assert breakdowns.laps({"laps": raw["laps"][:1]}) == []
    assert breakdowns.splits({"splits_metric": raw["splits_metric"][:1]}, imperial=False) == []
    assert breakdowns.laps({}) == [] and breakdowns.splits({"laps": "x"}, imperial=True) == []


# --- Storing them ----------------------------------------------------------------------------


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    # Older than FOLLOWUP_MAX_AGE_DAYS, so syncs queue no details jobs: tests fetch them.
    f = FakeStrava(
        activities=[
            make_activity(1, days_ago=400, name="Last year's 10K"),
            make_activity(2, days_ago=20, name="Tempo", device_name="Garmin Forerunner 265"),
            make_activity(3, days_ago=10, name="Easy"),
            make_activity(4, days_ago=9, name="Spin", sport_type="Ride", type="Ride"),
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


async def _details(client, fake: FakeStrava, strava_id: int, **extra: Any) -> None:
    """Fetch the activity's full details from the fake, with `extra` in them."""
    fake.detail_extra = extra
    r = await client.post(
        f"/activities/{_activity(strava_id).id}/details", data={"csrf": csrf(client)}
    )
    assert r.status_code == 303, r.text


def _stored(strava_id: int) -> list[tuple[str, int]]:
    with sync_session() as s:
        rows = s.exec(
            select(StravaBestEffort)
            .join(StravaActivity, col(StravaActivity.id) == col(StravaBestEffort.activity_id))
            .where(StravaActivity.strava_id == strava_id)
            .order_by(col(StravaBestEffort.distance_m))
        )
        return [(e.name, e.elapsed_time_s) for e in rows]


async def test_full_details_store_best_efforts_and_replace_them(linked, fake):
    assert _stored(2) == []  # syncs store summaries: no efforts in them
    await _details(
        linked, fake, 2, best_efforts=[effort("5K", 5000, 1500), effort("1K", 1000, 280)]
    )
    assert _stored(2) == [("1K", 280), ("5K", 1500)]

    # A sync (summaries) keeps them; details fetched again replace them whole.
    jobs.sync_strava_activities(str(_activity(2).user_id), full=True)
    assert _stored(2) == [("1K", 280), ("5K", 1500)]
    await _details(linked, fake, 2, best_efforts=[effort("5K", 5000, 1490)])
    assert _stored(2) == [("5K", 1490)]
    # An answer without them at all (an edit's, if Strava leaves them out) keeps them: a
    # rename must never lose a run's best efforts.
    await _details(linked, fake, 2)
    assert _stored(2) == [("5K", 1490)]
    await _details(linked, fake, 2, best_efforts=[])  # none any more (Strava recalculated)
    assert _stored(2) == []


async def test_a_run_changed_to_another_sport_loses_them(linked, fake):
    await _details(linked, fake, 2, best_efforts=[effort("5K", 5000, 1500)])
    # Details of it as a ride (its sport edited), even still listing them: none for a ride.
    fake.activities[1] |= {"sport_type": "Ride", "type": "Ride"}
    await _details(linked, fake, 2, best_efforts=[effort("5K", 5000, 1500)])
    assert _activity(2).sport_type == "Ride" and _stored(2) == []


async def test_best_efforts_go_with_their_activity(linked, fake):
    await _details(linked, fake, 2, best_efforts=[effort("5K", 5000, 1500)])
    with sync_session() as s:
        s.delete(s.get(StravaActivity, _activity(2).id))
        s.commit()
        assert s.exec(select(StravaBestEffort)).all() == []


def _migration_sql() -> str:
    path = next(Path("alembic/versions").glob("*_best_efforts.py"))
    spec = importlib.util.spec_from_file_location("best_efforts_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    executed: list[str] = []
    with (
        mock.patch.object(module.op, "create_table"),
        mock.patch.object(module.op, "create_index"),
        mock.patch.object(module.op, "f", create=True),
        mock.patch.object(module.op, "execute", side_effect=executed.append),
    ):
        module.upgrade()
    (sql,) = executed
    return sql


async def test_migration_fills_them_from_stored_details_as_the_app_does(linked, fake):
    raw = {
        "best_efforts": [
            effort("5K", 5000, 1500.6, pr_rank=2),
            effort("1K", 1000, 280),
            {"name": "1 mile", "distance": 1609},  # no time: left out, as best_efforts_in does
            {"name": "2 mile", "distance": "3219", "elapsed_time": 800},  # not a number
            {"name": "Marathon", "distance": "far", "elapsed_time": "long"},  # can't be cast
            effort("15K", 15000, 4000, moving_time="x", pr_rank="1"),
            effort("20K", 20000, 2**31),  # too big for the column
            effort("10K", 10000, 3000, moving_time=10**12, pr_rank=-1),
            {"name": 0, "distance": 400, "elapsed_time": 80},
            {"name": {"x": 1}, "distance": 400, "elapsed_time": 80},
            "junk",
        ]
    }
    with sync_session() as s:
        s.execute(
            text("UPDATE strava_activities SET raw = raw || CAST(:p AS jsonb) WHERE strava_id = 2"),
            {"p": json.dumps(raw)},
        )
        # A ride's: skipped (only runs have them).
        s.execute(
            text("UPDATE strava_activities SET raw = raw || CAST(:p AS jsonb) WHERE strava_id = 4"),
            {"p": json.dumps(raw)},
        )
        # Not a list: skipped rather than failing the migration.
        s.execute(
            text(
                "UPDATE strava_activities SET raw = raw || '{\"best_efforts\": {}}' "
                "WHERE strava_id = 3"
            )
        )
        s.execute(text(_migration_sql()))
        s.commit()
        rows = s.exec(select(StravaBestEffort).order_by(col(StravaBestEffort.distance_m))).all()
    expected = [{**e, "activity_id": _activity(2).id} for e in strava.best_efforts_in(raw)]
    assert [r.model_dump(exclude={"id"}) for r in rows] == sorted(
        expected, key=lambda e: e["distance_m"]
    )


# --- Records ---------------------------------------------------------------------------------


async def _three_runs(client, fake: FakeStrava) -> None:
    await _details(
        client, fake, 1, best_efforts=[effort("5K", 5000, 1450), effort("10K", 10000, 3000)]
    )
    await _details(
        client, fake, 2, best_efforts=[effort("5K", 5000, 1500, pr_rank=1), effort("1K", 1000, 270)]
    )
    await _details(client, fake, 3, best_efforts=[effort("5K", 5000, 1600)])


async def test_records_rank_the_fastest_per_distance(linked, fake):
    await _three_runs(linked, fake)
    headers = await _headers(linked)
    r = await linked.get(f"{API}/activities/records", headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [
        (d["name"], [e["elapsed_time_s"] for e in d["efforts"]]) for d in body["distances"]
    ] == [
        ("1K", [270]),
        ("5K", [1450, 1500, 1600]),
        ("10K", [3000]),
    ]
    best = body["distances"][1]["efforts"][1]
    assert best["activity_id"] == str(_activity(2).id) and best["activity_name"] == "Tempo"
    assert (best["pr_rank"], best["sport_type"]) == (1, "Run")
    assert best["attribution"] == "Garmin Forerunner 265"
    assert body["garmin_devices"] == ["Garmin Forerunner 265"]
    assert body["runs_without_details"] == 0

    top = (await linked.get(f"{API}/activities/records?top=1", headers=headers)).json()
    assert [len(d["efforts"]) for d in top["distances"]] == [1, 1, 1]
    for bad in ("0", "11"):
        r = await linked.get(f"{API}/activities/records?top={bad}", headers=headers)
        assert r.status_code == 422


async def test_records_follow_the_filters(linked, fake):
    await _three_runs(linked, fake)
    headers = await _headers(linked)
    after = _activity(2).start_date.isoformat()
    r = await linked.get(f"{API}/activities/records", params={"after": after}, headers=headers)
    body = r.json()
    assert [
        (d["name"], [e["elapsed_time_s"] for e in d["efforts"]]) for d in body["distances"]
    ] == [
        ("1K", [270]),
        ("5K", [1500, 1600]),
    ]


async def test_ties_go_to_the_earlier_run(linked, fake):
    await _details(linked, fake, 3, best_efforts=[effort("5K", 5000, 1500)])
    await _details(linked, fake, 2, best_efforts=[effort("5K", 5000, 1500)])
    body = (await linked.get(f"{API}/activities/records", headers=await _headers(linked))).json()
    assert [e["activity_name"] for e in body["distances"][0]["efforts"]] == ["Tempo", "Easy"]


async def test_runs_without_details_are_counted_and_listed(linked, fake):
    await _details(linked, fake, 2, best_efforts=[effort("5K", 5000, 1500)])
    headers = await _headers(linked)
    body = (await linked.get(f"{API}/activities/records", headers=headers)).json()
    assert body["runs_without_details"] == 2  # runs 1 and 3; not the ride
    missing = await linked.get(
        f"{API}/activities", params={"details": "false", "sport_type": "Run"}, headers=headers
    )
    assert sorted(a["name"] for a in missing.json()["items"]) == ["Easy", "Last year's 10K"]
    stored = await linked.get(f"{API}/activities", params={"details": "true"}, headers=headers)
    assert [a["name"] for a in stored.json()["items"]] == ["Tempo"]
    with_details = await linked.get(
        f"{API}/activities/records", params={"details": "true"}, headers=headers
    )
    assert with_details.json()["runs_without_details"] == 0
    # Filtered to rides: no runs, so none without details (the years are still every one).
    rides = await linked.get(
        f"{API}/activities/records", params={"sport_type": "Ride"}, headers=headers
    )
    assert body["years"]  # Tempo's (the days ago fall in this year or the last)
    assert rides.json() == {
        "distances": [],
        "runs_without_details": 0,
        "garmin_devices": [],
        "years": body["years"],
    }
    # Outdated details count as missing, as backfills see them.
    with sync_session() as s:
        s.execute(text("UPDATE strava_activities SET details_version = 0 WHERE strava_id = 2"))
        s.commit()
    body = (await linked.get(f"{API}/activities/records", headers=headers)).json()
    assert body["runs_without_details"] == 3


async def test_records_are_only_yours(app, linked, fake):
    await _three_runs(linked, fake)
    async with await other_client(app) as other:
        await signup(other, email="other@example.com")
        r = await other.post(
            f"{API}/auth/login",
            data={"username": "other@example.com", "password": PASSWORD},
        )
        headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
        body = (await other.get(f"{API}/activities/records", headers=headers)).json()
        assert "No best efforts yet." in (await other.get("/records")).text
    assert body == {"distances": [], "runs_without_details": 0, "garmin_devices": [], "years": []}


# --- Pages -----------------------------------------------------------------------------------


async def test_activity_page_shows_best_efforts_splits_and_laps(linked, fake):
    await _details(
        linked,
        fake,
        2,
        best_efforts=[effort("5K", 5000, 1500, pr_rank=1), effort("1K", 1000, 270, pr_rank=3)],
        splits_metric=[split(1, 1000, 300, average_heartrate=151), split(2, 1000, 290)],
        splits_standard=[split(1, 1609.3, 480), split(2, 390.7, 120)],
        laps=[
            {"id": 1, "name": "Warm up", "distance": 1000, "elapsed_time": 330, "moving_time": 320},
            {"id": 2, "name": "Fast", "distance": 1000, "elapsed_time": 270, "moving_time": 270},
        ],
    )
    url = f"/activities/{_activity(2).id}"
    page = (await linked.get(url)).text
    assert '<h2 id="best-efforts-title">Best efforts</h2>' in page
    assert '<td class="num">25:00</td>' in page and '<span class="tag pr-tag">PR</span>' in page
    assert '<span class="tag">3rd best</span>' in page
    assert "Per kilometre" in page and '<td class="num">1.00 km</td>' in page
    assert '<td class="num">5:00 /km</td>' in page and "151 bpm" in page
    assert "<td>Warm up</td>" in page and "<td>Fast</td>" in page

    await linked.post("/settings/preferences", data={"units": "imperial", "csrf": csrf(linked)})
    page = (await linked.get(url)).text
    assert "Per mile" in page and '<td class="num">1.00 mi</td>' in page


async def test_activity_page_without_details_shows_no_breakdowns(linked, fake):
    page = (await linked.get(f"/activities/{_activity(2).id}")).text
    assert "Best efforts" not in page and "Splits" not in page and "Laps</h2>" not in page


async def test_records_page(linked, fake):
    await _three_runs(linked, fake)
    page = (await linked.get("/records")).text
    assert '<h2 id="record-2">5K</h2>' in page
    assert f'<a href="/activities/{_activity(1).id}">Last year&#39;s 10K</a>' in page
    assert '<span class="attribution">Garmin Forerunner 265</span>' in page
    assert "Includes data from Garmin Forerunner 265." in page  # above the tables
    year = _activity(1).start_date.year
    assert f'href="/records?year={year}"' in page and 'aria-current="page">All time' in page
    assert "no full details yet" not in page

    this_year = _activity(3).start_date.year
    page = (await linked.get(f"/records?year={year}")).text
    assert "Last year&#39;s 10K" in page
    if year != this_year:
        assert "Tempo" not in page
    for bad in ("12", "9999", "3000"):
        assert (await linked.get(f"/records?year={bad}")).status_code == 422


async def test_records_offer_only_years_the_page_takes(linked, fake):
    await _three_runs(linked, fake)
    # A run dated before 1970 (a typo in one entered by hand, say): its records still count
    # for all time, but it gets no year link, which would be refused.
    with sync_session() as s:
        s.execute(
            text(
                "UPDATE strava_activities SET start_date = '1969-12-31T20:00:00Z' "
                "WHERE strava_id = 1"
            )
        )
        s.commit()
    page = (await linked.get("/records")).text
    assert "Last year&#39;s 10K" in page and "/records?year=1969" not in page
    for link in re.findall(r'href="(/records\?year=\d+)"', page):
        assert (await linked.get(link)).status_code == 200
    # The API offers the same years (the app's periods), filtered or not.
    years = [int(y) for y in re.findall(r'href="/records\?year=(\d+)"', page)]
    assert years and years == sorted(years, reverse=True)
    headers = await _headers(linked)
    url = f"{API}/activities/records"
    for params in ({}, {"after": f"{years[0]}-01-01"}):
        body = (await linked.get(url, params=params, headers=headers)).json()
        assert body["years"] == years
    # In the account's time zone: in Tokyo (UTC+9) that run was on 1 January 1970.
    r = await linked.patch(
        f"{API}/users/me/preferences", json={"time_zone": "Asia/Tokyo"}, headers=headers
    )
    assert r.status_code == 200, r.text
    body = (await linked.get(url, headers=headers)).json()
    assert body["years"] == [*years, 1970]


async def test_records_page_points_at_runs_without_details(linked, fake):
    page = (await linked.get("/records")).text
    assert "No best efforts yet." in page
    assert "3 runs have no full details yet, or outdated ones, so their best efforts" in page
    assert 'href="/activities?sport=Running&amp;details=missing"' in page
    listed = (await linked.get("/activities?sport=Running&details=missing")).text
    assert "Easy" in listed and "Tempo" in listed and "Spin" not in listed
    assert '<option value="missing" selected>' in listed
    await _details(linked, fake, 2)
    listed = (await linked.get("/activities?details=stored")).text
    assert "Tempo" in listed and "Easy" not in listed
    assert (await linked.get("/activities?details=nope")).status_code == 422


async def test_records_in_the_menu(linked):
    assert '<a href="/records" >Records</a>' in (await linked.get("/")).text
