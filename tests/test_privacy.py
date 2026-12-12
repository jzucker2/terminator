"""The privacy page (/privacy): public, and it says what this server keeps and sends."""

import pytest

from app.core.config import get_settings
from tests.test_web import signup


async def test_public_and_linked(client):
    r = await client.get("/privacy")
    assert r.status_code == 200
    assert "<h1>Privacy</h1>" in r.text
    assert "ask whoever runs this server" in r.text  # no contact set
    assert 'href="/privacy"' in (await client.get("/register")).text
    await signup(client)
    assert 'href="/privacy"' in (await client.get("/settings")).text  # the footer


async def test_contact(client, monkeypatch):
    for contact, shown in (
        ("privacy@example.com", 'href="mailto:privacy@example.com"'),
        ("https://example.com/contact", 'href="https://example.com/contact"'),
        ("Ada, at the club", "Ada, at the club"),
        ("javascript:alert(1)", "javascript:alert(1)."),  # text, never a link
    ):
        monkeypatch.setattr(get_settings(), "privacy_contact", contact)
        page = (await client.get("/privacy")).text
        assert shown in page
        assert 'href="javascript' not in page


async def test_lookups_named_only_when_configured(client, monkeypatch):
    from pydantic import SecretStr

    monkeypatch.setattr(get_settings(), "nws_user_agent", None)
    monkeypatch.setattr(get_settings(), "airnow_api_key", None)
    page = (await client.get("/privacy")).text
    assert "National Weather Service" not in page and "AirNow" not in page

    monkeypatch.setattr(get_settings(), "nws_user_agent", "terminator (ops@example.com)")
    page = (await client.get("/privacy")).text  # weather only: kept and sent agree
    assert "<strong>Weather</strong> at the start" in page and "National Weather Service" in page
    assert "air quality" not in page.lower()

    monkeypatch.setattr(get_settings(), "nws_user_agent", None)
    monkeypatch.setattr(get_settings(), "airnow_api_key", SecretStr("made-up-key"))
    page = (await client.get("/privacy")).text  # air quality only
    assert "<strong>Air quality</strong> at the start" in page and "AirNow" in page
    assert "Weather" not in page

    monkeypatch.setattr(get_settings(), "nws_user_agent", "terminator (ops@example.com)")
    page = (await client.get("/privacy")).text
    assert "<strong>Weather and air quality</strong>" in page
    assert "National Weather Service" in page and "AirNow" in page


async def test_injuries_are_named_as_kept_and_never_sent(client):
    page = (await client.get("/privacy")).text
    assert "<strong>Injuries</strong> you record" in page
    assert "never sent anywhere (not even to your webhooks)" in page


@pytest.mark.parametrize(
    ("webhook", "nightly", "forget", "unlink", "deletes", "revokes"),
    [
        (True, False, False, False, "within a day", "does the same, within a day"),
        (False, True, True, True, "within a day", "does the same, within a day"),
        (False, False, True, True, "soon after the next time your activities", "at the next sync"),
        (False, True, False, False, "stay here until you unlink", "doesn't delete anything"),
        (False, False, False, False, "stay here until you unlink", "doesn't delete anything"),
    ],
)
async def test_strava_deletions_and_revokes_as_the_settings_have_them(
    client, monkeypatch, webhook, nightly, forget, unlink, deletes, revokes
):
    for name, value in (
        ("strava_webhook_enabled", webhook),
        ("strava_nightly_syncs", nightly),
        ("strava_forget_unlisted", forget),
        ("strava_unlink_if_revoked", unlink),
    ):
        monkeypatch.setattr(get_settings(), name, value)
    page = (await client.get("/privacy")).text
    assert deletes in page and revokes in page
