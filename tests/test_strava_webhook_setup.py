"""The Strava webhook's token: the setting's rule, the CLI that subscribes, and the logs."""

import logging
import logging.config
import sys
from types import SimpleNamespace

import pytest
import structlog
from pydantic import SecretStr, ValidationError
from stravalib import exc
from uvicorn.config import LOGGING_CONFIG

from app import strava_webhook_cli as cli
from app.core import logging as app_logging
from app.core.config import Settings, get_settings

TOKEN = "test-webhook-token-0123"


def settings(**values: object) -> Settings:
    """Settings from conftest's environment, with `values` over it."""
    return Settings.model_validate(values)


@pytest.mark.parametrize("token", [None, "", "   ", "short-token", "has a space in it!", "a/b" * 8])
def test_the_webhook_needs_a_token_fit_for_its_address(token: str | None) -> None:
    with pytest.raises(ValidationError, match="STRAVA_WEBHOOK_VERIFY_TOKEN"):
        settings(strava_webhook_enabled=True, strava_webhook_verify_token=token)


def test_a_token_is_checked_only_while_the_webhook_is_on() -> None:
    off = {"strava_webhook_enabled": False}  # conftest's environment turns it on
    assert settings(**off, strava_webhook_verify_token="short").strava_webhook_enabled is False
    assert settings(**off, strava_webhook_verify_token="").strava_webhook_verify_token is None
    on = settings(strava_webhook_enabled=True, strava_webhook_verify_token=TOKEN)
    assert on.strava_webhook_verify_token is not None


@pytest.mark.parametrize(
    "address", ["https://example.com", "https://example.com/", "https://example.com:8443"]
)
def test_subscribe_adds_the_webhooks_path_to_the_address(address: str) -> None:
    url, token = cli.callback_url(get_settings(), address)
    assert url == f"{address.rstrip('/')}/api/v1/strava/webhook/{TOKEN}"
    assert token == TOKEN
    assert cli.shown(url) == f"{address.rstrip('/')}/api/v1/strava/webhook/***"


@pytest.mark.parametrize(
    "address",
    [
        "http://example.com",
        "example.com",
        "https://example.com/api/v1/strava/webhook",
        "https://example.com/?x=1",
    ],
)
def test_subscribe_refuses_anything_but_the_apps_https_address(address: str) -> None:
    with pytest.raises(SystemExit):
        cli.callback_url(get_settings(), address)


@pytest.mark.parametrize("token", [None, "short"])
def test_subscribe_refuses_a_missing_or_weak_token(token: str | None) -> None:
    off = settings(strava_webhook_enabled=False, strava_webhook_verify_token=token)
    with pytest.raises(SystemExit, match="STRAVA_WEBHOOK_VERIFY_TOKEN"):
        cli.callback_url(off, "https://example.com")


class FakeClient:
    """stravalib's Client for subscribing: answers, or refuses quoting the address."""

    def __init__(self, refuse: bool) -> None:
        self.refuse = refuse

    def create_subscription(self, callback_url: str, **_: object) -> object:
        if self.refuse:
            raise exc.Fault(
                f"Bad Request: [{{'field': 'callback url', 'value': '{callback_url}'}}]"
            )
        return SimpleNamespace(id=4321)


@pytest.mark.parametrize("refuse", [False, True])
def test_subscribe_never_prints_the_token(
    refuse: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "Client", lambda: FakeClient(refuse))
    monkeypatch.setattr(sys, "argv", ["strava_webhook_cli", "subscribe", "https://example.com"])
    if refuse:
        with pytest.raises(SystemExit) as raised:
            cli.main()
        said = str(raised.value.code)
        assert said.startswith("Strava refused the subscription: Bad Request")
    else:
        cli.main()
        said = capsys.readouterr().out
        assert "created subscription 4321" in said
    assert "/api/v1/strava/webhook/***" in said and TOKEN not in said


def test_a_short_token_never_mangles_other_log_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the webhook off, a short leftover token isn't looked for in every line."""
    monkeypatch.setattr(get_settings(), "strava_webhook_verify_token", SecretStr("api"))
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, "%s", ("GET /api/v1/x",), None
    )
    app_logging.HideWebhookToken().filter(record)
    assert record.args == ("GET /api/v1/x",)


@pytest.fixture
def reset_structlog():  # type: ignore[no-untyped-def]
    yield
    structlog.reset_defaults()


@pytest.mark.usefixtures("reset_structlog")
def test_access_logs_hide_the_token(capsys: pytest.CaptureFixture[str]) -> None:
    """uvicorn sets up its loggers before the app configures logging, as `fastapi run` does."""
    logging.config.dictConfig(LOGGING_CONFIG)
    app_logging.configure_logging()
    app_logging.configure_logging()  # twice adds no second filter
    access = logging.getLogger("uvicorn.access")
    assert sum(isinstance(f, app_logging.HideWebhookToken) for f in access.filters) == 1
    # uvicorn's own handler writes these to stdout (its logger doesn't propagate).
    access.info(
        '%s - "%s %s HTTP/%s" %d',
        "192.0.2.1:1234",
        "POST",
        f"/api/v1/strava/webhook/{TOKEN}?x=1",
        "1.1",
        200,
    )
    # Strava's subscription check: the token in the path and in the query.
    access.info(
        '%s - "%s %s HTTP/%s" %d',
        "192.0.2.1:1234",
        "GET",
        f"/api/v1/strava/webhook/{TOKEN}?hub.verify_token={TOKEN}&hub.challenge=abc&hub.mode=subscribe",
        "1.1",
        200,
    )
    # A request elsewhere that happens to hold it.
    access.info('%s - "%s %s HTTP/%s" %d', "192.0.2.1:1234", "GET", f"/x?t={TOKEN}", "1.1", 404)
    access.info('%s - "%s %s HTTP/%s" %d', "192.0.2.1:1234", "GET", "/health", "1.1", 200)
    text = capsys.readouterr().out
    assert TOKEN not in text
    assert '"POST /api/v1/strava/webhook/*** HTTP/1.1" 200' in text
    assert '"GET /api/v1/strava/webhook/*** HTTP/1.1" 200' in text
    assert '"GET /x?t=*** HTTP/1.1" 404' in text
    assert '"GET /health HTTP/1.1" 200' in text
