"""Weather and air quality at the start of an outdoor activity: follow-ups for new activities
(app/worker/followups.py). One table for weather and one for air quality, a row per activity
and source (`provider`: nws or open_meteo; airnow or open_meteo), each with the values worth
showing in columns and what the source sent in `raw`. Every source's answer is kept and shown
beside the others; where a source has none (outside the US, for NWS and AirNow), there's no
row.
"""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import Column, DateTime, ForeignKey, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from app.models.base import Timestamps, UUIDPrimaryKey

# Where a row came from, and how pages, the API and webhooks name it (with its attribution).
NWS, AIRNOW, OPEN_METEO = "nws", "airnow", "open_meteo"
WEATHER_SOURCES = {
    NWS: "National Weather Service",
    OPEN_METEO: "Open-Meteo.com (CC BY 4.0), modelled",
}
AIR_QUALITY_SOURCES = {
    AIRNOW: "AirNow (preliminary data)",
    OPEN_METEO: "Open-Meteo.com (CC BY 4.0), CAMS ENSEMBLE model data",
}


class WeatherBase(SQLModel):
    """The weather at the start: from NWS, an observation from the station nearest the start,
    taken closest to the start time; from Open-Meteo, its model's value for the nearest hour
    at that point (no station). SI units; any value the source didn't give is None."""

    provider: str = Field(default=NWS, max_length=20)
    station_id: str | None = None  # e.g. KSFO; None from Open-Meteo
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
    __table_args__ = (
        UniqueConstraint("activity_id", "provider", name="uq_activity_weather_provider"),
        # GET /changes: readings stored or replaced since a time.
        Index("ix_activity_weather_updated_at", "updated_at"),
    )

    activity_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("strava_activities.id", ondelete="CASCADE"), nullable=False)
    )
    raw: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))


class WeatherPublic(WeatherBase):
    source: str = ""  # the provider's name (WEATHER_SOURCES)

    def model_post_init(self, context: Any) -> None:
        self.source = self.source or WEATHER_SOURCES.get(self.provider, self.provider)


class AirQualityBase(SQLModel):
    """The air quality at the start, as a US AQI (the EPA's scale, whichever the source).
    From AirNow, its observation: the latest hour's if the activity started recently enough,
    else the day's, from the nearest monitors. From Open-Meteo, its model's (CAMS) for the
    nearest hour at that point. `aqi` is the highest of the pollutants', and `pollutant` the
    one it came from. Dates and hours are local to where it was, as the source gives them."""

    provider: str = Field(default=AIRNOW, max_length=20)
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
    __table_args__ = (
        UniqueConstraint("activity_id", "provider", name="uq_activity_air_quality_provider"),
        Index("ix_activity_air_quality_updated_at", "updated_at"),
    )

    activity_id: uuid.UUID = Field(
        sa_column=Column(ForeignKey("strava_activities.id", ondelete="CASCADE"), nullable=False)
    )
    # Every pollutant's observation, as AirNow sent them; Open-Meteo's hour, as one entry.
    raw: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))


class AirQualityPublic(AirQualityBase):
    source: str = ""  # the provider's name (AIR_QUALITY_SOURCES)

    def model_post_init(self, context: Any) -> None:
        self.source = self.source or AIR_QUALITY_SOURCES.get(self.provider, self.provider)


class ConditionsSummary(SQLModel):
    """An activity's weather and air quality in a few figures, for lists (on every activity the
    API returns): one reading of each, the first of its sources in the order shown
    (observations first: NWS, AirNow; then Open-Meteo's), each with its source's name for the
    credit. The full readings are GET /activities/{id}/conditions."""

    temperature_c: float | None = None
    description: str | None = None  # e.g. "Partly Cloudy"
    weather_provider: str | None = None  # nws, open_meteo
    weather_source: str | None = None  # its name, for the credit (WEATHER_SOURCES)
    aqi: int | None = None
    aqi_category_number: int | None = None  # 1 (Good) to 6 (Hazardous), the EPA's
    air_quality_provider: str | None = None  # airnow, open_meteo
    air_quality_source: str | None = None  # its name, for the credit (AIR_QUALITY_SOURCES)

    @classmethod
    def of(cls, weather: Any | None, air_quality: Any | None) -> "ConditionsSummary | None":
        """From the first weather and air quality rows (either may be None); None if neither."""
        if weather is None and air_quality is None:
            return None
        summary = cls()
        if weather is not None:
            summary.temperature_c = weather.temperature_c
            summary.description = weather.description
            summary.weather_provider = weather.provider
            summary.weather_source = WEATHER_SOURCES.get(weather.provider, weather.provider)
        if air_quality is not None:
            summary.aqi = air_quality.aqi
            summary.aqi_category_number = air_quality.category_number
            summary.air_quality_provider = air_quality.provider
            summary.air_quality_source = AIR_QUALITY_SOURCES.get(
                air_quality.provider, air_quality.provider
            )
        return summary


class LookupKindProgress(SQLModel):
    """One kind of lookup in a press: how many it asked for, and how many found a reading."""

    lookups: int
    found: int


class LookupProgress(SQLModel):
    """Where the lookups your last "Look up missing" queued have got to (GET
    /activities/conditions/lookup-missing), with those still pending from the press before."""

    asked_at: datetime | None  # when they were queued; null while the press is being queued
    queueing: bool  # the press itself is still pending: more lookups may come
    lookups: int  # every lookup it asked for
    waiting: int  # queued, waiting for its source's turn (a rate limit), or a retry
    running: int
    finished: int  # done: found something or not (including any Redis no longer holds)
    failed: int  # out of retries
    found: int  # a reading is stored for it now
    done: bool  # nothing more to wait for: not queueing, none waiting or running
    # By kind (weather, air_quality, open_meteo_weather, open_meteo_air_quality), those asked.
    by_kind: dict[str, LookupKindProgress]


class ActivityConditions(SQLModel):
    """What was found for an activity's start: every source's answer (`weather_sources`,
    `air_quality_sources`, NWS and AirNow first), and as before, NWS's as `weather` and
    AirNow's as `air_quality` (never another source's, so their fields keep their meaning).
    None or empty where nothing was (not looked up: lookups off, an indoor or older activity,
    the source not set up; or nothing there to find)."""

    weather: WeatherPublic | None = None
    air_quality: AirQualityPublic | None = None
    weather_sources: list[WeatherPublic] = Field(default_factory=list)
    air_quality_sources: list[AirQualityPublic] = Field(default_factory=list)

    @classmethod
    def of(
        cls, weather: list[WeatherPublic], air_quality: list[AirQualityPublic]
    ) -> "ActivityConditions":
        """From every source's answer, in the order shown."""
        return cls(
            weather=next((w for w in weather if w.provider == NWS), None),
            air_quality=next((a for a in air_quality if a.provider == AIRNOW), None),
            weather_sources=weather,
            air_quality_sources=air_quality,
        )
