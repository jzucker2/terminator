"""GET /activities: reads stored activities only, never Strava."""

import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlmodel import select

from app.core.config import get_settings
from app.core.db import sync_session
from app.models import StravaActivity, User

URL = "/api/v1/activities"


def _user_id(email: str = "runner@example.com") -> uuid.UUID:
    with sync_session() as s:
        return s.exec(select(User).where(User.email == email)).one().id


def _add(user_id: uuid.UUID, strava_id: int, start: datetime | None, **extra) -> uuid.UUID:
    activity = StravaActivity(
        user_id=user_id,
        strava_id=strava_id,
        name=extra.pop("name", f"Activity {strava_id}"),
        sport_type=extra.pop("sport_type", "Run"),
        start_date=start,
        distance_m=extra.pop("distance_m", 5000.0),
        raw={"id": strava_id, "kudos_count": 3},
        **extra,
    )
    with sync_session() as s:
        s.add(activity)
        s.commit()
        return activity.id


@pytest.fixture
async def other_headers(client) -> dict[str, str]:
    creds = {"email": "other@example.com", "password": "otherpass123"}
    await client.post("/api/v1/auth/register", json=creds)
    r = await client.post(
        "/api/v1/auth/login", data={"username": creds["email"], "password": creds["password"]}
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def seeded(auth_headers) -> dict[int, uuid.UUID]:
    """Four activities for the logged-in user: three dated runs/rides and one undated."""
    uid = _user_id()
    return {
        1: _add(uid, 1, datetime(2026, 1, 10, 8, tzinfo=UTC)),
        2: _add(uid, 2, datetime(2026, 2, 10, 8, tzinfo=UTC), sport_type="Ride"),
        3: _add(uid, 3, datetime(2026, 3, 10, 8, tzinfo=UTC)),
        4: _add(uid, 4, None),
    }


def _ids(body: dict) -> list[int]:
    return [item["strava_id"] for item in body["items"]]


async def test_requires_auth(client):
    r = await client.get(URL)
    assert r.status_code == 401


async def test_empty(client, auth_headers):
    r = await client.get(URL, headers=auth_headers)
    assert r.status_code == 200
    assert r.json() == {"items": [], "total": 0, "limit": 50, "offset": 0, "next_cursor": None}


async def test_newest_first_with_undated_last(client, auth_headers, seeded):
    r = await client.get(URL, headers=auth_headers)
    body = r.json()
    assert body["total"] == 4
    assert _ids(body) == [3, 2, 1, 4]
    assert "raw" not in body["items"][0]  # list view stays light


async def test_pagination(client, auth_headers, seeded):
    r = await client.get(URL, headers=auth_headers, params={"limit": 2, "offset": 1})
    body = r.json()
    assert _ids(body) == [2, 1]
    assert (body["total"], body["limit"], body["offset"]) == (4, 2, 1)


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"offset": -1}])
async def test_bad_paging_rejected(client, auth_headers, params):
    r = await client.get(URL, headers=auth_headers, params=params)
    assert r.status_code == 422


async def test_filter_sport_type(client, auth_headers, seeded):
    r = await client.get(URL, headers=auth_headers, params={"sport_type": "Ride"})
    assert _ids(r.json()) == [2]
    assert r.json()["total"] == 1


async def test_filter_date_range(client, auth_headers, seeded):
    # `after` is inclusive, `before` exclusive; plain dates and naive times are UTC.
    params = {"after": "2026-02-10T08:00:00", "before": "2026-03-10T08:00:00Z"}
    r = await client.get(URL, headers=auth_headers, params=params)
    assert _ids(r.json()) == [2]

    r = await client.get(URL, headers=auth_headers, params={"after": "2026-02-01"})
    assert _ids(r.json()) == [3, 2]


async def test_naive_filters_use_server_timezone(client, auth_headers, seeded, monkeypatch):
    # Activity 2 starts 2026-02-10 08:00 UTC, which is 03:00 in New York.
    params = {"after": "2026-02-01", "before": "2026-02-10T04:00:00"}
    r = await client.get(URL, headers=auth_headers, params=params)
    assert _ids(r.json()) == []  # read as UTC: 04:00 UTC is before the start

    monkeypatch.setattr(get_settings(), "timezone", ZoneInfo("America/New_York"))
    r = await client.get(URL, headers=auth_headers, params=params)
    assert _ids(r.json()) == [2]  # read as New York: 09:00 UTC

    # An explicit offset always wins.
    params["before"] = "2026-02-10T04:00:00Z"
    r = await client.get(URL, headers=auth_headers, params=params)
    assert _ids(r.json()) == []


async def test_only_own_activities(client, auth_headers, other_headers, seeded):
    _add(_user_id("other@example.com"), 99, datetime(2026, 4, 1, tzinfo=UTC))
    r = await client.get(URL, headers=auth_headers)
    assert 99 not in _ids(r.json())
    r = await client.get(URL, headers=other_headers)
    assert _ids(r.json()) == [99]


async def test_get_one_includes_raw(client, auth_headers, seeded):
    r = await client.get(f"{URL}/{seeded[1]}", headers=auth_headers)
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == str(seeded[1])
    assert body["strava_id"] == 1
    assert body["distance_m"] == pytest.approx(5000.0)
    assert body["raw"] == {"id": 1, "kudos_count": 3}
    assert body["updated_at"]


async def test_get_one_hides_other_users_activity(client, other_headers, seeded):
    r = await client.get(f"{URL}/{seeded[1]}", headers=other_headers)
    assert r.status_code == 404


async def test_get_one_missing(client, auth_headers):
    r = await client.get(f"{URL}/{uuid.uuid4()}", headers=auth_headers)
    assert r.status_code == 404
    r = await client.get(f"{URL}/not-a-uuid", headers=auth_headers)
    assert r.status_code == 422


async def test_strava_listing_matches(client, auth_headers, seeded):
    a = (await client.get(URL, headers=auth_headers)).json()
    b = (await client.get("/api/v1/strava/activities", headers=auth_headers)).json()
    assert a == b


# --- GET /activities/count ------------------------------------------------------------

COUNT_URL = f"{URL}/count"


async def test_count_requires_auth(client):
    r = await client.get(COUNT_URL)
    assert r.status_code == 401


async def test_count_empty(client, auth_headers):
    r = await client.get(COUNT_URL, headers=auth_headers)
    assert r.status_code == 200
    assert r.json() == {"count": 0, "by_sport_type": {}}


async def test_count_all_by_sport_type_largest_first(client, auth_headers, seeded):
    body = (await client.get(COUNT_URL, headers=auth_headers)).json()
    assert body["count"] == 4
    assert list(body["by_sport_type"].items()) == [("Run", 3), ("Ride", 1)]


async def test_count_date_range(client, auth_headers, seeded):
    params = {"after": "2026-02-01", "before": "2026-04-01"}
    body = (await client.get(COUNT_URL, headers=auth_headers, params=params)).json()
    assert body == {"count": 2, "by_sport_type": {"Ride": 1, "Run": 1}}  # ties sorted by name


async def test_count_several_sport_types(client, auth_headers, seeded):
    _add(_user_id(), 5, datetime(2026, 5, 1, tzinfo=UTC), sport_type="Swim")
    params = [("sport_type", "Ride"), ("sport_type", "Swim")]
    body = (await client.get(COUNT_URL, headers=auth_headers, params=params)).json()
    assert body == {"count": 2, "by_sport_type": {"Ride": 1, "Swim": 1}}


async def test_count_missing_sport_type_is_unknown(client, auth_headers):
    _add(_user_id(), 6, datetime(2026, 5, 1, tzinfo=UTC), sport_type=None)
    body = (await client.get(COUNT_URL, headers=auth_headers)).json()
    assert body == {"count": 1, "by_sport_type": {"unknown": 1}}


@pytest.fixture
def flagged(auth_headers) -> None:
    uid = _user_id()
    day = datetime(2026, 6, 1, tzinfo=UTC)
    _add(uid, 10, day, sport_type="Ride", commute=True, trainer=False)
    _add(uid, 11, day, sport_type="VirtualRide", trainer=True, commute=False)
    _add(uid, 12, day, manual=True, private=True)


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"commute": "true"}, [10]),
        ({"commute": "false"}, [11]),  # 12 has no commute flag, so it matches neither
        ({"trainer": "true"}, [11]),
        ({"manual": "true"}, [12]),
        ({"private": "true"}, [12]),
        ({"sport_type": "Ride", "commute": "true"}, [10]),
        ({"sport_type": "Ride", "trainer": "true"}, []),
    ],
)
async def test_flag_filters_list_and_count(client, auth_headers, flagged, params, expected):
    listed = (await client.get(URL, headers=auth_headers, params=params)).json()
    assert sorted(_ids(listed)) == expected
    counted = (await client.get(COUNT_URL, headers=auth_headers, params=params)).json()
    assert counted["count"] == len(expected) == listed["total"]


async def test_list_accepts_several_sport_types(client, auth_headers, seeded):
    params = [("sport_type", "Ride"), ("sport_type", "Run")]
    r = await client.get(URL, headers=auth_headers, params=params)
    assert r.json()["total"] == 4


async def test_count_only_own(client, auth_headers, other_headers, seeded):
    body = (await client.get(COUNT_URL, headers=other_headers)).json()
    assert body["count"] == 0


@pytest.mark.parametrize("params", [{"commute": "maybe"}, {"after": "not-a-date"}])
async def test_count_bad_params(client, auth_headers, params):
    r = await client.get(COUNT_URL, headers=auth_headers, params=params)
    assert r.status_code == 422


async def test_count_uses_server_timezone(client, auth_headers, seeded, monkeypatch):
    params = {"after": "2026-02-01", "before": "2026-02-10T04:00:00"}
    assert (await client.get(COUNT_URL, headers=auth_headers, params=params)).json()["count"] == 0
    monkeypatch.setattr(get_settings(), "timezone", ZoneInfo("America/New_York"))
    assert (await client.get(COUNT_URL, headers=auth_headers, params=params)).json()["count"] == 1


@pytest.fixture
def untyped(auth_headers) -> None:
    """One Run plus two activities with no sport type: NULL and an empty string."""
    uid = _user_id()
    day = datetime(2026, 7, 1, tzinfo=UTC)
    _add(uid, 20, day)
    _add(uid, 21, day, sport_type=None)
    _add(uid, 22, day, sport_type="")


async def test_unknown_key_round_trips_as_filter(client, auth_headers, untyped):
    # Every key the count returns must work as a sport_type filter for the same rows.
    counts = (await client.get(COUNT_URL, headers=auth_headers)).json()["by_sport_type"]
    assert counts == {"unknown": 2, "Run": 1}
    for sport, n in counts.items():
        params = {"sport_type": sport}
        listed = (await client.get(URL, headers=auth_headers, params=params)).json()
        counted = (await client.get(COUNT_URL, headers=auth_headers, params=params)).json()
        assert listed["total"] == counted["count"] == n, sport


async def test_unknown_combines_with_named_types(client, auth_headers, untyped):
    params = [("sport_type", "unknown"), ("sport_type", "Run")]
    body = (await client.get(URL, headers=auth_headers, params=params)).json()
    assert sorted(_ids(body)) == [20, 21, 22]
