"""A full sync that stops partway (a deploy, a crash, a Strava outage) resumes where it stopped,
instead of paging through Strava from the newest activity again."""

from datetime import datetime

import pytest
from sqlmodel import select

from app.core.db import sync_session
from app.models import StravaAccount, StravaActivity
from app.services import strava
from tests.fakes import FakeStrava, make_activity
from tests.test_strava import _link
from tests.test_web import make_superuser

SYNC = "/api/v1/strava/sync"


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    # Five activities, newest first: 1 (a day ago) ... 5 (five days ago).
    f = FakeStrava(activities=[make_activity(i, days_ago=i) for i in range(1, 6)])
    monkeypatch.setattr(strava, "new_client", f)
    monkeypatch.setattr(strava, "BATCH_SIZE", 2)  # a batch is committed every 2 activities
    return f


def _account() -> StravaAccount:
    with sync_session() as s:
        return s.exec(select(StravaAccount)).one()


def _stored() -> set[int]:
    with sync_session() as s:
        return set(s.exec(select(StravaActivity.strava_id)))


def _start(fake: FakeStrava, strava_id: int) -> datetime:
    return next(
        datetime.fromisoformat(a["start_date"]) for a in fake.activities if a["id"] == strava_id
    )


def _listings(fake: FakeStrava) -> list[dict]:
    return [c[1] for c in fake.calls if c[0] == "get_activities"]


async def test_a_stopped_full_sync_resumes_where_it_stopped(client, auth_headers, fake):
    fake.fail_after = 3  # Strava fails on the 4th activity: one batch (1, 2) was committed
    body = await _link(client, auth_headers, fake)
    r = await client.get(f"/api/v1/jobs/{body['sync_job_id']}", headers=auth_headers)
    assert r.json()["status"] == "failed"
    account = _account()
    assert _stored() == {1, 2}
    assert account.backfill_before == _start(fake, 2)  # the oldest stored so far
    first_began = account.backfill_started_at
    assert first_began is not None and account.last_synced_at is None

    fake.fail_after = None
    r = await client.post(SYNC, headers=auth_headers)
    result = (await client.get(f"/api/v1/jobs/{r.json()['job_id']}", headers=auth_headers)).json()
    listing = _listings(fake)[-1]
    # Carried on from there (with a second's overlap), not from the newest activity.
    assert listing["after"] is None
    assert listing["before"] is not None and listing["before"] > _start(fake, 2)
    assert result["result"]["full"] is True and result["result"]["resumed_before"] is not None
    assert result["result"]["synced"] == 4  # 2 (the overlap), 3, 4, 5; not 1 again
    assert _stored() == {1, 2, 3, 4, 5}

    # Finished: nothing left to resume, and it counts from when the first attempt began, so
    # whatever was uploaded meanwhile is inside the next incremental sync's window.
    account = _account()
    assert account.backfill_before is None and account.backfill_started_at is None
    assert account.last_synced_at == first_began

    await client.post(SYNC, headers=auth_headers)
    listing = _listings(fake)[-1]
    assert listing["after"] is not None and listing["before"] is None  # incremental now


async def test_it_resumes_again_if_it_stops_again(client, auth_headers, fake):
    fake.fail_after = 3
    await _link(client, auth_headers, fake)
    first_began = _account().backfill_started_at
    fake.fail_after = 2  # the resumed run stops too, after one more batch (2, 3)
    await client.post(SYNC, headers=auth_headers)
    account = _account()
    assert account.backfill_before == _start(fake, 3)
    assert account.backfill_started_at == first_began  # still the first attempt's start
    fake.fail_after = None
    await client.post(SYNC, headers=auth_headers)
    assert _stored() == {1, 2, 3, 4, 5}
    assert _account().last_synced_at == first_began


async def test_an_incremental_sync_leaves_an_unfinished_full_sync_alone(client, auth_headers, fake):
    make_superuser()  # full syncs are theirs only
    await _link(client, auth_headers, fake)  # a full sync that finished
    fake.fail_after = 3
    await client.post(SYNC, headers=auth_headers, params={"full": "true"})  # one that didn't
    place = _account().backfill_before
    assert place is not None
    fake.fail_after = None
    await client.post(SYNC, headers=auth_headers)  # incremental: finishes, place kept
    assert _listings(fake)[-1]["after"] is not None
    assert _account().backfill_before == place
    await client.post(SYNC, headers=auth_headers, params={"full": "true"})  # resumes it
    assert _listings(fake)[-1]["before"] is not None
    assert _account().backfill_before is None


async def test_linking_another_athlete_forgets_the_place(client, auth_headers, fake):
    fake.fail_after = 3
    await _link(client, auth_headers, fake)
    assert _account().backfill_before is not None
    fake.fail_after = None
    fake.athlete_id = 111
    fake.activities = [make_activity(9, days_ago=1)]
    await _link(client, auth_headers, fake)
    assert _listings(fake)[-1]["before"] is None  # a fresh full sync for the new athlete
    account = _account()
    assert account.backfill_before is None and account.backfill_started_at is None
    assert _stored() == {9}


async def test_a_stale_place_is_dropped_and_the_full_sync_starts_over(client, auth_headers, fake):
    from datetime import timedelta

    fake.fail_after = 3
    await _link(client, auth_headers, fake)
    # That full sync began longer ago than RESUME_WITHIN.
    long_ago = _account().backfill_started_at - strava.RESUME_WITHIN - timedelta(minutes=1)
    with sync_session() as s:
        row = s.exec(select(StravaAccount)).one()
        row.backfill_started_at = long_ago
        s.add(row)
        s.commit()

    fake.fail_after = 4  # the fresh one stops partway too, after two batches (1, 2), (3, 4)
    await client.post(SYNC, headers=auth_headers)
    assert _listings(fake)[-1]["before"] is None  # from the newest activity again
    account = _account()
    # Its own place, not the stale one (activity 2's, which would otherwise stay).
    assert account.backfill_before == _start(fake, 4)
    assert account.backfill_started_at is not None and account.backfill_started_at > long_ago
    fake.fail_after = None
    await client.post(SYNC, headers=auth_headers)
    assert _listings(fake)[-1]["before"] is not None  # and that one resumes
    assert _stored() == {1, 2, 3, 4, 5}
    assert _account().last_synced_at == account.backfill_started_at
