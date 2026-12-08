# Import every table model here so SQLModel.metadata is complete for Alembic.
from app.models.api_key import ApiKey
from app.models.invite import Invite
from app.models.strava import StravaAccount, StravaActivity, StravaGear
from app.models.user import User

__all__ = ["ApiKey", "Invite", "StravaAccount", "StravaActivity", "StravaGear", "User"]
