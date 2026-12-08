from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from app.core.config import Settings, get_settings
from app.core.time import with_server_tz


@pytest.fixture
def new_york(monkeypatch):
    monkeypatch.setattr(get_settings(), "timezone", ZoneInfo("America/New_York"))


def test_default_is_utc():
    assert with_server_tz(datetime(2026, 1, 1)) == datetime(2026, 1, 1, tzinfo=UTC)
    assert with_server_tz(None) is None


def test_naive_values_use_timezone_with_dst(new_york):
    winter = with_server_tz(datetime(2026, 1, 15, 12))
    summer = with_server_tz(datetime(2026, 7, 15, 12))
    assert winter is not None and summer is not None
    assert winter.utcoffset() == timedelta(hours=-5)
    assert summer.utcoffset() == timedelta(hours=-4)


def test_aware_values_unchanged(new_york):
    value = datetime(2026, 1, 1, tzinfo=UTC)
    assert with_server_tz(value) is value


def test_bad_timezone_rejected():
    with pytest.raises(ValidationError):
        Settings(timezone="Mars/Base")  # type: ignore[arg-type]
