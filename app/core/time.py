from datetime import datetime

from app.core.config import get_settings


def with_server_tz(value: datetime | None) -> datetime | None:
    """Read a naive datetime in the server's TIMEZONE. Aware values are returned unchanged.

    Used for query filters, so `after=2026-01-01` means midnight where the server's user lives.
    """
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=get_settings().timezone)
