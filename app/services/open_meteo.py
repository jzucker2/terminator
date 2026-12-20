"""Open-Meteo (https://open-meteo.com/): weather and air quality anywhere, from models, kept
beside NWS's observations and AirNow's monitors (each source's answer is stored and shown).
Sync httpx, called from jobs only.

- Weather: the archive (`/v1/archive`), whose best match blends ECMWF's IFS (every 6 hours,
  no delay: today's hours are there) with ERA5 reanalysis (back to 1940), for the hour nearest
  the start, at the start point. Times asked and given in GMT.
- Air quality: `/v1/air-quality` (CAMS: Europe at 11 km, elsewhere 45 km), the US AQI (EPA
  scale, the same categories as AirNow) and each pollutant's, for the nearest hour, local
  time; from about 2023 (earlier hours have no values: nothing found).

No key: its free API is for non-commercial use. With OPEN_METEO_API_KEY, requests go to its
customer servers (`customer-` before the host), with the key as `apikey` in the URL, so
request URLs are never logged and its errors never escape with one (raised `from None`).
Its data is CC BY 4.0: wherever it's shown, it's named (models.conditions.WEATHER_SOURCES).
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

from app.core.config import get_settings

TIMEOUT_S = 20.0
WEATHER_HOST = "archive-api.open-meteo.com"
WEATHER_PATH = "/v1/archive"
AIR_QUALITY_HOST = "air-quality-api.open-meteo.com"
AIR_QUALITY_PATH = "/v1/air-quality"
WEATHER_FIELDS = (
    "temperature_2m",
    "dew_point_2m",
    "relative_humidity_2m",
    "wind_speed_10m",
    "wind_gusts_10m",
    "wind_direction_10m",
    "weather_code",
    "apparent_temperature",
    "precipitation",
    "cloud_cover",
)
# Each pollutant's US AQI, and how AirNow names the pollutant (so both read alike).
POLLUTANTS = {
    "us_aqi_pm2_5": "PM2.5",
    "us_aqi_pm10": "PM10",
    "us_aqi_ozone": "O3",
    "us_aqi_nitrogen_dioxide": "NO2",
    "us_aqi_sulphur_dioxide": "SO2",
    "us_aqi_carbon_monoxide": "CO",
}
# The EPA's categories, by the AQI's upper end (as AirNow numbers them, 1 to 6).
CATEGORIES = (
    (50, "Good"),
    (100, "Moderate"),
    (150, "Unhealthy for Sensitive Groups"),
    (200, "Unhealthy"),
    (300, "Very Unhealthy"),
)
# WMO weather codes, worded as NWS words its descriptions.
WEATHER_CODES = {
    0: "Clear",
    1: "Mostly Clear",
    2: "Partly Cloudy",
    3: "Cloudy",
    45: "Fog",
    48: "Freezing Fog",
    51: "Light Drizzle",
    53: "Drizzle",
    55: "Heavy Drizzle",
    56: "Light Freezing Drizzle",
    57: "Freezing Drizzle",
    61: "Light Rain",
    63: "Rain",
    65: "Heavy Rain",
    66: "Light Freezing Rain",
    67: "Freezing Rain",
    71: "Light Snow",
    73: "Snow",
    75: "Heavy Snow",
    77: "Snow Grains",
    80: "Light Rain Showers",
    81: "Rain Showers",
    82: "Heavy Rain Showers",
    85: "Snow Showers",
    86: "Heavy Snow Showers",
    95: "Thunderstorm",
    96: "Thunderstorm With Hail",
    99: "Thunderstorm With Heavy Hail",
}


class NothingFoundError(Exception):
    """Open-Meteo has no value for that hour and place (before its data starts)."""


class OpenMeteoError(Exception):
    """Open-Meteo failed (unreachable, 4xx, 5xx, rate-limited, unreadable): worth retrying.
    Never holds the URL (or the key in it)."""


@dataclass(frozen=True)
class Weather:
    observed_at: datetime  # the hour
    description: str | None
    temperature_c: float | None
    dewpoint_c: float | None
    relative_humidity_pct: float | None
    wind_speed_mps: float | None
    wind_gust_mps: float | None
    wind_direction_deg: float | None
    raw: dict[str, Any]


@dataclass(frozen=True)
class AirQuality:
    date_observed: date  # local
    hour_observed: int  # local
    local_time_zone: str | None  # the activity's UTC offset, e.g. "GMT-7" (gmt_label)
    aqi: int
    category: str
    category_number: int
    pollutant: str
    raw: list[dict[str, Any]]


def configured() -> bool:
    return get_settings().open_meteo


def new_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """`transport` is for tests. No redirects followed, no proxy settings from the
    environment (an answer elsewhere is an error)."""
    return httpx.Client(timeout=TIMEOUT_S, transport=transport, trust_env=False)


def _get(client: httpx.Client, host: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
    key = get_settings().open_meteo_api_key
    if key is not None:
        host, params = f"customer-{host}", {**params, "apikey": key.get_secret_value()}
    try:
        r = client.get(f"https://{host}{path}", params=params)
        r.raise_for_status()
        body = r.json()
    except httpx.HTTPStatusError as error:
        # `from None`: the original (with the URL) mustn't show in the traceback either.
        status = error.response.status_code
        raise OpenMeteoError(f"Open-Meteo answered {status} for {path}") from None
    except (httpx.HTTPError, ValueError) as error:
        raise OpenMeteoError(f"{type(error).__name__} from Open-Meteo for {path}") from None
    if not isinstance(body, dict) or not isinstance(body.get("hourly"), dict):
        raise OpenMeteoError(f"Open-Meteo sent no hours for {path}")
    return body


def _nearest_hour(at: datetime) -> datetime:
    at = at.astimezone(UTC)
    return at.replace(minute=0, second=0, microsecond=0) + timedelta(hours=at.minute >= 30)


def _hour_of(body: dict[str, Any], hour: str) -> dict[str, Any] | None:
    """That hour's values (`hour` as Open-Meteo writes it, "2026-12-07T17:00")."""
    hourly = body["hourly"]
    times = hourly.get("time")
    if not isinstance(times, list) or hour not in times:
        return None
    i = times.index(hour)
    return {
        name: values[i]
        for name, values in hourly.items()
        if name != "time" and isinstance(values, list) and i < len(values)
    }


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def weather_at(client: httpx.Client, lat: float, lon: float, start: datetime) -> Weather:
    """The model's weather at (lat, lon) for the hour nearest `start`. Raises
    NothingFoundError when it has none, OpenMeteoError when Open-Meteo fails."""
    hour = _nearest_hour(start)
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "start_date": (hour - timedelta(days=1)).date().isoformat(),
        "end_date": hour.date().isoformat(),
        "hourly": ",".join(WEATHER_FIELDS),
        "wind_speed_unit": "ms",  # SI, as stored
        "timezone": "GMT",
    }
    body = _get(client, WEATHER_HOST, WEATHER_PATH, params)
    values = _hour_of(body, hour.strftime("%Y-%m-%dT%H:%M"))
    if values is None or _number(values.get("temperature_2m")) is None:
        raise NothingFoundError("no weather for that hour")
    code = values.get("weather_code")
    return Weather(
        observed_at=hour,
        description=WEATHER_CODES.get(code) if isinstance(code, int) else None,
        temperature_c=_number(values.get("temperature_2m")),
        dewpoint_c=_number(values.get("dew_point_2m")),
        relative_humidity_pct=_number(values.get("relative_humidity_2m")),
        wind_speed_mps=_number(values.get("wind_speed_10m")),
        wind_gust_mps=_number(values.get("wind_gusts_10m")),
        wind_direction_deg=_number(values.get("wind_direction_10m")),
        raw={
            "hour": hour.isoformat(),
            "latitude": body.get("latitude"),
            "longitude": body.get("longitude"),
            "elevation": body.get("elevation"),
            **values,
        },
    )


def _category(aqi: int) -> tuple[str, int]:
    for number, (upper, name) in enumerate(CATEGORIES, start=1):
        if aqi <= upper:
            return name, number
    return "Hazardous", 6


def gmt_label(offset: timedelta | None) -> str:
    """A whole-hour UTC offset as Open-Meteo names one ("GMT-7", "GMT+9", "GMT")."""
    hours = round(offset.total_seconds() / 3600) if offset else 0
    return f"GMT{hours:+d}" if hours else "GMT"


def _whole_hours(offset: timedelta | None) -> timedelta | None:
    """The offset if it's whole hours. The hour is stored as a whole one, and the model's hours
    are UTC's, so where the offset isn't (India's +5:30) the local time would be half past:
    those are given in GMT instead."""
    return offset if offset and offset % timedelta(hours=1) == timedelta() else None


def air_quality_at(
    client: httpx.Client, lat: float, lon: float, start: datetime, utc_offset: timedelta | None
) -> AirQuality:
    """The model's air quality at (lat, lon) for the hour nearest `start`: the US AQI, the
    worst pollutant's. Its hour is given in local time by `utc_offset` (the activity's own,
    from Strava's local start time) when that's whole hours, else (or None) in GMT. Asked
    in GMT, since Open-Meteo's own local times use a zone's standard offset all year (GMT-8
    for Los Angeles in July). Raises
    NothingFoundError when it has none (before its data starts), OpenMeteoError when
    Open-Meteo fails."""
    hour = _nearest_hour(start)
    params = {
        "latitude": f"{lat:.4f}",
        "longitude": f"{lon:.4f}",
        "start_date": hour.date().isoformat(),
        "end_date": hour.date().isoformat(),
        "hourly": ",".join(("us_aqi", *POLLUTANTS)),
        "timezone": "GMT",
    }
    body = _get(client, AIR_QUALITY_HOST, AIR_QUALITY_PATH, params)
    values = _hour_of(body, hour.strftime("%Y-%m-%dT%H:%M"))
    aqi = values.get("us_aqi") if values else None
    if values is None or not isinstance(aqi, int | float):
        raise NothingFoundError("no air quality for that hour")
    offset = _whole_hours(utc_offset)
    local = hour + (offset or timedelta())
    by_pollutant = {
        name: v
        for field, name in POLLUTANTS.items()
        if isinstance(v := values.get(field), int | float)
    }
    worst = max(by_pollutant, key=lambda name: by_pollutant[name]) if by_pollutant else "unknown"
    category, number = _category(round(aqi))
    return AirQuality(
        date_observed=local.date(),
        hour_observed=local.hour,
        local_time_zone=gmt_label(offset),
        aqi=round(aqi),
        category=category,
        category_number=number,
        pollutant=worst,
        raw=[{"hour": hour.isoformat(), **values}],
    )
