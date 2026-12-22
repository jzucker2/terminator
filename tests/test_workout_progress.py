"""What logged workouts add up to, and how an exercise has gone: the API and the pages."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlmodel import delete

from app.core.db import get_async_engine, sync_session
from app.models import Workout
from app.models.exercise import ExerciseKind
from app.services.exercise_library import item_id
from app.web.routes import MOST_BARS
from tests.test_web import other_client, signup
from tests.test_workouts import API, CURL, DOG, _headers, _log, signup_session

TOTALS = f"{API}/totals"
BENCH = str(item_id(ExerciseKind.exercise, "Barbell_Bench_Press_-_Medium_Grip"))
NOTHING = {"workouts": 0, "sets": 0, "reps": 0, "volume_kg": 0.0, "duration_s": 0}


def _sets(*pairs) -> list[dict]:
    return [{"reps": reps, "weight_kg": kg} for reps, kg in pairs]


def _entry(exercise: str, *sets: dict) -> dict:
    return {"exercise_id": exercise, "sets": list(sets)}


async def _totals(client, headers, **params) -> dict:
    r = await client.get(TOTALS, headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def _progress(client, headers, exercise: str = CURL, **params) -> dict:
    r = await client.get(f"/api/v1/exercises/{exercise}/progress", headers=headers, params=params)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
async def logged(client, auth_headers):
    """Two workouts in a week, and one in the next month."""
    await _log(
        client,
        auth_headers,
        done_on="2026-10-26",  # a Monday
        entries=[
            _entry(BENCH, *_sets((5, 60), (5, 62.5))),
            _entry(DOG, {"duration_s": 90}),
            _entry(BENCH, *_sets((10, 40))),
        ],
    )
    await _log(
        client,
        auth_headers,
        done_on="2026-10-31",
        entries=[_entry(CURL, *_sets((10, 20), (12, None))), _entry(BENCH)],
    )
    await _log(client, auth_headers, done_on="2026-11-01", entries=[_entry(BENCH, *_sets((3, 70)))])
    await _log(client, auth_headers, done_on="2026-11-02")  # nothing in it
    return client


async def test_it_needs_a_login(client):
    assert (await client.get(TOTALS)).status_code == 401
    assert (await client.get(f"/api/v1/exercises/{CURL}/progress")).status_code == 401


async def test_nothing_logged(client, auth_headers):
    found = await _totals(client, auth_headers)
    assert found == {
        "period": "month",
        "week_start": "monday",
        "buckets": [],
        "total": NOTHING,
        "muscles": [],
        "exercises": [],
    }
    assert await _progress(client, auth_headers) == {
        "exercise_id": CURL,
        "heaviest": None,
        "one_rep_max": None,
        "most_reps": None,
        "longest": None,
        "days": [],
    }


async def test_totals(logged, auth_headers):
    found = await _totals(logged, auth_headers)
    october = {"workouts": 2, "sets": 6, "reps": 42, "volume_kg": 1212.5, "duration_s": 90}
    november = {"workouts": 1, "sets": 1, "reps": 3, "volume_kg": 210.0, "duration_s": 0}
    assert found["buckets"] == [
        {"start": "2026-10-01", **october},
        {"start": "2026-11-01", **november},
    ]
    assert found["total"] == {key: october[key] + november[key] for key in october}
    bench, curl, pose = found["exercises"]
    # Twice in one workout is one workout, and no sets is still doing it.
    assert (bench["exercise_id"], bench["workouts"], bench["sets"]) == (BENCH, 3, 4)
    assert bench["volume_kg"] == 300 + 312.5 + 400 + 210
    assert (curl["reps"], curl["volume_kg"]) == (22, 200.0)  # body weight adds no volume
    assert (pose["kind"], pose["duration_s"], pose["volume_kg"]) == ("pose", 90, 0.0)
    assert "CC BY-SA" in pose["attribution"] and bench["attribution"] is None
    muscles = {m["muscle"]: m for m in found["muscles"]}
    assert (muscles["chest"]["sets"], muscles["chest"]["volume_kg"]) == (4, 1222.5)
    assert muscles["chest"]["helped_sets"] == 0
    assert (muscles["biceps"]["sets"], muscles["biceps"]["volume_kg"]) == (2, 200.0)
    assert (muscles["triceps"]["sets"], muscles["triceps"]["helped_sets"]) == (0, 4)
    assert [m["muscle"] for m in found["muscles"]][:2] == ["chest", "biceps"]


async def test_periods(logged, auth_headers):
    async def starts(**params) -> list[str]:
        return [b["start"] for b in (await _totals(logged, auth_headers, **params))["buckets"]]

    assert await starts(period="week") == ["2026-10-26"]
    assert await starts(period="week", week_start="sunday") == ["2026-10-25", "2026-11-01"]
    assert await starts(period="year") == ["2026-01-01"]
    prefs = {"week_start": "sunday"}
    await logged.patch("/api/v1/users/me/preferences", headers=auth_headers, json=prefs)
    assert await starts(period="week") == ["2026-10-25", "2026-11-01"]


async def test_what_totals_can_be_narrowed_to(logged, auth_headers):
    async def total(**params) -> tuple[int, int]:
        found = (await _totals(logged, auth_headers, **params))["total"]
        return found["workouts"], found["sets"]

    assert await total(first="2026-10-31") == (2, 3)
    assert await total(last="2026-10-31") == (2, 6)
    assert await total(first="2026-10-31", last="2026-10-31") == (1, 2)
    assert await total(first="2026-11-01", last="2026-10-01") == (0, 0)
    assert await total(exercise_id=BENCH) == (3, 4)
    assert await total(exercise_id=str(uuid.uuid4())) == (0, 0)
    assert await total(muscle="biceps") == (1, 2)
    assert await total(muscle="triceps") == (0, 0)  # it only helps
    assert await total(muscle="neck") == (0, 0)
    assert await total(muscle="chest", exercise_id=CURL) == (0, 0)
    only = await _totals(logged, auth_headers, muscle="chest")
    assert [m["muscle"] for m in only["muscles"]] == ["chest"]
    for bad in ({"period": "day"}, {"muscle": "tail"}, {"first": "soon"}, {"exercise_id": "x"}):
        r = await logged.get(TOTALS, headers=auth_headers, params=bad)
        assert r.status_code == 422, bad


async def test_muscles_are_the_ones_the_exercise_has_now(logged, auth_headers):
    changed = {"muscles": ["neck"], "secondary_muscles": []}
    r = await logged.patch(f"/api/v1/exercises/{CURL}", headers=auth_headers, json=changed)
    assert r.status_code == 200, r.text
    muscles = {m["muscle"]: m for m in (await _totals(logged, auth_headers))["muscles"]}
    assert muscles["neck"]["sets"] == 2 and "biceps" not in muscles
    assert (await _totals(logged, auth_headers, muscle="biceps"))["total"] == NOTHING
    assert (await _totals(logged, auth_headers, muscle="neck"))["total"]["sets"] == 2


async def test_a_deleted_exercise(client, auth_headers):
    body = {"name": "Sled", "muscles": ["glutes"]}
    mine = (await client.post("/api/v1/exercises", headers=auth_headers, json=body)).json()["id"]
    url = f"/api/v1/exercises/{mine}"
    await _log(client, auth_headers, done_on="2026-11-01", entries=[_entry(mine, *_sets((5, 100)))])
    await client.patch(url, headers=auth_headers, json={"name": "Prowler"})
    await _log(client, auth_headers, done_on="2026-11-02", entries=[_entry(mine, *_sets((5, 100)))])
    assert (await _totals(client, auth_headers))["muscles"][0]["muscle"] == "glutes"
    assert (await client.delete(url, headers=auth_headers)).status_code == 204
    found = await _totals(client, auth_headers, exercise_id=mine)
    assert found["total"]["volume_kg"] == 1000 and found["muscles"] == []
    (row,) = found["exercises"]
    assert (row["name"], row["exercise_deleted"], row["workouts"]) == ("Prowler", True, 2)
    r = await client.get(f"{url}/progress", headers=auth_headers)
    assert r.status_code == 404
    await signup_session(client)
    page = (await client.get(f"/workouts/totals?exercise={mine}&span=all")).text
    assert "Only Prowler" in page and f"/exercises/{mine}" not in page


async def test_a_deleted_exercises_last_entry_removed_during_the_totals(client, auth_headers):
    """After the sums and before its name is read: it's still with what was summed."""
    body = {"name": "Sled"}
    mine = (await client.post("/api/v1/exercises", headers=auth_headers, json=body)).json()["id"]
    await _log(client, auth_headers, entries=[_entry(mine, *_sets((5, 60)))])
    await client.delete(f"/api/v1/exercises/{mine}", headers=auth_headers)
    engine, removed = get_async_engine().sync_engine, []

    def remove(conn, cursor, statement, *args) -> None:
        if "GROUPING SETS" in statement and not removed:
            removed.append(statement)
            with sync_session() as s:
                s.exec(delete(Workout))
                s.commit()

    event.listen(engine, "after_cursor_execute", remove)
    try:
        found = await _totals(client, auth_headers)
    finally:
        event.remove(engine, "after_cursor_execute", remove)
    assert removed and found["total"]["volume_kg"] == 300
    assert [(e["name"], e["volume_kg"]) for e in found["exercises"]] == [("Sled", 300)]


async def test_the_first_and_last_days_there_are(client, auth_headers):
    """The week the first day is in starts before there are dates."""
    for day in ("0001-01-01", "0205-12-01"):
        await _log(client, auth_headers, done_on=day, entries=[_entry(CURL, *_sets((5, 10)))])
    for period in ("week", "month", "year"):
        for start in ("monday", "sunday"):
            found = await _totals(client, auth_headers, period=period, week_start=start)
            assert found["buckets"][0]["start"] == "0001-01-01" and found["total"]["sets"] == 2
    await signup_session(client)
    page = await client.get("/workouts/totals?span=all&period=week")
    assert page.status_code == 200 and page.text.count("<rect") <= MOST_BARS + 1


async def test_the_biggest_sets_there_can_be(client, auth_headers):
    most = {"reps": 10_000, "weight_kg": 1000, "duration_s": 86_400}
    await _log(client, auth_headers, entries=[_entry(CURL, *[most] * 100)] * 100)
    total = (await _totals(client, auth_headers))["total"]
    assert total["reps"] == 10**8 and total["volume_kg"] == 1e11
    assert total["duration_s"] == 864_000_000


async def test_one_rep_max(client, auth_headers):
    cases = [(1, 100, 100), (2, 100, 106.6667), (12, 100, 140), (13, 100, None), (5, None, None)]
    cases += [(5, 0, None), (1, 61.23496995, 61.235)]
    for n, (reps, kg, _) in enumerate(cases, start=1):
        sets = _sets((reps, kg))
        await _log(client, auth_headers, done_on=f"2026-11-{n:02}", entries=[_entry(CURL, *sets)])
    timed = {"duration_s": 30, "weight_kg": 100}
    await _log(client, auth_headers, done_on="2026-11-20", entries=[_entry(CURL, timed)])
    days = (await _progress(client, auth_headers))["days"]
    assert [d["one_rep_max_kg"] for d in days] == [*(most for *_, most in cases), None]
    assert days[5]["heaviest_kg"] is None  # 0 is no weight


async def test_equal_estimates_are_equal(client, auth_headers):
    """100 x 1.1 isn't quite 110 to a computer: that's no progress, and the heavier set wins."""
    for day, one in (("2026-11-01", (1, 110)), ("2026-11-02", (3, 100))):
        await _log(client, auth_headers, done_on=day, entries=[_entry(CURL, *_sets(one))])
    found = await _progress(client, auth_headers)
    assert [d["one_rep_max_kg"] for d in found["days"]] == [110, 110]
    assert found["one_rep_max"]["weight_kg"] == 110


async def test_progress(client, auth_headers):
    first = await _log(
        client,
        auth_headers,
        done_on="2026-11-01",
        entries=[
            _entry(CURL, *_sets((5, 60), (12, 50), (20, None))),
            _entry(DOG, {"duration_s": 5}),
            _entry(CURL, {"duration_s": 40, "weight_kg": 10}),
        ],
    )
    second = await _log(
        client, auth_headers, done_on="2026-11-08", entries=[_entry(CURL, *_sets((5, 60), (6, 60)))]
    )
    await _log(client, auth_headers, done_on="2026-11-09", entries=[_entry(CURL)])
    found = await _progress(client, auth_headers)
    # The most reps at the heaviest weight; the first time, of equals.
    heaviest = found["heaviest"]
    assert (heaviest["weight_kg"], heaviest["reps"]) == (60, 6)
    assert (heaviest["workout_id"], heaviest["done_on"]) == (second["id"], "2026-11-08")
    assert (found["one_rep_max"]["one_rep_max_kg"], found["one_rep_max"]["reps"]) == (72, 6)
    assert (found["most_reps"]["reps"], found["most_reps"]["weight_kg"]) == (20, None)
    assert found["longest"]["duration_s"] == 40
    assert found["longest"]["workout_id"] == first["id"]
    assert found["days"] == [
        {
            "done_on": "2026-11-01",
            "sets": 4,
            "reps": 37,
            "volume_kg": 900.0,
            "duration_s": 40,
            "heaviest_kg": 60.0,
            "most_reps": 20,
            "longest_s": 40,
            "one_rep_max_kg": 70.0,
        },
        {
            "done_on": "2026-11-08",
            "sets": 2,
            "reps": 11,
            "volume_kg": 660.0,
            "duration_s": 0,
            "heaviest_kg": 60.0,
            "most_reps": 6,
            "longest_s": None,
            "one_rep_max_kg": 72.0,
        },
    ]
    early = await _progress(client, auth_headers, last="2026-11-07")
    assert early["heaviest"]["reps"] == 5 and len(early["days"]) == 1
    assert (await _progress(client, auth_headers, first="2026-11-09"))["days"] == []
    r = await client.get(f"/api/v1/exercises/{uuid.uuid4()}/progress", headers=auth_headers)
    assert r.status_code == 404


async def test_the_first_of_equal_bests(client, auth_headers):
    for day in ("2026-11-08", "2026-11-01"):
        await _log(client, auth_headers, done_on=day, entries=[_entry(CURL, *_sets((5, 60)))])
    found = await _progress(client, auth_headers)
    for best in ("heaviest", "one_rep_max", "most_reps"):
        assert found[best]["done_on"] == "2026-11-01"


async def test_a_weight_of_zero_is_no_weight(client, auth_headers):
    for day, weight in (("2026-11-01", {}), ("2026-11-02", {"weight_kg": 0})):
        one = {"reps": 10, "duration_s": 30} | weight
        await _log(client, auth_headers, done_on=day, entries=[_entry(CURL, one)])
    found = await _progress(client, auth_headers)
    assert found["heaviest"] is None
    assert found["most_reps"]["done_on"] == found["longest"]["done_on"] == "2026-11-01"


async def test_they_are_each_users_own(logged, app):
    async with await other_client(app) as other:
        await signup(other, "other@example.com")
        headers = await _headers(other, "other@example.com")
        assert (await _totals(other, headers))["total"] == NOTHING
        assert (await _totals(other, headers, exercise_id=BENCH))["exercises"] == []
        assert (await _progress(other, headers, BENCH))["days"] == []


# --- The pages ------------------------------------------------------------------------------


async def test_the_totals_page(client, auth_headers):
    await signup_session(client)
    page = (await client.get("/workouts/totals")).text
    assert "Nothing logged lately" in page
    assert "Nothing logged yet" in (await client.get("/workouts/totals?span=all")).text
    today = datetime.now(UTC).date()
    for days in (3, 400):
        await _log(
            client,
            auth_headers,
            done_on=(today - timedelta(days=days)).isoformat(),
            entries=[_entry(BENCH, *_sets((10, 100))), _entry(DOG, {"duration_s": 90})],
        )
    page = (await client.get("/workouts/totals")).text
    assert page.count("<rect") <= 2  # from the first week with any, not the range's
    assert "1:30" in page and "0.0 h" not in page
    assert "1,000 kg" in page and "Chest" in page and "Open Yoga Poses" in page
    assert "Barbell Bench Press" in page and "2,000 kg" not in page
    assert "2,000 kg" in (await client.get("/workouts/totals?span=all")).text
    page = (await client.get("/workouts/totals?muscle=chest")).text
    assert "Only what works chest most" in page and "Downward" not in page
    page = (await client.get(f"/workouts/totals?exercise={DOG}")).text
    assert "both reps and a weight" in page  # no volume to chart
    assert "<rect" in (await client.get(f"/workouts/totals?exercise={DOG}&metric=time")).text
    # What isn't a choice is as if it were left out.
    odd = "period=day&metric=x&muscle=tail&exercise=x&span=x"
    assert "1,000 kg" in (await client.get(f"/workouts/totals?{odd}")).text
    # Nothing done with one that's never been logged, but it's still named, with its credit.
    page = (await client.get(f"/workouts/totals?exercise={CURL}")).text
    assert "Barbell Curl" in page and "Nothing logged for this lately" in page
    prefs = {"units": "imperial"}
    await client.patch("/api/v1/users/me/preferences", headers=auth_headers, json=prefs)
    assert "2,205 lb" in (await client.get("/workouts/totals")).text


async def test_an_exercises_page_shows_its_progress(client, auth_headers):
    await signup_session(client)
    url = f"/exercises/{CURL}"
    assert "Progress" not in (await client.get(url)).text
    await _log(client, auth_headers, done_on="2026-11-01", entries=[_entry(CURL)])
    assert "Progress" not in (await client.get(url)).text  # done, without sets
    await _log(client, auth_headers, done_on="2026-11-02", entries=[_entry(CURL, *_sets((6, 60)))])
    page = (await client.get(url)).text
    assert "Progress" in page and "72 kg" in page and "6 \u00d7 60 kg" in page
    assert "line-chart" not in page  # one day is no line
    await _log(client, auth_headers, done_on="2026-11-09", entries=[_entry(CURL, *_sets((5, 66)))])
    page = (await client.get(url)).text
    assert "line-chart" in page and "Estimated one-rep max, each day" in page
    assert "9 Nov 2026: 77 kg" in page
    for day in ("2026-11-01", "2026-11-03"):
        await _log(client, auth_headers, done_on=day, entries=[_entry(DOG, {"duration_s": 45})])
    assert "Longest set, each day" in (await client.get(f"/exercises/{DOG}")).text


@pytest.mark.parametrize("week_start", ["monday", "sunday"])
@pytest.mark.parametrize("day", ["2018-01-01", "0001-01-01"])
async def test_the_chart_of_an_old_history(client, auth_headers, day, week_start):
    """It ends where the history does, rather than showing years of nothing."""
    prefs = {"week_start": week_start}
    await client.patch("/api/v1/users/me/preferences", headers=auth_headers, json=prefs)
    await signup_session(client)
    await _log(client, auth_headers, done_on=day, entries=[_entry(CURL, *_sets((5, 60)))])
    for period in ("week", "month", "year"):
        page = (await client.get(f"/workouts/totals?span=all&period={period}")).text
        assert ": 300 kg</title></rect>" in page, period
        assert "The chart starts in" not in page
    # With something recent too, it shows that, and says it leaves the rest out.
    today = datetime.now(UTC).date().isoformat()
    await _log(client, auth_headers, done_on=today, entries=[_entry(CURL, *_sets((5, 80)))])
    page = (await client.get("/workouts/totals?span=all&period=week")).text
    assert ": 400 kg</title></rect>" in page and "The chart starts in" in page
    # What's recent has nothing of what's shown: the last that does is.
    await _log(client, auth_headers, done_on=today, entries=[_entry(DOG, {"duration_s": 60})])
    page = (await client.get("/workouts/totals?span=all&period=week&metric=volume")).text
    assert "<rect" in page


async def test_a_day_after_today(client, auth_headers, clock):
    """Logged on Monday, then the user moves to where it's still Sunday."""
    await signup_session(client)
    clock(datetime(2026, 12, 21, 2, tzinfo=UTC))

    async def move_to(zone: str) -> None:
        url = "/api/v1/users/me/preferences"
        r = await client.patch(url, headers=auth_headers, json={"time_zone": zone})
        assert r.status_code == 200, r.text

    await move_to("UTC")
    sets = _sets((5, 60))
    await _log(client, auth_headers, done_on="2026-12-21", entries=[_entry(CURL, *sets)])
    await move_to("America/Los_Angeles")
    for span in ("all", "default"):
        page = (await client.get(f"/workouts/totals?period=week&span={span}")).text
        assert "21 Dec 2026: 300 kg</title></rect>" in page


async def test_a_deleted_exercise_has_one_name_on_the_page(client, auth_headers):
    await signup_session(client)
    body = {"name": "Sled"}
    mine = (await client.post("/api/v1/exercises", headers=auth_headers, json=body)).json()["id"]
    url, first = f"/api/v1/exercises/{mine}", _entry(mine, *_sets((5, 60)))
    made = await _log(client, auth_headers, done_on="2020-01-01", entries=[first])
    await client.patch(url, headers=auth_headers, json={"name": "Prowler"})
    both = {"entries": [first, _entry(mine, *_sets((10, 60)))]}
    await client.patch(f"{API}/{made['id']}", headers=auth_headers, json=both)
    await client.delete(url, headers=auth_headers)
    for span in ("all", "default"):  # with its totals, and without any
        page = (await client.get(f"/workouts/totals?exercise={mine}&span={span}")).text
        assert "Only Prowler" in page and "Sled" not in page


async def test_an_exercise_that_isnt_one_is_no_filter(client, auth_headers):
    await signup_session(client)
    body = {"name": "Sled"}
    mine = (await client.post("/api/v1/exercises", headers=auth_headers, json=body)).json()["id"]
    await _log(client, auth_headers, done_on="2020-01-01", entries=[_entry(mine, *_sets((5, 60)))])
    await client.delete(f"/api/v1/exercises/{mine}", headers=auth_headers)
    await _log(client, auth_headers, entries=[_entry(CURL, *_sets((5, 80)))])
    page = (await client.get(f"/workouts/totals?exercise={uuid.uuid4()}")).text
    assert "Only" not in page and "400 kg" in page
    # A deleted one that was logged is, even before the range shown.
    page = (await client.get(f"/workouts/totals?exercise={mine}")).text
    assert "Only Sled" in page and "Nothing logged for this lately" in page
