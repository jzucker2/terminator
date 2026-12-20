"""Admin > Settings: every setting with its value, default and source, the server switches,
and never a secret's value."""

import html
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from app.core.config import Settings, get_settings
from app.services import config_view, server_settings
from tests.test_web import csrf, make_superuser, signup

# Settings safe to show as they are. A new setting must be a SecretStr, in
# config_view.HIDDEN, or here: deciding which is the point of this list.
SHOWN = {
    "apns_key_id", "apns_team_id", "apns_topic",
    "environment", "project_name", "api_v1_prefix", "log_level", "cors_origins", "timezone",
    "jwt_algorithm", "access_token_expire_minutes", "refresh_token_expire_days", "queue_name",
    "job_result_ttl_s", "strava_sync_concurrency", "signups", "login_max_failures_per_email",
    "login_max_failures_per_ip", "login_window_s", "signups_per_ip_per_hour", "web_enabled",
    "secure_cookies", "repo_url", "docs_url", "privacy_contact", "build_sha", "build_date",
    "metrics_enabled", "strava_client_id", "strava_redirect_uri", "strava_scopes",
    "strava_post_connect_redirect", "nws_user_agent", "followup_max_age_days", "airnow_history",
    "airnow_history_days", "airnow_history_per_hour", "open_meteo", "open_meteo_history",
    "open_meteo_history_days", "open_meteo_history_per_hour",
    "strava_details_per_day", "strava_details_read_margin", "strava_details_trickle_percent",
    "webhooks_allow_private", "strava_webhook_enabled",
    "strava_nightly_syncs", "strava_webhook_subscription_id", "strava_forget_unlisted",
    "strava_unlink_if_revoked",
}  # fmt: skip


def test_every_setting_is_shown_or_hidden_on_purpose():
    for name, field in Settings.model_fields.items():
        secret = "SecretStr" in str(field.annotation)
        decided = [secret, name in config_view.HIDDEN, name in SHOWN]
        assert decided.count(True) == 1, f"{name}: add it to SHOWN or config_view.HIDDEN"
    assert set(config_view.HIDDEN) <= set(Settings.model_fields)
    assert set(Settings.model_fields) >= SHOWN


def test_every_switch_has_a_description():
    assert set(server_settings.DESCRIPTIONS) == set(server_settings.DEFAULTS)


def _row(sections, env: str) -> config_view.SettingRow:
    return next(r for rows in sections.values() for r in rows if r.env == env)


def test_where_each_value_came_from():
    settings = Settings(_env_file=None, timezone=ZoneInfo("America/New_York"), log_level="DEBUG")
    environ = {"LOG_LEVEL": "DEBUG", "SECRET_KEY": "x"}
    sections = config_view.setting_rows(settings, environ)
    tz = _row(sections, "TIMEZONE")  # set, but not in the environment: from .env
    assert (tz.value, tz.default, tz.source, tz.changed) == (
        "America/New_York", "UTC", config_view.ENV_FILE, True,
    )  # fmt: skip
    level = _row(sections, "LOG_LEVEL")
    assert (level.value, level.source, level.changed) == ("DEBUG", config_view.ENVIRONMENT, True)
    queue = _row(sections, "QUEUE_NAME")
    assert (queue.value, queue.source, queue.changed) == ("default", config_view.DEFAULT, False)
    signups = _row(sections, "SIGNUPS")
    assert signups.section == "Accounts" and "invite" in signups.description
    assert _row(sections, "CORS_ORIGINS").value == "[]"
    assert _row(sections, "PRIVACY_CONTACT").value == "unset"


def test_hidden_settings_say_only_whether_theyre_set():
    settings = Settings(
        _env_file=None,
        airnow_api_key=None,
        strava_webhook_verify_token=SecretStr("a-made-up-token-0123456789"),
    )
    sections = config_view.setting_rows(settings, {})
    for env, value in [
        ("SECRET_KEY", "set"),
        ("AIRNOW_API_KEY", "not set"),
        ("STRAVA_WEBHOOK_VERIFY_TOKEN", "set"),
        ("DATABASE_URL", "set"),
        ("REDIS_URL", "set"),
    ]:
        row = _row(sections, env)
        assert row.hidden and row.value == value, env
        assert row.default in ("required", "(hidden)"), env
    assert _row(sections, "SECRET_KEY").default == "required"


async def test_the_page_is_for_superusers_and_never_shows_a_secret(client, monkeypatch):
    await signup(client)
    assert (await client.get("/admin/settings")).status_code == 403
    make_superuser()
    settings = get_settings()
    monkeypatch.setattr(settings, "airnow_api_key", SecretStr("made-up-airnow-key-0123"))
    page = (await client.get("/admin/settings")).text
    for name in Settings.model_fields:
        assert f"<code>{name.upper()}</code>" in page, name
    secrets = [
        settings.secret_key.get_secret_value(),
        settings.token_encryption_key.get_secret_value(),
        settings.strava_client_secret.get_secret_value(),
        "made-up-airnow-key-0123",
        settings.database_url,
        settings.redis_url,
    ]
    for secret in secrets:
        assert secret not in page and html.escape(secret) not in page
    # Nor any part of a URL that could hold a password.
    password = settings.database_url.split("://", 1)[1].split("@")[0]
    assert password not in page
    assert 'href="/admin/settings" aria-current="page"' in page


async def test_switches_show_who_changed_them(client):
    await signup(client)
    make_superuser()
    page = (await client.get("/admin/settings")).text
    for key in server_settings.DEFAULTS:
        assert f"<code>{key}</code>" in page
    assert "Changed</span>" not in page.split('id="switches"')[1].split("</section>")[0]
    await client.get("/admin")
    r = await client.post("/admin/webhooks", data={"csrf": csrf(client)})  # unchecked: off
    assert r.status_code == 303
    switches = (await client.get("/admin/settings")).text.split('id="switches"')[1]
    switches = switches.split("</section>")[0]
    row = switches.split("<code>webhooks_enabled</code>")[1].split("</tr>")[0]
    assert "Changed" in row and "<code>false</code>" in row and "runner@example.com" in row


@pytest.mark.parametrize(
    ("webhook", "nightly", "forget", "unlink", "expected"),
    [
        # The webhook on: nightly syncs turned on are skipped, and that's said.
        (True, True, False, False, ["Meets Strava's API Policy", "aren't needed and are skipped"]),
        (False, True, True, True, ["Meets Strava's API Policy", "<strong>Run</strong> every"]),
        (False, False, True, True, ["Doesn't meet", "<strong>Don't run:</strong> off"]),
        (False, True, False, False, ["Doesn't meet", "Kept here until the user unlinks"]),
    ],
)
async def test_the_strava_card_says_whether_the_nightly_syncs_run(
    client, monkeypatch, webhook, nightly, forget, unlink, expected
):
    await signup(client)
    make_superuser()
    for name, value in (
        ("strava_webhook_enabled", webhook),
        ("strava_nightly_syncs", nightly),
        ("strava_forget_unlisted", forget),
        ("strava_unlink_if_revoked", unlink),
    ):
        monkeypatch.setattr(get_settings(), name, value)
    page = (await client.get("/admin/settings")).text
    card = page[page.index('id="strava-policy"') : page.index('id="switches"')]
    for text in expected:
        assert html.escape(text, quote=False) in card or text in card, text
