"""The example payloads in docs/push-notifications.md ("The payload") are what the server sends,
and there's one of every kind.

The iOS app copies them into its tests as they are (its `ServerPayloadTests`), so its tests
read what the server documents: this builds the activities the examples describe, sends their
notifications (and a sample and a test) through a fake APNs, and compares each body with its
example, whole. A change to a payload fails here until the docs show it, and a new kind
(`push.Category`) until it has an example (and then the app copies them again).
"""

import json
import re
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from app.core.db import sync_session
from app.core.security import encrypt
from app.models import Device, Injury, StravaAccount, StravaActivity, StravaGear, User
from app.services import push
from app.worker import followups
from tests.test_activities import _user_id
from tests.test_conditions import NOW
from tests.test_push import TOKEN, fake_apns, public_key  # noqa: F401 (fixtures)

DOCS = Path(__file__).resolve().parent.parent / "docs" / "push-notifications.md"
# The activities the examples describe.
RUN_ID = uuid.UUID("6f0c1d2e-8a4b-4c3d-9e5f-1a2b3c4d5e6f")
WORKOUT_ID = uuid.UUID("2b7e4f1a-3c5d-4e6f-8a9b-0c1d2e3f4a5b")
YOGA_ID = uuid.UUID("9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a")
# The check-in reminder's two current injuries, oldest first.
INJURY_IDS = (
    uuid.UUID("4a1b2c3d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"),
    uuid.UUID("7e6d5c4b-3a2f-4e1d-9c8b-7a6f5e4d3c2b"),
)


def _kind(payload: dict) -> tuple[str, bool]:
    """Which kind of notification a payload is: its category, and whether it's a sample."""
    return payload["aps"]["category"], payload["terminator"].get("sample", False)


def _examples() -> dict[tuple[str, bool], dict]:
    """The JSON examples under "### The payload", by kind (one each)."""
    text = DOCS.read_text()
    section = text[text.index("### The payload") :]
    section = section[: section.index("\n### ", 1)]
    found = [json.loads(block) for block in re.findall(r"```json\n(.*?)```", section, re.S)]
    by_kind = {_kind(p): p for p in found}
    assert len(by_kind) == len(found), "two examples of the same kind"
    return by_kind


@pytest.mark.no_database
def test_the_wording_table_is_what_the_server_says():
    """docs/push-notifications.md's "Wording": each kind's name, and its body, as the code has
    them (the source of truth the app takes its words from)."""
    text = DOCS.read_text()
    section = text[text.index("### Wording") :]
    section = section[: section.index("\n### ", 1)]
    row = r"^\| `(terminator\.[\w.]+)` \| (.+?) \| (.+?) \| (.+?) \|$"
    rows = {c: (name, title, body) for c, name, title, body in re.findall(row, section, re.M)}
    assert set(rows) == {c.value for c in push.Category}
    hello = push.hello_payload()["aps"]["alert"]
    for category in push.Category:
        name, title, body = rows[category.value]
        assert name == push.KIND_LABELS[category], category
        if category is push.Category.test:
            assert (title, body) == (hello["title"], hello["body"])
        else:
            assert body == push.BODIES[category], category
        if category in push.TITLES:  # not about one activity: a title of its own
            assert title == push.TITLES[category], category
    assert '"Sample: "' in section and push.SAMPLE_TITLE == "Sample: "


@pytest.mark.no_database
def test_every_kind_has_an_example():
    kinds = {category for category, _ in _examples()}
    assert kinds == {c.value for c in push.Category}
    assert any(sample for _, sample in _examples())


def _the_activities() -> uuid.UUID:
    """A user with notifications and the post-run stretch on (their defaults), Strava linked
    with write access, two pairs of shoes and a phone (its id returned), and the examples'
    activities: the run (Strava's name, its primary shoes, which count as missing, recorded on a
    Garmin, no stretch after it), and before it a workout and a yoga session."""
    user_id = _user_id()
    with sync_session() as s:
        user = s.get(User, user_id)
        user.notify_new_activities = True
        assert user.stretch_reminders  # on by default
        user.notify_sync_done = user.check_in_reminders = True
        for injury_id, days in zip(INJURY_IDS, (30, 4), strict=True):
            s.add(
                Injury(
                    id=injury_id,
                    user_id=user_id,
                    name="Sprained ankle",
                    started_on=NOW.date() - timedelta(days=days),
                )
            )
        s.add(user)
        s.add(
            StravaAccount(
                user_id=user_id,
                athlete_id=4242,
                scope="read,activity:read_all,activity:write",
                access_token_enc=encrypt("a"),
                refresh_token_enc=encrypt("r"),
                expires_at=NOW + timedelta(hours=6),
            )
        )
        for gear_id, name, primary in (
            ("g12345", "Pegasus 41", True),
            ("g67890", "Vaporfly 3", False),
        ):
            s.add(
                StravaGear(
                    user_id=user_id,
                    athlete_id=4242,
                    strava_id=gear_id,
                    kind="shoe",
                    name=name,
                    primary=primary,
                    fetched_at=NOW,
                )
            )
        device = Device(
            user_id=user_id, name="Phone", platform="ios", push_token=TOKEN, last_seen_at=NOW
        )
        s.add(device)
        for strava_id, (activity_id, sport, name) in enumerate(
            ((WORKOUT_ID, "Workout", "Evening Workout"), (YOGA_ID, "Yoga", "Morning Yoga")), 2
        ):
            s.add(
                StravaActivity(
                    id=activity_id,
                    strava_id=strava_id,
                    user_id=user_id,
                    athlete_id=4242,
                    name=name,
                    sport_type=sport,
                    start_date=NOW - timedelta(hours=strava_id * 3),
                    elapsed_time_s=30 * 60,
                    details_fetched_at=NOW,
                    raw={},
                )
            )
        s.add(
            StravaActivity(
                id=RUN_ID,
                strava_id=1,
                user_id=user_id,
                athlete_id=4242,
                name="Morning Run",
                sport_type="Run",
                start_date=NOW - timedelta(minutes=70),
                elapsed_time_s=40 * 60,
                gear_id="g12345",
                device_name="Garmin Forerunner 265",
                details_fetched_at=NOW,
                raw={},
            )
        )
        s.commit()
        return device.id


async def test_the_documented_payloads_are_what_is_sent(auth_headers, fake_apns, in_worker):
    device_id = _the_activities()
    assert followups.send_push(str(RUN_ID)) == "sent"  # the run's two: shoes, then name
    # Its stretch reminder, once due (as the job that waited for its details sends it).
    assert followups.send_stretch_reminder(str(RUN_ID), True) == "sent"
    assert followups.send_push(str(WORKOUT_ID)) == "sent"
    assert followups.send_push(str(YOGA_ID)) == "sent"
    user_id = str(_user_id())
    assert followups.send_test_push(user_id, str(device_id), "yoga") == "sent"  # a sample
    assert followups.send_test_push(user_id, str(device_id)) == "sent"
    assert followups.send_sync_done(user_id, True, 12) == "sent"  # a full sync, 12 new
    assert followups.send_check_in_reminder(user_id, NOW.date().isoformat()) == "sent"
    sent = fake_apns.bodies()
    assert {_kind(p): p for p in sent} == _examples()
    assert len(sent) == len(_examples())
