import logging

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from app.core.config import get_settings


def add_severity(_logger: WrappedLogger, _method: str, event: EventDict) -> EventDict:
    """`severity` beside `level`, upper case: the field Google Cloud Logging reads a JSON log
    line's level from (without it, every line shows with no severity)."""
    event["severity"] = str(event.get("level", "info")).upper()
    return event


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
