"""Log lines in production are JSON that Google Cloud Logging reads the severity of."""

import json

import pytest
import structlog

from app.core import logging as app_logging
from app.core.config import get_settings


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("ENVIRONMENT", "production")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
    structlog.reset_defaults()


def test_json_lines_carry_a_severity(production: None, capsys: pytest.CaptureFixture[str]) -> None:
    app_logging.configure_logging()
    log = structlog.get_logger("test")
    log.info("test.hello", n=1)
    log.warning("test.careful")
    log.error("test.broken")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(line["event"], line["level"], line["severity"]) for line in lines] == [
        ("test.hello", "info", "INFO"),
        ("test.careful", "warning", "WARNING"),
        ("test.broken", "error", "ERROR"),
    ]
