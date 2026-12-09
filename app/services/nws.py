"""Weather from the National Weather Service (api.weather.gov), for follow-ups on new outdoor
activities. Sync (httpx); call it from jobs only.

Every request names the app and a contact (the NWS_USER_AGENT setting), as NWS asks. Finding an
observation takes a few calls: /points/{lat},{lon} names the nearby observation stations
(nearest first), then each station's /observations around the start time. The stations for a
point rarely change, so they're kept in Redis for a while. NWS covers the US only, and keeps
about a week of observations.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from redis import Redis

from app.core.config import get_settings

BASE_URL = "https://api.weather.gov"
TIMEOUT_S = 20.0
STATIONS_CACHE_S = 30 * 24 * 3600
MAX_STATIONS = 3  # tried nearest first, until one has an observation near the start
WINDOW = timedelta(hours=1)  # observations this close to the start count


class WeatherNotFoundError(Exception):
    """Nothing to find: outside NWS coverage, or no observation near the start. Not worth
    retrying."""


@dataclass(frozen=True)
class Observation:
    station_id: str
    station_name: str | None
    observed_at: datetime
    description: str | None
    temperature_c: float | None
    dewpoint_c: float | None
    relative_humidity_pct: float | None
    wind_speed_mps: float | None
    wind_gust_mps: float | None
    wind_direction_deg: float | None
    raw: dict[str, Any]


def new_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """`transport` is for tests. Redirects are followed: NWS answers /points/ with a 301 to
    its own spelling of the coordinates (no trailing zeros, at most 4 decimals)."""
    user_agent = get_settings().nws_user_agent
    if not user_agent:
        raise RuntimeError("NWS_USER_AGENT isn't set")
    return httpx.Client(
        base_url=BASE_URL,
        headers={"User-Agent": user_agent, "Accept": "application/geo+json"},
        timeout=TIMEOUT_S,
        follow_redirects=True,
        transport=transport,
    )


def _coordinate(value: float) -> str:
    """As NWS spells it, so /points/ needn't redirect: 4 decimals at most, no trailing zeros."""
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def _stations(client: httpx.Client, redis: Redis, lat: float, lon: float) -> list[dict[str, Any]]:
    """The observation stations nearest a point, nearest first (cached)."""
    key = f"nws:stations:{lat:.3f},{lon:.3f}"
    if (cached := redis.get(key)) is not None:
        stations: list[dict[str, Any]] = json.loads(cached)
        return stations
    point = client.get(f"/points/{_coordinate(lat)},{_coordinate(lon)}")
    if point.status_code == 404:  # outside the US
        stations = []
    else:
        point.raise_for_status()
        url = point.json()["properties"]["observationStations"]
        listed = client.get(url)
        listed.raise_for_status()
        stations = [
            {"id": f["properties"]["stationIdentifier"], "name": f["properties"].get("name")}
            for f in listed.json().get("features", [])[:MAX_STATIONS]
        ]
    redis.set(key, json.dumps(stations), ex=STATIONS_CACHE_S)
    return stations


# NWS gives each value with a WMO unit code. Converted to the SI units the columns use.
_TO_SI = {
    "wmoUnit:degC": lambda v: v,
    "wmoUnit:degF": lambda v: (v - 32) * 5 / 9,
    "wmoUnit:km_h-1": lambda v: v / 3.6,
    "wmoUnit:m_s-1": lambda v: v,
    "wmoUnit:percent": lambda v: v,
    "wmoUnit:degree_(angle)": lambda v: v,
}


def _value(properties: dict[str, Any], name: str) -> float | None:
    field = properties.get(name) or {}
    value, unit = field.get("value"), field.get("unitCode")
    if value is None or unit not in _TO_SI:
        return None
    return float(_TO_SI[unit](float(value)))


def _observation(station: dict[str, Any], feature: dict[str, Any]) -> Observation:
    p = feature["properties"]
    return Observation(
        station_id=station["id"],
        station_name=station.get("name"),
        observed_at=datetime.fromisoformat(p["timestamp"]),
        description=p.get("textDescription") or None,
        temperature_c=_value(p, "temperature"),
        dewpoint_c=_value(p, "dewpoint"),
        relative_humidity_pct=_value(p, "relativeHumidity"),
        wind_speed_mps=_value(p, "windSpeed"),
        wind_gust_mps=_value(p, "windGust"),
        wind_direction_deg=_value(p, "windDirection"),
        raw=feature,
    )


def weather_at(
    client: httpx.Client, redis: Redis, lat: float, lon: float, at: datetime
) -> Observation:
    """The observation nearest `at` from the nearest station that has one within WINDOW.
    Raises WeatherNotFoundError when there's none, httpx errors when NWS fails (worth retrying)."""
    stations = _stations(client, redis, lat, lon)
    if not stations:
        raise WeatherNotFoundError("outside NWS coverage")
    params = {"start": (at - WINDOW).isoformat(), "end": (at + WINDOW).isoformat()}
    for station in stations:
        r = client.get(f"/stations/{station['id']}/observations", params=params)
        if r.status_code == 404:
            continue
        r.raise_for_status()
        features = [f for f in r.json().get("features", []) if f["properties"].get("timestamp")]
        if features:
            nearest = min(
                features,
                key=lambda f: abs(datetime.fromisoformat(f["properties"]["timestamp"]) - at),
            )
            return _observation(station, nearest)
    raise WeatherNotFoundError("no observation near the start")
