# Import every table model here so SQLModel.metadata is complete for Alembic.
from app.models.strava import Activity, StravaAccount
from app.models.user import User

__all__ = ["Activity", "StravaAccount", "User"]
