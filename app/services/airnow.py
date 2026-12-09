"""Air quality from the EPA's AirNow (airnowapi.org), for follow-ups on new outdoor activities.
Sync (httpx); call it from jobs only.

Needs a free API key (the AIRNOW_API_KEY setting), sent as a query parameter, so never log
request URLs (app/core/logging.py keeps httpx quiet), and never let httpx's errors out (their
messages hold the URL). Two kinds of observation by latitude and longitude:

- The current hour's, for an activity that started within CURRENT_WITHIN, from the 2026 API
  (`/aq/observation/current/ziplatlong`), which replaced `/aq/observation/latLong/current/`
  in 2026. It answers with new field names (`nowcastAQI`, `aqiCategoryName`, `hourObserved`
  as "15:00", `reportingAreaName`, ...) and has no `distance`: AirNow picks the closest
  reading per pollutant within its own 25-mile boundary.
- A past day's (one daily AQI per pollutant), from `/aq/observation/latLong/historical/`. The
  2026 change didn't mention it, so it's still called the old way; if it's gone (404 or 410),
  that counts as nothing found rather than an outage to retry.

Both field spellings are understood (`_field`), so either endpoint switching shape doesn't
break parsing. AirNow covers the US (and some border areas): an empty answer means there's
nothing nearby. pyairnow (MIT, async) was the reference for the 2026 endpoint and fields.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from app.core.config import get_settings

BASE_URL = "https://www.airnowapi.org"
TIMEOUT_S = 20.0
CURRENT_PATH = "/aq/observation/current/ziplatlong"
HISTORICAL_PATH = "/aq/observation/latLong/historical/"
DISTANCE_MILES = 25  # historical only: how far from the start a reporting area may be
CURRENT_WITHIN = timedelta(hours=2)  # started this recently: the current hour's reading


class AirQualityNotFoundError(Exception):
    """No reporting area near the start. Not worth retrying."""


class AirNowError(Exception):
    """AirNow failed (worth retrying). Raised in place of httpx's errors, whose messages hold
    the request URL, and so the API key: those would end up in logs and in failed jobs."""


class AirNowGoneError(AirNowError):
    """AirNow answered 404 or 410: the endpoint (or what was asked of it) isn't there."""


# The 2026 API names the category but doesn't number it; EPA's numbering, for the colours.
CATEGORY_NUMBERS = {
    "Good": 1,
    "Moderate": 2,
    "Unhealthy for Sensitive Groups": 3,
    "Unhealthy": 4,
    "Very Unhealthy": 5,
    "Hazardous": 6,
}
POLLUTANTS = {"OZONE": "O3"}  # the 2026 API's spelling -> the one the old API used


@dataclass(frozen=True)
class Reading:
    date_observed: date
    hour_observed: int | None
    local_time_zone: str | None
    aqi: int
    category: str
    category_number: int
    pollutant: str
    reporting_area: str | None
    state_code: str | None
    raw: list[dict[str, Any]]


def new_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """`transport` is for tests."""
    if get_settings().airnow_api_key is None:
        raise RuntimeError("AIRNOW_API_KEY isn't set")
    return httpx.Client(base_url=BASE_URL, timeout=TIMEOUT_S, transport=transport)


def _get(client: httpx.Client, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    key = get_settings().airnow_api_key
    if key is None:
        raise RuntimeError("AIRNOW_API_KEY isn't set")
    try:
        r = client.get(
            path,
            params={**params, "format": "application/json", "API_KEY": key.get_secret_value()},
        )
        r.raise_for_status()
        body = r.json()
    except httpx.HTTPStatusError as error:
        # `from None`: the original (with the URL) mustn't show in the traceback either.
        status = error.response.status_code
        failure = AirNowGoneError if status in (404, 410) else AirNowError
        raise failure(f"AirNow answered {status} for {path}") from None
    except (httpx.HTTPError, ValueError) as error:
        raise AirNowError(f"{type(error).__name__} from AirNow for {path}") from None
    return [o for o in body if isinstance(o, dict)] if isinstance(body, list) else []


def _field(observation: dict[str, Any], *names: str) -> Any:
    """The first of these fields that has a value (the 2026 spelling, then the old one)."""
    for name in names:
        if (value := observation.get(name)) is not None:
            return value
    return None


def _aqi(observation: dict[str, Any]) -> int | None:
    value = _field(observation, "nowcastAQI", "aqi", "AQI")
    return value if isinstance(value, int) and value >= 0 else None


def _hour(value: Any) -> int | None:
    """ "15:00" (2026) or 15 (old)."""
    try:
        return int(str(value).split(":")[0])
    except ValueError:
        return None


def _reading(observations: list[dict[str, Any]], hourly: bool) -> Reading:
    found = [o for o in observations if _aqi(o) is not None]
    if not found:
        raise AirQualityNotFoundError("no reporting area nearby")
    worst = max(found, key=lambda o: _aqi(o) or 0)
    old = worst.get("Category")
    old_category: dict[str, Any] = old if isinstance(old, dict) else {}
    category = _field(worst, "aqiCategoryName") or old_category.get("Name") or "Unknown"
    number = old_category.get("Number") or CATEGORY_NUMBERS.get(category, 0)
    pollutant = str(_field(worst, "parameterName", "ParameterName") or "unknown")
    hour = _field(worst, "hourObserved", "HourObserved")
    return Reading(
        date_observed=date.fromisoformat(
            str(_field(worst, "dateObserved", "DateObserved")).strip()
        ),
        hour_observed=_hour(hour) if hourly and hour is not None else None,
        local_time_zone=_field(worst, "localTimeZone", "LocalTimeZone"),
        aqi=_aqi(worst) or 0,
        category=category,
        category_number=int(number),
        pollutant=POLLUTANTS.get(pollutant.upper(), pollutant),
        reporting_area=_field(worst, "reportingAreaName", "reportingArea", "ReportingArea"),
        state_code=_field(worst, "stateCode", "StateCode"),
        raw=found,
    )


def air_quality_at(
    client: httpx.Client, lat: float, lon: float, start: datetime, local_day: date, now: datetime
) -> Reading:
    """The reading for an activity that started at `start` (on `local_day` where it was): the
    current hour's if it started within CURRENT_WITHIN of `now`, else that day's. Raises
    AirQualityNotFoundError when there's none, AirNowError when AirNow fails (worth retrying)."""
    where = {"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}"}
    hourly = now - start <= CURRENT_WITHIN
    if hourly:
        observations = _get(client, CURRENT_PATH, where)
    else:
        day = f"{local_day.isoformat()}T00-0000"
        params = {**where, "distance": DISTANCE_MILES, "date": day}
        try:
            observations = _get(client, HISTORICAL_PATH, params)
        except AirNowGoneError as gone:
            raise AirQualityNotFoundError(f"historical observations unavailable ({gone})") from None
    return _reading(observations, hourly)
