import time
from datetime import UTC, datetime, timedelta
from typing import Any

from stravalib.model import DetailedActivity, SummaryActivity, SummaryAthlete

ATHLETE_ID = 987654


def make_activity(activity_id: int, days_ago: int = 1, **extra: Any) -> dict[str, Any]:
    start = datetime.now(UTC) - timedelta(days=days_ago)
    return {
        "id": activity_id,
        "name": f"Run {activity_id}",
        "sport_type": "Run",
        "type": "Run",
        "start_date": start.isoformat(),
        "start_date_local": start.replace(tzinfo=None).isoformat(),
        "timezone": "(GMT-08:00) America/Los_Angeles",
        "distance": 10012.5,
        "moving_time": 3000,
        "elapsed_time": 3100,
        "total_elevation_gain": 55.0,
        "average_speed": 3.3,
        "max_speed": 5.1,
        "average_heartrate": 150.2,
        "map": {"id": f"a{activity_id}", "summary_polyline": "abc"},
        **extra,
    }


class FakeStrava:
    """Stands in for stravalib.Client and records calls."""

    def __init__(self, activities: list[dict[str, Any]] | None = None) -> None:
        self.activities = activities or []
        self.calls: list[tuple[str, Any]] = []
        self.access_token: str | None = None

    def __call__(self, access_token: str | None = None) -> "FakeStrava":
        self.access_token = access_token
        return self

    def authorization_url(self, **kwargs: Any) -> str:
        self.calls.append(("authorization_url", kwargs))
        return f"https://www.strava.com/oauth/authorize?state={kwargs['state']}"

    def _token(self, suffix: str, expires_in: int = 21600) -> dict[str, Any]:
        return {
            "access_token": f"access-{suffix}",
            "refresh_token": f"refresh-{suffix}",
            "expires_at": int(time.time()) + expires_in,
        }

    def exchange_code_for_token(self, **kwargs: Any):
        self.calls.append(("exchange", kwargs))
        athlete = SummaryAthlete.model_validate(
            {"id": ATHLETE_ID, "firstname": "Ada", "lastname": "Runner"}
        )
        return self._token("1"), athlete

    def refresh_access_token(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("refresh", kwargs))
        return self._token("2")

    def get_activities(self, after=None, before=None, limit=None):
        self.calls.append(("get_activities", {"after": after, "token": self.access_token}))
        return [SummaryActivity.model_validate(a) for a in self.activities]

    def get_activity(self, activity_id: int, include_all_efforts: bool = False):
        self.calls.append(("get_activity", activity_id))
        return DetailedActivity.model_validate(make_activity(activity_id, name="From webhook"))

    def deauthorize(self) -> None:
        self.calls.append(("deauthorize", None))
