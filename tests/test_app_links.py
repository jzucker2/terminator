"""The "Open in the app" links (app/services/app_links.py): the format, against the cases the phone
app copies (tests/app_link_cases.json), and the web app's pages, which show one only to users
with the app."""

import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from markupsafe import escape

from app.core.db import sync_session
from app.models import Device, Injury, StravaGear
from app.models.device import DevicePlatform
from app.services import app_links
from tests.test_activities import _add, _user_id
from tests.test_web import signup

CASES = json.loads((Path(__file__).parent / "app_link_cases.json").read_text())
SCREENS = {
    "activities": "activity",
    "injuries": "injury",
    "gear": "gear",
    "measurements": "measurements",
    "rotation": "rotation",
    "totals": "totals",
    "records": "records",
}
WITH_ID = {"activities", "injuries", "gear"}


def _read(link: str) -> tuple[str, str, str | None] | None:
    """A link as the docs say the app reads it: (server, screen, id), or None when it opens
    nothing. Written from the docs, not the code, so the cases check both."""
    parts = urlsplit(link)
    if (parts.scheme, parts.netloc) != ("terminator", "open"):
        return None
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    if query.get("v") != "1" or not query.get("server") or "page" not in query:
        return None
    first, _, item = query["page"].partition("/")
    if first not in SCREENS or bool(item) != (first in WITH_ID):
        return None
    if first in {"activities", "injuries"}:
        try:
            uuid.UUID(item)
        except ValueError:
            return None
    return query["server"], SCREENS[first], item or None


@pytest.mark.no_database
@pytest.mark.parametrize("case", CASES["links"], ids=lambda c: c["note"])
def test_each_link_is_made_as_written_down(case):
    first, _, item = case["page"].partition("/")
    made = app_links.link(case["server"], app_links.Page(first), item or None)
    assert made == case["link"]
    assert _read(made) == (case["server"].rstrip("/"), case["screen"], case["id"])


@pytest.mark.no_database
@pytest.mark.parametrize("case", CASES["refused"], ids=lambda c: c["because"])
def test_each_refused_one_opens_nothing(case):
    assert _read(case["link"]) is None


def _read_signup(link: str) -> tuple[str, str] | None:
    """An invite link as the docs say the app reads it: (server, code), or None."""
    parts = urlsplit(link)
    if (parts.scheme, parts.netloc) != ("terminator", "signup"):
        return None
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    if query.get("v") != "1" or not query.get("server") or not query.get("code"):
        return None
    return query["server"], query["code"]


@pytest.mark.no_database
@pytest.mark.parametrize("case", CASES["signup"], ids=lambda c: c["note"])
def test_each_invite_link_is_made_as_written_down(case):
    made = app_links.signup_link(case["server"], case["code"])
    assert made == case["link"]
    assert _read_signup(made) == (case["server"].rstrip("/"), case["code"])


@pytest.mark.no_database
@pytest.mark.parametrize("case", CASES["signup_refused"], ids=lambda c: c["because"])
def test_each_refused_invite_link_opens_nothing(case):
    assert _read_signup(case["link"]) is None


@pytest.mark.no_database
def test_the_cases_cover_every_page_and_say_what_they_are():
    assert {c["page"].partition("/")[0] for c in CASES["links"]} == {
        p.value for p in app_links.Page
    }
    assert set(SCREENS) == {p.value for p in app_links.Page}
    assert {p.value for p in app_links.WITH_ID} == WITH_ID
    assert CASES["about"]
    for refused in (CASES["refused"], CASES["signup_refused"]):
        assert refused and all(c["because"] and c["link"] for c in refused)
    assert CASES["signup"] and all(c["code"].startswith("inv_") for c in CASES["signup"])


@pytest.mark.no_database
def test_a_page_of_one_thing_needs_its_id_and_a_list_takes_none():
    with pytest.raises(ValueError):
        app_links.path(app_links.Page.activity)
    with pytest.raises(ValueError):
        app_links.path(app_links.Page.totals, "extra")


async def test_the_pages_link_to_the_app_only_for_its_users(client):
    await signup(client)
    user_id = _user_id()
    activity = _add(user_id, 1, datetime(2026, 12, 1, 7, tzinfo=UTC), name="Morning Run")
    with sync_session() as s:
        injury = Injury(user_id=user_id, name="Sprained ankle", started_on=date(2026, 12, 1))
        s.add(injury)
        s.add(
            StravaGear(
                user_id=user_id,
                athlete_id=4242,
                strava_id="g1",
                kind="shoe",
                name="Trail shoes",
                fetched_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
        s.commit()
        injury_id = injury.id
    pages = {
        f"/activities/{activity}": f"activities/{activity}",
        f"/injuries/{injury_id}": f"injuries/{injury_id}",
        "/gear/g1": "gear/g1",
        "/measurements": "measurements",
        "/rotation": "rotation",
        "/totals": "totals",
        "/records": "records",
    }

    # No phone app: no link that would do nothing.
    for url in pages:
        r = await client.get(url)
        assert r.status_code == 200, url
        assert "Open in the app" not in r.text and "terminator://open" not in r.text, url

    with sync_session() as s:
        s.add(
            Device(
                user_id=user_id,
                name="Phone",
                platform=DevicePlatform.ios,
                last_seen_at=datetime.now(UTC),
            )
        )
        s.commit()
    for url, page in pages.items():
        r = await client.get(url)
        first, _, item = page.partition("/")
        link = app_links.link("http://test/", app_links.Page(first), item or None)
        # Hidden until app.js shows it on an iPhone or iPad, where it does something.
        assert f'href="{escape(link)}" data-ios-only hidden' in r.text, url
        assert _read(link) == ("http://test", SCREENS[first], item or None)


@pytest.mark.no_database
def test_the_link_shows_only_on_an_iphone_or_ipad():
    """app.js shows `data-ios-only` on iOS and iPadOS only, and the CSS keeps `hidden` hidden
    on a `.button` (which is inline-block) until it does."""
    static = Path(__file__).parent.parent / "app" / "web" / "static"
    script = (static / "app.js").read_text()
    assert '"[data-ios-only]"' in script and "navigator.maxTouchPoints > 1" in script
    assert "[hidden] { display: none !important; }" in (static / "app.css").read_text()
