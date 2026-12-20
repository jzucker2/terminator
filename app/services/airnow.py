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
- A past day's, from the daily observations by monitoring site in a bounding box
  (`/aq/dailydata/`, new in 2026): one daily AQI per site and pollutant, each site with its
  coordinates. Of the sites within DISTANCE_MILES of the start, the nearest one's for each
  pollutant, as the current endpoint picks them. It replaced
  `/aq/observation/latLong/historical/`, retired on 30 September 2026 (it answers 410 since);
  EPA's suggested replacement, by state (`/aq/observation/historical/state/`), names
  reporting areas without coordinates, so it can't place an activity. It goes back years
  (2020 was there in December 2026), which "Look up missing" uses with AIRNOW_HISTORY.

Both field spellings are understood (`_field`), so an endpoint switching shape doesn't break
parsing. AirNow covers the US (and some border areas): an empty answer means there's nothing
nearby. pyairnow (MIT, async) was the reference for the 2026 current endpoint and its fields;
the R package airnow's migration (MIT) for the daily one's parameters.
"""

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from app.core.config import get_settings

BASE_URL = "https://www.airnowapi.org"
TIMEOUT_S = 20.0
CURRENT_PATH = "/aq/observation/current/ziplatlong"
DAILY_PATH = "/aq/dailydata/"
DAILY_PARAMETERS = "ozone,pm25,pm10"  # required: without it the daily endpoint answers 400
# A past day only: how far from the start a monitoring site may be (the current endpoint's own
# boundary is 25 miles too).
DISTANCE_MILES = 25
MILES_PER_DEGREE = 69.0  # of latitude, near enough
CURRENT_WITHIN = timedelta(hours=2)  # started this recently: the current hour's reading


class AirQualityNotFoundError(Exception):
    """No reporting area near the start. Not worth retrying."""


class AirNowError(Exception):
    """AirNow failed (worth retrying). Raised in place of httpx's errors, whose messages hold
    the request URL, and so the API key: those would end up in logs and in failed jobs."""


class AirNowGoneError(AirNowError):
    """AirNow answered 404 or 410: the endpoint (or what was asked of it) isn't there. Still an
    error (retried, then failed where Admin > Jobs shows it): both endpoints are the 2026 API's,
    so one going away is something to notice, not nothing found."""


# The 2026 API names the category but doesn't number it; EPA's numbering, for the colours.
CATEGORY_NUMBERS = {
    "Good": 1,
    "Moderate": 2,
    "Unhealthy for Sensitive Groups": 3,
    "Unhealthy": 4,
    "Very Unhealthy": 5,
    "Hazardous": 6,
}
# The 2026 API's spellings -> the ones the old API used (and stored readings have).
POLLUTANTS = {"OZONE": "O3", "PM25": "PM2.5"}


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
    category = (
        _field(worst, "aqiCategoryName", "categoryName") or old_category.get("Name") or "Unknown"
    )
    number = (
        _field(worst, "categoryNumber")
        or old_category.get("Number")
        or CATEGORY_NUMBERS.get(category, 0)
    )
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
        # A past day's comes from a monitoring site, named like a reporting area.
        reporting_area=_field(
            worst, "reportingAreaName", "reportingArea", "ReportingArea", "siteName"
        ),
        state_code=_field(worst, "stateCode", "StateCode"),
        raw=found,
    )


def _miles(lat: float, lon: float, observation: dict[str, Any]) -> float | None:
    """How far a site is from (lat, lon), or None if it has no coordinates. Flat-earth, which
    is close enough within DISTANCE_MILES."""
    site_lat, site_lon = observation.get("siteLat"), observation.get("siteLon")
    if not isinstance(site_lat, int | float) or not isinstance(site_lon, int | float):
        return None
    dlat = (site_lat - lat) * MILES_PER_DEGREE
    dlon = (site_lon - lon) * MILES_PER_DEGREE * math.cos(math.radians(lat))
    return math.hypot(dlat, dlon)


def _nearest_by_pollutant(
    observations: list[dict[str, Any]], lat: float, lon: float
) -> list[dict[str, Any]]:
    """For each pollutant, the nearest site's reading within DISTANCE_MILES (a box's corners are
    further than its sides)."""
    nearest: dict[str, tuple[float, dict[str, Any]]] = {}
    for o in observations:
        miles = _miles(lat, lon, o)
        if miles is None or miles > DISTANCE_MILES or _aqi(o) is None:
            continue
        pollutant = str(_field(o, "parameterName", "ParameterName") or "unknown").upper()
        if pollutant not in nearest or miles < nearest[pollutant][0]:
            nearest[pollutant] = (miles, o)
    return [o for _, o in nearest.values()]


def _daily(client: httpx.Client, lat: float, lon: float, day: date) -> list[dict[str, Any]]:
    """That day's daily readings near (lat, lon), the nearest site's for each pollutant."""
    dlat = DISTANCE_MILES / MILES_PER_DEGREE
    dlon = dlat / max(math.cos(math.radians(lat)), 0.01)
    params = {
        "startDate": day.isoformat(),
        "endDate": day.isoformat(),
        "minlat": f"{lat - dlat:.4f}",
        "maxlat": f"{lat + dlat:.4f}",
        "minlon": f"{lon - dlon:.4f}",
        "maxlon": f"{lon + dlon:.4f}",
        "parameters": DAILY_PARAMETERS,
        "datatype": "A",  # AQI (not concentrations)
    }
    return _nearest_by_pollutant(_get(client, DAILY_PATH, params), lat, lon)


def air_quality_at(
    client: httpx.Client, lat: float, lon: float, start: datetime, local_day: date, now: datetime
) -> Reading:
    """The reading for an activity that started at `start` (on `local_day` where it was): the
    current hour's if it started within CURRENT_WITHIN of `now`, else that day's. Raises
    AirQualityNotFoundError when there's none, AirNowError when AirNow fails (worth retrying)."""
    hourly = now - start <= CURRENT_WITHIN
    if hourly:
        where = {"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}"}
        observations = _get(client, CURRENT_PATH, where)
    else:
        observations = _daily(client, lat, lon, local_day)
    return _reading(observations, hourly)
