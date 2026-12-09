"""Air quality from the EPA's AirNow (airnowapi.org), for follow-ups on new outdoor activities.
Sync (httpx); call it from jobs only.

Needs a free API key (the AIRNOW_API_KEY setting), sent as a query parameter, so never log
request URLs (app/core/logging.py keeps httpx quiet). Two kinds of observation by latitude
and longitude: the current hour's (for an activity that started within CURRENT_WITHIN), and a
past day's (one daily AQI per pollutant). AirNow covers the US (and some border areas): an
empty answer means there's nothing nearby.
"""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import httpx

from app.core.config import get_settings

BASE_URL = "https://www.airnowapi.org"
TIMEOUT_S = 20.0
DISTANCE_MILES = 25  # how far from the start a reporting area may be
CURRENT_WITHIN = timedelta(hours=2)  # started this recently: the current hour's reading


class AirQualityNotFoundError(Exception):
    """No reporting area near the start. Not worth retrying."""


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


def new_client() -> httpx.Client:
    if get_settings().airnow_api_key is None:
        raise RuntimeError("AIRNOW_API_KEY isn't set")
    return httpx.Client(base_url=BASE_URL, timeout=TIMEOUT_S)


def _get(client: httpx.Client, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    key = get_settings().airnow_api_key
    if key is None:
        raise RuntimeError("AIRNOW_API_KEY isn't set")
    r = client.get(
        path,
        params={**params, "format": "application/json", "API_KEY": key.get_secret_value()},
    )
    r.raise_for_status()
    body = r.json()
    return body if isinstance(body, list) else []


def air_quality_at(
    client: httpx.Client, lat: float, lon: float, start: datetime, local_day: date, now: datetime
) -> Reading:
    """The reading for an activity that started at `start` (on `local_day` where it was): the
    current hour's if it started within CURRENT_WITHIN of `now`, else that day's. Raises
    AirQualityNotFoundError when there's none, httpx errors when AirNow fails (worth retrying)."""
    where = {"latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}", "distance": DISTANCE_MILES}
    hourly = now - start <= CURRENT_WITHIN
    if hourly:
        observations = _get(client, "/aq/observation/latLong/current/", where)
    else:
        day = f"{local_day.isoformat()}T00-0000"
        observations = _get(client, "/aq/observation/latLong/historical/", {**where, "date": day})
    observations = [o for o in observations if isinstance(o.get("AQI"), int) and o["AQI"] >= 0]
    if not observations:
        raise AirQualityNotFoundError("no reporting area nearby")
    worst = max(observations, key=lambda o: o["AQI"])
    category = worst.get("Category") or {}
    return Reading(
        date_observed=date.fromisoformat(str(worst["DateObserved"]).strip()),
        hour_observed=int(worst["HourObserved"]) if hourly else None,
        local_time_zone=worst.get("LocalTimeZone"),
        aqi=worst["AQI"],
        category=category.get("Name") or "Unknown",
        category_number=int(category.get("Number") or 0),
        pollutant=worst.get("ParameterName") or "unknown",
        reporting_area=worst.get("ReportingArea"),
        state_code=worst.get("StateCode"),
        raw=observations,
    )
