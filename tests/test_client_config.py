"""The phone app's configuration from the server (GET /client-config): its features, on or off
for everyone, which superusers change on Admin or with /admin/client-config."""

from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.services import client_config, server_settings
from tests.test_web import csrf, make_superuser, signup

API = "/api/v1"
DEFAULTS = {
    "health_sync": True,
    "background_refresh": True,
    "notification_actions": True,
    "verbose_logging": False,
}


async def test_the_app_reads_the_defaults(client, auth_headers):
    r = await client.get(f"{API}/client-config", headers=auth_headers)
    assert r.status_code == 200
    # The app's own defaults (its FeatureFlag), and that this server has its web app.
    body = r.json()
    assert (body["features"], body["web_app"]) == (DEFAULTS, True)


async def test_it_says_when_the_server_has_no_web_app(_migrated_db, auth_headers):
    """WEB_ENABLED=false: the web app's pages are a 404, so the phone app hides its "Open on
    the server" links."""
    app = create_app(Settings(web_enabled=False, metrics_enabled=False))  # type: ignore[call-arg]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get(f"{API}/client-config", headers=auth_headers)
        assert r.status_code == 200 and r.json()["web_app"] is False
        assert (await c.get("/totals")).status_code == 404


async def test_it_needs_a_login(client):
    assert (await client.get(f"{API}/client-config")).status_code == 401


def test_each_feature_is_a_server_setting_with_a_description():
    assert set(client_config.FEATURES) == set(DEFAULTS)
    for name, key in client_config.FEATURES.items():
        assert server_settings.DEFAULTS[key] is DEFAULTS[name]
        assert server_settings.DESCRIPTIONS[key]


async def test_superusers_change_them_through_the_api(client, auth_headers):
    r = await client.patch(
        f"{API}/admin/client-config", json={"health_sync": False}, headers=auth_headers
    )
    assert r.status_code == 403  # not a superuser
    make_superuser()
    r = await client.patch(
        f"{API}/admin/client-config",
        json={"health_sync": False, "verbose_logging": True},
        headers=auth_headers,
    )
    changed = {**DEFAULTS, "health_sync": False, "verbose_logging": True}
    assert r.status_code == 200 and r.json() == changed
    # Fields left out stay as they are.
    r = await client.patch(
        f"{API}/admin/client-config", json={"background_refresh": False}, headers=auth_headers
    )
    assert r.json() == {**changed, "background_refresh": False}
    assert (await client.get(f"{API}/admin/client-config", headers=auth_headers)).json() == {
        **changed,
        "background_refresh": False,
    }
    r = await client.get(f"{API}/client-config", headers=auth_headers)
    body = r.json()
    assert body["features"] == {**changed, "background_refresh": False} and body["web_app"]


async def test_superusers_change_them_on_admin(client):
    await signup(client)
    make_superuser()
    page = (await client.get("/admin")).text
    assert '<section class="card" id="phone-app">' in page
    assert 'name="health_sync" value="true" checked' in page
    assert 'name="verbose_logging" value="true" >' in page  # off by default

    # A checkbox left unticked is off; the form sends only ticked ones.
    r = await client.post(
        "/admin/client-config", data={"health_sync": "true", "csrf": csrf(client)}
    )
    assert r.headers["location"] == "/admin?msg=client_config_saved#phone-app"
    page = (await client.get("/admin")).text
    assert 'name="health_sync" value="true" checked' in page
    assert 'name="notification_actions" value="true" >' in page
    r = await client.get("/admin/client-config")
    assert r.status_code == 405  # a form's target only


async def test_admin_form_needs_csrf_and_a_superuser(client):
    await signup(client)
    r = await client.post("/admin/client-config", data={"csrf": csrf(client)})
    assert r.status_code == 403  # not a superuser
    make_superuser()
    r = await client.post("/admin/client-config", data={})
    assert r.status_code == 403  # no CSRF token
    page = (await client.get("/admin")).text
    assert 'name="health_sync" value="true" checked' in page  # the refused forms changed nothing


# --- Which weather and air quality sources it offers (`conditions`, 0.86.0) -------------------


def _source(configured: bool, enabled: bool, days_back: int) -> dict:
    return {
        "configured": configured,
        "enabled": enabled,
        "on": configured and enabled,
        "days_back": days_back,
    }


async def test_it_says_which_weather_and_air_quality_sources_it_offers(
    client, auth_headers, monkeypatch
):
    """As the web app's Settings shows them: set up or not, turned off by a superuser or not,
    and how far "Look up missing" reaches. Never a key."""
    from pydantic import SecretStr

    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "nws_user_agent", None)
    monkeypatch.setattr(settings, "airnow_api_key", None)
    monkeypatch.setattr(settings, "open_meteo", False)
    days = settings.followup_max_age_days
    r = await client.get(f"{API}/client-config", headers=auth_headers)
    assert r.json()["conditions"] == {
        "weather": _source(False, True, days),
        "air_quality": _source(False, True, days),
        "open_meteo": _source(False, True, days),
    }

    monkeypatch.setattr(settings, "nws_user_agent", "terminator-test (ops@example.com)")
    monkeypatch.setattr(settings, "airnow_api_key", SecretStr("airnow-test-key-5678"))
    monkeypatch.setattr(settings, "open_meteo", True)
    monkeypatch.setattr(settings, "airnow_history", True)
    monkeypatch.setattr(settings, "airnow_history_days", 365)
    monkeypatch.setattr(settings, "open_meteo_history", True)
    monkeypatch.setattr(settings, "open_meteo_history_days", 730)
    make_superuser()
    r = await client.patch(
        f"{API}/admin/conditions", headers=auth_headers, json={"air_quality": False}
    )
    assert r.status_code == 200
    r = await client.get(f"{API}/client-config", headers=auth_headers)
    assert r.json()["conditions"] == {
        "weather": _source(True, True, days),
        "air_quality": _source(True, False, 365),  # set up, but turned off by a superuser
        "open_meteo": _source(True, True, 730),
    }
    assert "airnow-test-key-5678" not in r.text
