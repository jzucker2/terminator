import logging
import re

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from app.core.config import WEBHOOK_TOKEN, get_settings


def add_severity(_logger: WrappedLogger, _method: str, event: EventDict) -> EventDict:
    """`severity` beside `level`, upper case: the field Google Cloud Logging reads a JSON log
    line's level from (without it, every line shows with no severity)."""
    event["severity"] = str(event.get("level", "info")).upper()
    return event


# The Strava webhook's address ends in a secret (STRAVA_WEBHOOK_VERIFY_TOKEN), and Strava's
# subscription check sends it in the query too (hub.verify_token): everything after the
# webhook's path is hidden, query included.
_WEBHOOK_TOKEN = re.compile(r"(/strava/webhook/)\S*")


class HideWebhookToken(logging.Filter):
    """Hides the Strava webhook's token in uvicorn's access log lines, which name each
    request's path and query: everything after `/strava/webhook/`, and the token itself
    wherever else it appears."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            token = get_settings().strava_webhook_verify_token
            secret = token.get_secret_value() if token is not None else ""
            if not WEBHOOK_TOKEN.fullmatch(secret):  # too short to look for safely: never used
                secret = ""
            record.args = tuple(_hide(a, secret) if isinstance(a, str) else a for a in record.args)
        return True


def _hide(text: str, secret: str) -> str:
    text = _WEBHOOK_TOKEN.sub(r"\1***", text)
    return text.replace(secret, "***") if secret else text


def configure_logging() -> None:
    settings = get_settings()
    level = logging.getLevelNamesMapping().get(settings.log_level.upper(), logging.INFO)
    local = settings.environment == "local"
    renderer = structlog.dev.ConsoleRenderer() if local else structlog.processors.JSONRenderer()
    severity: list[Processor] = [] if local else [add_severity]
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            *severity,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )
    logging.basicConfig(level=level, format="%(message)s")
    # httpx logs every request's URL at INFO, and AirNow takes its API key in the URL.
    logging.getLogger("httpx").setLevel(max(level, logging.WARNING))
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, HideWebhookToken) for f in access.filters):
        access.addFilter(HideWebhookToken())
