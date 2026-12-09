# Import every table model here so SQLModel.metadata is complete for Alembic.
from app.models.api_key import ApiKey
from app.models.conditions import ActivityAirQuality, ActivityWeather
from app.models.device import Device
from app.models.invite import Invite
from app.models.strava import StravaAccount, StravaActivity, StravaGear
from app.models.user import User

__all__ = [
    "ActivityAirQuality",
    "ActivityWeather",
    "ApiKey",
    "Device",
    "Invite",
    "StravaAccount",
    "StravaActivity",
    "StravaGear",
    "User",
]
