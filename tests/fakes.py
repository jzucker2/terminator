import time
from datetime import UTC, datetime, timedelta
from typing import Any

from stravalib import exc
from stravalib.model import DetailedActivity, DetailedAthlete, SummaryActivity, SummaryAthlete
from stravalib.strava_model import DetailedGear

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


def make_gear(gear_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": gear_id,
        "name": f"Shoe {gear_id}",
        "brand_name": "Altra",
        "model_name": "Escalante 3",
        "primary": False,
        "distance": 719053.0,
        "resource_state": 3,
        **extra,
    }


class FakeStrava:
    """Stands in for stravalib.Client and records calls."""

    def __init__(self, activities: list[dict[str, Any]] | None = None) -> None:
        self.activities = activities or []
        self.calls: list[tuple[str, Any]] = []
        self.access_token: str | None = None
        self.athlete_id = ATHLETE_ID
        self.refresh_count = 0
        # Knobs for failure scenarios
        self.revoked = False  # Strava says our grant is gone (401)
        self.deauthorize_error: Exception | None = None
        self.fail_after: int | None = None  # get_activities raises after N items
        self.missing: set[int] = set()  # get_activity 404s for these ids
        self.on_activity: Any = None  # called once, after the first activity is yielded
        self.gear: dict[str, dict[str, Any]] = {}  # get_gear 404s for ids not in here
        # The athlete profile's bikes and shoes (summaries), for GET /athlete.
        self.athlete_bikes: list[dict[str, Any]] = []
        self.athlete_shoes: list[dict[str, Any]] = []
        self.athlete_error: Exception | None = None  # GET /athlete raises this, if set
        self.protocol = FakeProtocol(self)
        self.gear_error: Exception | None = None  # get_gear raises this, if set
        self.detail_extra: dict[str, Any] = {}  # extra fields for get_activity
        self.update_error: Exception | None = None  # update_activity raises this, if set
        self.list_error: Exception | None = None  # get_activities raises this, if set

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
            {"id": self.athlete_id, "firstname": "Ada", "lastname": "Runner"}
        )
        return self._token("1"), athlete

    def refresh_access_token(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("refresh", kwargs))
        if self.revoked:
            raise exc.AccessUnauthorized("Unauthorized")
        self.refresh_count += 1
        return self._token(str(self.refresh_count + 1))

    def get_activities(self, after=None, before=None, limit=None):
        """Like Strava: activities after `after` oldest first, otherwise newest first (before
        `before`, if given)."""
        self.calls.append(
            ("get_activities", {"after": after, "before": before, "token": self.access_token})
        )
        if self.revoked:
            raise exc.AccessUnauthorized("Unauthorized")
        if self.list_error is not None:
            raise self.list_error

        def start(a: dict[str, Any]) -> datetime:
            return datetime.fromisoformat(a["start_date"])

        listed = sorted(self.activities, key=start, reverse=after is None)
        if after is not None:
            listed = [a for a in listed if start(a) > after]
        if before is not None:
            listed = [a for a in listed if start(a) < before]
        for i, a in enumerate(listed):
            if self.fail_after is not None and i >= self.fail_after:
                raise exc.Fault("500 Server Error")
            yield SummaryActivity.model_validate(a)
            if self.on_activity is not None:
                hook, self.on_activity = self.on_activity, None
                hook()

    def get_activity(self, activity_id: int, include_all_efforts: bool = False):
        self.calls.append(("get_activity", activity_id))
        if activity_id in self.missing:
            raise exc.ObjectNotFound("Not Found")
        # One it lists, in full (as Strava would); any other is made up for webhook events.
        listed = next((a for a in self.activities if a["id"] == activity_id), None)
        base = dict(listed) if listed else make_activity(activity_id, name="From webhook")
        return DetailedActivity.model_validate(
            {**base, "athlete": {"id": self.athlete_id}, **self.detail_extra}
        )

    def update_activity(self, activity_id: int, **changes: Any) -> DetailedActivity:
        self.calls.append(("update_activity", {"id": activity_id, **changes}))
        if self.update_error is not None:
            raise self.update_error
        edits = {k: v for k, v in changes.items() if v is not None}
        if edits.get("gear_id") == "none":  # how Strava is told to remove the gear
            edits["gear_id"] = None
        # One it lists keeps the edit, so later answers (and listings) have it, as Strava's do.
        listed = next((a for a in self.activities if a["id"] == activity_id), None)
        if listed is not None:
            listed.update(edits)
            base = dict(listed)
        else:
            base = make_activity(activity_id, name="From webhook")
        current = {**base, "athlete": {"id": self.athlete_id}, **self.detail_extra, **edits}
        return DetailedActivity.model_validate(current)

    def get_gear(self, gear_id: str) -> DetailedGear:
        return DetailedGear.model_validate(self.protocol.get("/gear/{id}", id=gear_id))

    def get_athlete(self):
        self.calls.append(("get_athlete", None))
        if self.revoked:
            raise exc.AccessUnauthorized("Unauthorized")
        return DetailedAthlete.model_validate({"id": self.athlete_id})

    def deauthorize(self) -> None:
        self.calls.append(("deauthorize", self.access_token))
        if self.deauthorize_error is not None:
            raise self.deauthorize_error


class FakeProtocol:
    """Stands in for stravalib's ApiV3 (`client.protocol`): raw JSON, as Strava sends it."""

    def __init__(self, fake: FakeStrava) -> None:
        self.fake = fake

    def get(self, url: str, **kwargs: Any) -> dict[str, Any]:
        f = self.fake
        if url == "/gear/{id}":
            gear_id = kwargs["id"]
            f.calls.append(("get_gear", gear_id))
            if f.gear_error is not None:
                raise f.gear_error
            if gear_id not in f.gear:
                raise exc.ObjectNotFound("Not Found")
            return dict(f.gear[gear_id])
        if url == "/athlete":
            f.calls.append(("get_athlete_json", None))
            if f.athlete_error is not None:
                raise f.athlete_error
            return {"id": f.athlete_id, "bikes": f.athlete_bikes, "shoes": f.athlete_shoes}
        raise NotImplementedError(url)
