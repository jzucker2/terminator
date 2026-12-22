# Import every table model here so SQLModel.metadata is complete for Alembic.
from app.models.api_key import ApiKey
from app.models.apple_health import AppleHealthDaily, AppleHealthMeasurement
from app.models.bug_report import BugReport
from app.models.changes import Deletion
from app.models.conditions import ActivityAirQuality, ActivityWeather
from app.models.device import Device
from app.models.exercise import Exercise
from app.models.injury import Injury, InjuryCheckIn
from app.models.invite import Invite
from app.models.routine import Routine
from app.models.server_setting import ServerSetting
from app.models.strava import StravaAccount, StravaActivity, StravaBestEffort, StravaGear
from app.models.user import User
from app.models.webhook import Webhook
from app.models.workout import Workout, WorkoutEntry

__all__ = [
    "ActivityAirQuality",
    "ActivityWeather",
    "ApiKey",
    "AppleHealthDaily",
    "AppleHealthMeasurement",
    "BugReport",
    "Deletion",
    "Device",
    "Exercise",
    "Injury",
    "InjuryCheckIn",
    "Invite",
    "Routine",
    "ServerSetting",
    "StravaAccount",
    "StravaActivity",
    "StravaBestEffort",
    "StravaGear",
    "User",
    "Webhook",
    "Workout",
    "WorkoutEntry",
]
