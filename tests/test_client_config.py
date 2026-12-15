"""The phone app's configuration from the server (GET /client-config): its features, on or off
for everyone, which superusers change on Admin or with /admin/client-config."""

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
    assert r.json() == {"features": DEFAULTS}  # the app's own defaults (its FeatureFlag)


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
    assert r.json() == {"features": {**changed, "background_refresh": False}}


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
