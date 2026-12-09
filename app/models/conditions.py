"""Weather and air quality at the start of an outdoor activity: follow-ups for new activities
(app/worker/followups.py). Each source keeps its own table, keyed to the activity, with the
values worth showing in columns and the full response in `raw`.
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import Column, DateTime, ForeignKey
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey


class WeatherBase(SQLModel):
    """An observation from the National Weather Service station nearest the start, taken
    closest to the start time. SI units; any value the station didn't report is None."""

    station_id: str  # e.g. KSFO
    station_name: str | None = None
    observed_at: datetime = Field(sa_type=DateTime(timezone=True))
    description: str | None = None  # e.g. "Partly Cloudy"
    temperature_c: float | None = None
    dewpoint_c: float | None = None
    relative_humidity_pct: float | None = None
    wind_speed_mps: float | None = None
    wind_gust_mps: float | None = None
    wind_direction_deg: float | None = None


class ActivityWeather(WeatherBase, UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "activity_weather"

    activity_id: uuid.UUID = Field(
        sa_column=Column(
            ForeignKey("strava_activities.id", ondelete="CASCADE"), unique=True, nullable=False
        )
    )
    raw: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))


class WeatherPublic(WeatherBase):
    source: str = "National Weather Service"


class AirQualityBase(SQLModel):
    """The EPA's AirNow observation for the start: the latest hour's if the activity started
    recently enough, else the day's. `aqi` is the highest of the pollutants reported, and
    `pollutant` the one it came from. Dates and hours are local to the reporting area, as
    AirNow gives them."""

    date_observed: date
    hour_observed: int | None = None  # local hour (0-23) of an hourly reading; None: the day's
    local_time_zone: str | None = None  # e.g. "PST", as AirNow names it
    aqi: int
    category: str  # e.g. "Good", "Moderate"
    category_number: int  # 1 (Good) to 6 (Hazardous)
    pollutant: str  # e.g. "PM2.5", "O3"
    reporting_area: str | None = None
    state_code: str | None = None


class ActivityAirQuality(AirQualityBase, UUIDPrimaryKey, Timestamps, table=True):
    __tablename__ = "activity_air_quality"

    activity_id: uuid.UUID = Field(
        sa_column=Column(
            ForeignKey("strava_activities.id", ondelete="CASCADE"), unique=True, nullable=False
        )
    )
    # Every pollutant's observation, as AirNow sent them.
    raw: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))


class AirQualityPublic(AirQualityBase):
    source: str = "AirNow (preliminary data)"


class ActivityConditions(SQLModel):
    """What was found for an activity's start; None where nothing was (not looked up: lookups
    off, an indoor or older activity, the source not set up; or nothing there to find)."""

    weather: WeatherPublic | None = None
    air_quality: AirQualityPublic | None = None
