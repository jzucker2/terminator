"""Details versions: full details stored under an older DETAILS_VERSION count as missing, so
backfills and the nightly trickle fetch them again. Strava is FakeStrava."""

import importlib.util
from pathlib import Path
from unittest import mock

import pytest
from sqlalchemy import text
from sqlmodel import col, select, update
from stravalib.model import DetailedActivity

from app.core.db import sync_session
from app.models import StravaActivity
from app.services import strava
from app.worker import followups
from tests.fakes import FakeStrava, make_activity
from tests.test_activities import _user_id
from tests.test_rename import _activity
from tests.test_web import _api_headers, csrf, link_strava, signup


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    # Older than FOLLOWUP_MAX_AGE_DAYS: syncs queue no details jobs, so only we fetch.
    f = FakeStrava(activities=[make_activity(20 + i, days_ago=10 + i) for i in range(3)])
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def linked(client, fake):
    await signup(client)
    await link_strava(client)
    return client


def _set_version(strava_id: int, version: int | None) -> None:
    with sync_session() as s:
        s.exec(
            update(StravaActivity)
            .where(col(StravaActivity.strava_id) == strava_id)
            .values(details_version=version)
        )
        s.commit()


def _missing(user_id) -> set[int]:
    with sync_session() as s:
        ids = {a for a, _ in strava.missing_details(s, user_id, 100)}
        rows = s.exec(select(StravaActivity).where(col(StravaActivity.id).in_(ids)))
        return {a.strava_id for a in rows}


def test_detail_values_change_needs_a_version_bump():
    """A tripwire: what full details store changed. If it changed what's taken from them,
    bump DETAILS_VERSION (services/strava.py) so stored details are fetched again, then
    update this test; if not (a rename, say), update only this test."""
    keys = set(strava.detail_values(DetailedActivity.model_validate(make_activity(1))))
    assert (strava.DETAILS_VERSION, keys) == (
        1,
        {
            "device_name",
            "description",
            "calories_kcal",
            "average_temp_c",
            "perceived_exertion",
            "details_fetched_at",
            "details_version",
            "details_gone_at",
        },
    )


async def test_fetching_stores_the_version_and_older_ones_count_as_missing(linked, monkeypatch):
    user_id = _user_id()
    assert _missing(user_id) == {20, 21, 22}  # summaries only
    for strava_id in (20, 21, 22):
        assert followups.fetch_details(str(_activity(strava_id).id)) == "fetched"
        assert _activity(strava_id).details_version == strava.DETAILS_VERSION
    assert _missing(user_id) == set()

    # A newer version: everything stored under 1 is missing again; a job fetches it again
    # even with only_missing, and stores the new version.
    monkeypatch.setattr(strava, "DETAILS_VERSION", 2)
    assert _missing(user_id) == {20, 21, 22}
    assert strava.needs_details(_activity(20))
    assert followups.fetch_details(str(_activity(20).id)) == "fetched"
    assert _activity(20).details_version == 2
    assert _missing(user_id) == {21, 22}
    assert followups.fetch_details(str(_activity(20).id)) == "had_details"


async def test_backfill_fetches_outdated_details_again(linked, monkeypatch):
    user_id = _user_id()
    for strava_id in (20, 21, 22):
        followups.fetch_details(str(_activity(strava_id).id))
    _set_version(21, None)  # as if fetched before versions (the migration sets these to 1)
    assert _missing(user_id) == {21}

    result = followups.backfill_details(str(user_id), 10)
    assert result["queued"] == 1  # the queue in tests runs jobs inline
    assert _missing(user_id) == set()
    assert _activity(21).details_version == strava.DETAILS_VERSION


async def test_its_not_in_the_api(linked):
    followups.fetch_details(str(_activity(20).id))
    headers = await _api_headers(linked)
    item = (await linked.get("/api/v1/activities", headers=headers)).json()["items"][0]
    assert "details_fetched_at" in item and "details_version" not in item
    one = (await linked.get(f"/api/v1/activities/{_activity(20).id}", headers=headers)).json()
    assert "details_version" not in one and "details_gone_at" not in one


async def test_activity_page_and_settings_say_so(linked, monkeypatch):
    activity = _activity(20)
    followups.fetch_details(str(activity.id))
    url = f"/activities/{activity.id}"
    page = (await linked.get(url)).text
    assert "Last fetched" in page and "fetched again" not in page
    assert "All of yours have them" not in (await linked.get("/settings")).text  # 21, 22

    monkeypatch.setattr(strava, "DETAILS_VERSION", 2)
    page = (await linked.get(url)).text
    assert "last changed what it stores from them: they'll be fetched again." in page
    settings = (await linked.get("/settings")).text
    assert "<strong>3</strong> of yours have none yet, or have them from before" in settings

    r = await linked.post(f"{url}/details", data={"csrf": csrf(linked)})
    assert r.status_code == 303
    assert "fetched again" not in (await linked.get(url)).text


def test_migration_marks_fetched_details_as_version_1(linked):
    """The UPDATE in the details_version migration: fetched rows get 1, others stay None."""
    followups.fetch_details(str(_activity(20).id))
    _set_version(20, None)
    path = next(Path("alembic/versions").glob("*_details_version.py"))
    spec = importlib.util.spec_from_file_location("details_version_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    executed: list[str] = []
    with (
        mock.patch.object(module.op, "add_column"),
        mock.patch.object(module.op, "execute", side_effect=executed.append),
    ):
        module.upgrade()
    with sync_session() as s:
        for sql in executed:
            s.execute(text(sql))
        s.commit()
    assert (_activity(20).details_version, _activity(21).details_version) == (1, None)
