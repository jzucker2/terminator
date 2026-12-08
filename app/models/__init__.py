# Import every table model here so SQLModel.metadata is complete for Alembic.
from app.models.strava import StravaAccount, StravaActivity, StravaGear
from app.models.user import User

__all__ = ["StravaAccount", "StravaActivity", "StravaGear", "User"]
