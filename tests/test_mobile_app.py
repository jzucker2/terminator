"""The iOS app's contract (https://github.com/jzucker2/terminator-iOS): every request the app
makes, sent as it sends it, and every answer checked against what it decodes.

The shapes below mirror the app's `TerminatorKit` (`API/DTOs.swift`, `API/Users.swift`,
`API/Home.swift`, `API/Rotation.swift`, `API/NamePresets.swift`, `API/BugReports.swift`,
`API/Changes.swift`, `API/Exercises.swift`, `API/Workouts.swift`, `API/Routines.swift`,
`API/WorkoutTotals.swift`, `API/Measurements.swift`,
`API/InjuryCourse.swift`, `API/ActivityTotals.swift`, `API/ActivityDetails.swift`,
`API/ActivityRecords.swift`, `API/Invites.swift`, `Support/PushPayload.swift`,
`API/JSONCoding.swift`): a field the app requires must be there and not null, with the JSON
type Swift decodes; an optional one (`String?`) may be null or missing. Renaming or retyping a
field here breaks the app, so a failure in this module means the app needs changing too (or the
server change needs rethinking). Keep the shapes in step with the app's DTOs.
"""

import re
import uuid
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse, urlsplit

import pytest
from sqlmodel import select
from stravalib import exc

from app.core.config import get_settings
from app.core.db import get_async_session, sync_session
from app.core.security import encrypt
from app.models import Device, StravaAccount, StravaActivity, StravaBestEffort, StravaGear, User
from app.models.exercise import ExerciseKind
from app.services import (
    apns,
    apple_health,
    changes,
    exercise_library,
    exercises,
    injuries,
    names,
    pairing,
    presets,
    push,
    routines,
    strava,
    users,
    workouts,
)
from app.services.exercise_library import item_id
from app.worker import followups
from tests.fakes import ATHLETE_ID, FakeStrava, make_activity, make_gear
from tests.test_activities import _add, _user_id
from tests.test_conditions import NOW, WHERE, _opt_in, redis, sources  # noqa: F401
from tests.test_push import START, TOKEN, fake_apns, public_key  # noqa: F401 (fixtures)
from tests.test_push_examples import _examples
from tests.test_sync_once import async_queue, run_jobs  # noqa: F401 (a fixture)

API = "/api/v1"
# The notification payload version the app reads and sends with its device (its
# `PushPayload.supportedVersion`, since its 0.4.0).
APP_PAYLOAD_VERSION = 2
EMAIL = "runner@example.com"
PASSWORD = "hunter2hunter2"
NEW_TOKEN = "ef" * 32
# This install's id, which the app sends with its device since its 0.7.0 (`identifierForVendor`,
# an uppercase UUID).
INSTALL = "3C9D2E1F-7A6B-4C5D-8E9F-0A1B2C3D4E5F"
IPAD = "9A8B7C6D-5E4F-4A3B-8C2D-1E0F9A8B7C6D"  # another device of the same user
PRESET = presets.DEFAULT_PRESETS["Workout"][0]

# --- What the app decodes --------------------------------------------------------------------

UUID, DATE, DAY = "uuid", "date", "day"


class Opt:
    """`T?` in Swift: null or missing is fine."""

    def __init__(self, kind: Any) -> None:
        self.kind = kind


class Map:
    """`[String: T]` in Swift: an object with any keys, each value a `T`."""

    def __init__(self, kind: Any) -> None:
        self.kind = kind


TOKENS = {"access_token": str, "refresh_token": str}  # TokenPair
DEVICE_TOKENS = {**TOKENS, "device_id": UUID}  # DeviceTokens
VERSION = {"version": str}  # ServerVersion
# JobAccepted; `full` since its 0.29.0 (a Strava sync's: whether it gets everything).
JOB = {"job_id": str, "status": str, "already_queued": bool, "full": Opt(bool)}
JOB_STATUS = {"job_id": str, "status": str, "error": Opt(str), "full": Opt(bool)}  # JobStatusDTO
USER = {  # UserDTO
    "id": UUID,
    "email": str,
    "full_name": Opt(str),
    "units": str,
    "week_start": str,
    "time_format": str,
    "notify_new_activities": bool,
    "notify_always": bool,
    "notify_run_always": bool,  # its 0.14.0
    "daily_step_goal": Opt(int),
    # Each kind's switch, and when one was last sent (its 0.8.0).
    "notify_run_shoes": bool,
    "notify_run_rename": bool,
    "notify_workout": bool,
    "notify_yoga": bool,
    "run_shoes_notified_at": Opt(DATE),
    "run_rename_notified_at": Opt(DATE),
    "workout_notified_at": Opt(DATE),
    "yoga_notified_at": Opt(DATE),
    # The post-run stretch (its 0.13.0).
    "stretch_reminders": bool,
    "stretch_window_h": int,
    "run_stretch_notified_at": Opt(DATE),
    # A sync finishing and the injury check-in reminder (its 0.23.0, the server's 0.68.0).
    "notify_sync_done": bool,
    "sync_done_notified_at": Opt(DATE),
    "check_in_reminders": bool,
    "check_in_reminder_hour": int,
    "check_in_notified_at": Opt(DATE),
    "time_zone": Opt(str),  # its 0.24.0: an IANA name, null for the server's
    # Its 0.27.0: "Get everything from Strava again" for admins only, and each kind's goal.
    "is_superuser": bool,
    "measurement_goals": Map(str),
    # Its 0.40.0 (the server's 0.84.0): the weather and air quality switches.
    "look_up_weather": bool,
    "look_up_air_quality": bool,
    "look_up_open_meteo": bool,
}
MEASUREMENT_KIND = {"kind": str, "keep_within": float}  # MeasurementKindDTO
DEVICE = {  # DeviceDTO
    "id": UUID,
    "name": str,
    "platform": str,
    "app_version": Opt(str),
    "has_push_token": bool,
    "push_sandbox": bool,
    "created_at": DATE,
    "last_seen_at": DATE,
    "current": bool,
}
ACTIVITY = {  # ActivityDTO
    "id": UUID,
    "strava_id": int,
    "name": Opt(str),
    "local_name": Opt(str),
    "preset_name": Opt(str),
    "sport_type": Opt(str),
    "start_date": Opt(DATE),
    "distance_m": Opt(float),
    "moving_time_s": Opt(int),
    "elapsed_time_s": Opt(int),
    "total_elevation_gain_m": Opt(float),
    "average_heartrate": Opt(float),
    "gear_id": Opt(str),
    "description": Opt(str),  # only once the server has the full details
    "commute": Opt(bool),
    "trainer": Opt(bool),
    "attribution": Opt(str),
    "generic_name": Opt(bool),
    # What it's missing (#56), for the app's Home tab; read as optional, so older servers work.
    "missing": Opt([str]),
    # Whether it has its full details, for "Get its full details from Strava" (its 0.23.0).
    "details_fetched_at": Opt(DATE),
    # What full details add (its 0.24.0), and `raw` (Strava's payload) on `GET /activities/{id}`
    # and `fetch-details`, from which it reads laps, splits and best efforts leniently
    # (ActivityDetails: anything missing or of another shape is an empty list), so it only
    # needs to be an object.
    "calories_kcal": Opt(float),
    "average_temp_c": Opt(float),
    "perceived_exertion": Opt(float),
    "raw": Opt({}),
    # Its 0.42.0: a short summary of its weather and air quality (server 0.87.0), for list rows and
    # Home; optional, as older servers leave it out. Each half is null without its reading.
    "conditions_summary": Opt(
        {
            "temperature_c": Opt(float),
            "description": Opt(str),
            "weather_provider": Opt(str),
            "weather_source": Opt(str),  # the credit
            "aqi": Opt(int),
            "aqi_category_number": Opt(int),
            "air_quality_provider": Opt(str),
            "air_quality_source": Opt(str),
        }
    ),
}
GEAR = {  # GearDTO
    "strava_id": str,
    "kind": str,
    "name": Opt(str),
    "brand_name": Opt(str),
    "model_name": Opt(str),
    "active": bool,  # required by its 0.6.0; read as optional since its 0.7.0
    "default": bool,  # likewise
    # Since its 0.7.0 (the Profile tab's gear, terminator-iOS#9), all optional:
    "description": Opt(str),
    "primary": Opt(bool),
    "retired": Opt(bool),
    "distance_m": Opt(float),
    "deleted_in_strava": Opt(bool),
    "is_active": Opt(bool),
    "is_running": Opt(bool),
    "local_default": Opt(bool),
    "activity_count": Opt(int),
    "activity_distance_m": Opt(float),
    "first_used_at": Opt(DATE),
    "last_used_at": Opt(DATE),
    "running": Opt(bool),
}
GEAR_REFRESH = {"queued": int}  # GearRefresh
SUMS = {  # ActivityTotalsDTO.Sums (API/ActivityTotals.swift, its 0.21.0)
    "count": int,
    "distance_m": float,
    "moving_time_s": int,
    "total_elevation_gain_m": float,
}
TOTALS = {  # ActivityTotalsDTO: every key required but a bucket's `sport_type`
    "period": str,  # week, month or year
    "week_start": str,
    "buckets": [{**SUMS, "start": DAY, "sport_type": Opt(str)}],  # the sums are its own keys
    "total": SUMS,
    "garmin_devices": [str],
}
# ActivityPage: since its 0.29.0 only these (it pages by `next_cursor`, no longer `offset`).
PAGE = {"items": [ACTIVITY], "total": int, "next_cursor": Opt(str)}
RECORD_EFFORT = {  # ActivityRecordsDTO.Effort (API/ActivityRecords.swift, its 0.33.0)
    "elapsed_time_s": int,
    "pr_rank": Opt(int),
    "activity_id": UUID,
    "activity_name": Opt(str),
    "start_date": DATE,
    "attribution": Opt(str),
}
RECORDS = {  # ActivityRecordsDTO (its 0.33.0)
    "distances": [{"name": str, "distance_m": float, "efforts": [RECORD_EFFORT]}],
    "runs_without_details": int,
    "garmin_devices": [str],
    "years": Opt([int]),  # `[Int]?`: a 0.77.0 server sends none
}
CHECK_IN = {  # CheckInDTO (its 0.7.0, terminator-iOS#9)
    "id": UUID,
    "checked_on": DAY,
    "pain": Opt(int),
    "feeling": Opt(str),
    "note": Opt(str),
    "created_at": DATE,
    "client_id": Opt(str),  # its local id, as it sent it
}
INJURY = {  # InjuryDTO
    "id": UUID,
    "name": str,
    "body_part": Opt(str),
    "side": Opt(str),
    "started_on": DAY,
    "ended_on": Opt(DAY),
    "note": Opt(str),
    "created_at": DATE,
    "client_id": Opt(str),
    "last_check_in": Opt(CHECK_IN),
    "check_ins": Opt([CHECK_IN]),  # only in one injury's answer
}
# CheckInChangeDTO (its 0.19.0): a check-in in `/changes`, with its injury's id.
CHECK_IN_CHANGE = {**CHECK_IN, "injury_id": UUID}
COURSE_ACTIVITY = {  # CourseActivityDTO (API/InjuryCourse.swift, its 0.20.0)
    "id": UUID,
    "name": Opt(str),
    "sport_type": Opt(str),
    "start_date": Opt(DATE),
    "attribution": Opt(str),
}
COURSE_DAY = {"date": DAY, "check_ins": [CHECK_IN], "activities": [COURSE_ACTIVITY]}
MEASUREMENT = {  # MeasurementDTO
    "id": UUID,
    "kind": str,
    "value": float,
    "unit": str,
    "measured_at": DATE,
    "source": str,
    "source_name": Opt(str),
    "sample_id": Opt(str),
    # The local id it was added by hand with (its 0.46.0), which finds one still queued.
    "client_id": Opt(str),
}
DAY_TOTALS = {  # DayDTO
    "day": DAY,
    "steps": Opt(int),
    "running_steps": Opt(int),
    "walking_steps": Opt(int),
    "walking_running_distance_m": Opt(float),
    "flights_climbed": Opt(int),
    "active_energy_kcal": Opt(float),
}
REFUSED = {"index": int, "error": str}
UPLOAD_RESULT = {  # HealthUploadResult
    "stored": int,
    "updated": int,
    "unchanged": int,
    "deleted": int,
    "refused": [REFUSED],
    "daily": {"stored": int, "updated": int, "unchanged": int, "refused": [REFUSED]},
}
PUSH_PAYLOAD = {  # PushPayload: every key optional (decodeIfPresent)
    "v": Opt(int),
    "event": Opt(str),
    "activity_id": Opt(UUID),
    "sport_type": Opt(str),
    "missing": Opt([str]),
    "rename_on_strava": Opt(bool),
    "shoes": Opt([{"id": str, "name": str, "current": bool}]),
    "presets": Opt([str]),
    "rename": Opt(bool),
    "injury_ids": Opt([UUID]),  # a check-in reminder's (its 0.23.0)
}
# FastAPI's errors, as ServerErrorBody reads them: `detail` a string, or a list of {"msg"}.
# Weather and air quality (API/Conditions.swift, its 0.40.0, the server's 0.84.0 and 0.86.0).
CONDITIONS_SOURCE = {"configured": bool, "enabled": bool, "on": bool, "days_back": int}
WEATHER_READING = {  # WeatherReading
    "provider": str,
    "source": str,
    "observed_at": DATE,
    "station_id": Opt(str),
    "station_name": Opt(str),
    "description": Opt(str),
    "temperature_c": Opt(float),
    "dewpoint_c": Opt(float),
    "relative_humidity_pct": Opt(float),
    "wind_speed_mps": Opt(float),
    "wind_gust_mps": Opt(float),
    "wind_direction_deg": Opt(float),
}
AIR_QUALITY_READING = {  # AirQualityReading
    "provider": str,
    "source": str,
    "date_observed": str,  # the local day, kept as text
    "hour_observed": Opt(int),
    "local_time_zone": Opt(str),
    "aqi": int,
    "category": str,
    "category_number": int,
    "pollutant": str,
    "reporting_area": Opt(str),
    "state_code": Opt(str),
}
# ActivityConditions: `weather` and `air_quality` (NWS's and AirNow's only) aren't read.
CONDITIONS = {"weather_sources": [WEATHER_READING], "air_quality_sources": [AIR_QUALITY_READING]}
LOOKUP_QUEUED = {"job_id": str, "status": str, "already_queued": bool}  # ConditionsLookupQueued
# Its 0.43.0 (the server's 0.88.0, terminator-iOS#77): Settings follows "Look up missing", first
# what its job queued (GET /jobs/{id}'s `result`, ConditionsLookupResult), then the lookups
# until `done` (ConditionsLookupProgress; `asked_at` isn't read).
LOOKUP_RESULT = {"activities": int, "queued": int, "deferred": int, "tried_before": int}
LOOKUP_PROGRESS = {
    "queueing": bool,
    "lookups": int,
    "waiting": int,
    "running": int,
    "finished": int,
    "failed": int,
    "found": int,
    "done": bool,
    "by_kind": Map({"lookups": int, "found": int}),
}
CLIENT_CONFIG = {  # ClientConfig (its 0.4.0: read on each refresh)
    "features": {
        "health_sync": bool,  # FeatureFlag.healthSync
        "background_refresh": bool,  # .backgroundRefresh
        "notification_actions": bool,  # .notificationActions
        "verbose_logging": bool,  # .verboseLogging
    },
    "web_app": bool,  # its 0.38.0: whether to show "Open on the server" (terminator-iOS#55)
    # Its 0.40.0 (the server's 0.86.0): which weather and air quality sources the server offers.
    "conditions": {
        "weather": CONDITIONS_SOURCE,
        "air_quality": CONDITIONS_SOURCE,
        "open_meteo": CONDITIONS_SOURCE,
    },
}
# Its 0.38.0's sign-up screen (terminator-iOS#57): who may sign up.
SIGNUPS = {"signups": str}  # GET /auth/signups: "open", "invite" or "closed"
# CreatedInvite (its 0.38.0): POST /admin/invites' answer.
INVITE = {"code": str, "link": str, "expires_at": DATE}
REGISTERED = {"id": UUID, "email": str}  # POST /auth/register's answer (the user)
ERROR = {"detail": str}
VALIDATION_ERROR = {"detail": [{"msg": str}]}
# Home (API/Home.swift, its 0.10.0): only the Strava account's freshness and the rotation.
STRAVA_FRESHNESS = {"last_synced_at": Opt(DATE), "last_event_at": Opt(DATE), "webhook": bool}
ROTATION_DAY = {  # RotationDayDTO: done and garmin_devices decodeIfPresent
    "date": DAY,
    "rotation_day": Opt(int),
    "workouts": [str],
    "done": Opt([str]),
    "garmin_devices": Opt([str]),
    # RotationRoutineDTO (its 0.49.0)
    "routines": Opt([{"workout": str, "routine_id": UUID, "name": str}]),
}
HOME = {  # HomeDTO
    "timezone": str,  # without a `tz`, the server's, which its workouts' today goes by (0.48.0)
    "strava": Opt(STRAVA_FRESHNESS),
    "rotation": Opt(
        {  # RotationStatusDTO
            "yesterday": ROTATION_DAY,
            "today": ROTATION_DAY,
            "tomorrow": ROTATION_DAY,
            "paused": [str],
        }
    ),
}
ROTATION_RULES = {  # RotationRules (API/Rotation.swift, its 0.12.0): every key decodeIfPresent
    "days": Opt([[str]]),
    "show_on_home": Opt(bool),
    "paused": Opt([str]),
    "routines": Opt(Map(UUID)),  # its 0.49.0
}
NAME_PRESETS = {"presets": Map([str]), "defaults": bool}  # NamePresets
BUG_REPORT_RECEIPT = {"id": UUID, "created_at": DATE, "client_id": Opt(str)}  # its 0.12.0
EXERCISE = {  # ExerciseDTO (API/Exercises.swift, its 0.47.0)
    "id": UUID,
    "kind": str,
    "source": str,
    "name": str,
    **dict.fromkeys(("attribution", "client_id"), Opt(str)),
    # ExerciseFields, all but the name decodeIfPresent.
    **dict.fromkeys(("sanskrit", "category", "level", "equipment", "mechanic"), Opt(str)),
    **dict.fromkeys(("force", "description", "breath", "gaze"), Opt(str)),
    **dict.fromkeys(("alt_names", "muscles", "secondary_muscles"), Opt([str])),
    **dict.fromkeys(("cues", "modifications", "avoid_if"), Opt([str])),
    "hold_s": Opt(int),
}
# ExerciseListDTO: since its 0.49.0 it pages by `next_cursor`, no longer `offset`.
EXERCISES = {"total": int, "items": [EXERCISE], "next_cursor": Opt(str)}
ENTRY = {  # WorkoutEntry
    "id": UUID,
    "exercise_id": UUID,
    "name": str,
    "kind": str,
    "exercise_deleted": Opt(bool),
    "attribution": Opt(str),
    "sets": Opt([{"reps": Opt(int), "weight_kg": Opt(float), "duration_s": Opt(int)}]),
    "note": Opt(str),
}
WORKOUT = {  # WorkoutDTO (API/Workouts.swift, its 0.48.0)
    "id": UUID,
    "created_at": DATE,
    "client_id": Opt(str),
    "name": Opt(str),
    "done_on": DAY,
    "note": Opt(str),
    "activity_id": Opt(UUID),
    "entries": [ENTRY],
}
WORKOUTS = {"total": int, "items": [WORKOUT], "next_cursor": Opt(str)}  # WorkoutListDTO, likewise
ROUTINE = {  # RoutineDTO (API/Routines.swift, its 0.49.0)
    "id": UUID,
    "name": str,
    "source": str,
    "note": Opt(str),
    "client_id": Opt(str),
    "entries": [ENTRY],
}
ROUTINES = {"items": [ROUTINE]}  # RoutineListDTO
WORKOUT_SUMS = {  # WorkoutTotalsDTO.Sums (API/WorkoutTotals.swift, its 0.49.0)
    "workouts": Opt(int),  # a muscle has none
    **dict.fromkeys(("sets", "reps", "duration_s"), int),
    "volume_kg": float,
}
WORKOUT_TOTALS = {  # WorkoutTotalsDTO
    "period": str,
    "week_start": str,
    "buckets": [{"start": DAY, **WORKOUT_SUMS}],
    "total": WORKOUT_SUMS,
    "muscles": [{"muscle": str, "helped_sets": int, **WORKOUT_SUMS}],
    "exercises": [
        {
            "exercise_id": UUID,
            "name": str,
            "kind": str,
            "exercise_deleted": bool,
            "attribution": Opt(str),
            **WORKOUT_SUMS,
        }
    ],
}
BEST = {  # ExerciseProgressDTO.Best
    "done_on": DAY,
    "workout_id": UUID,
    **dict.fromkeys(("reps", "duration_s"), Opt(int)),
    **dict.fromkeys(("weight_kg", "one_rep_max_kg"), Opt(float)),
}
EXERCISE_PROGRESS = {  # ExerciseProgressDTO
    "exercise_id": UUID,
    **dict.fromkeys(("heaviest", "one_rep_max", "most_reps", "longest"), Opt(BEST)),
    "days": [
        {
            "done_on": DAY,
            **dict.fromkeys(("sets", "reps", "duration_s"), int),
            "volume_kg": float,
            **dict.fromkeys(("most_reps", "longest_s"), Opt(int)),
            **dict.fromkeys(("heaviest_kg", "one_rep_max_kg"), Opt(float)),
        }
    ],
}
CHANGES = {  # ChangesDTO (API/Changes.swift, its 0.16.0): all but `cursor` decodeIfPresent
    "cursor": str,
    "reset": Opt(bool),
    "refetch_activities": Opt(bool),
    "activities": Opt([ACTIVITY]),
    "measurements": Opt([MEASUREMENT]),
    "days": Opt([DAY_TOTALS]),
    "gear": Opt([GEAR]),  # null: unchanged; a list: the whole list
    "injuries": Opt([INJURY]),  # likewise
    "check_ins": Opt([CHECK_IN_CHANGE]),  # its 0.19.0
    # Its 0.49.0, as are the two in `deleted`.
    "exercises": Opt([EXERCISE]),
    "refetch_exercises": Opt(bool),
    "workouts": Opt([WORKOUT]),
    "refetch_workouts": Opt(bool),
    "routines": Opt([ROUTINE]),  # null: unchanged; a list: the whole list
    "deleted": Opt(
        {
            "activities": Opt([UUID]),
            "measurements": Opt([UUID]),
            "days": Opt([DAY]),
            "check_ins": Opt([UUID]),  # its 0.19.0
            "exercises": Opt([UUID]),
            "workouts": Opt([UUID]),
        }
    ),
}


def _server_date(raw: str) -> bool:
    """`ServerDate.parse`: an ISO 8601 date and time. The server always sends an offset."""
    try:
        return "T" in raw and datetime.fromisoformat(raw).tzinfo is not None
    except ValueError:
        return False


def _check(value: Any, kind: Any, where: str = "$") -> None:
    """Fails unless `value` decodes as the app's `kind` would."""
    if isinstance(kind, Opt):
        if value is not None:
            _check(value, kind.kind, where)
        return
    assert value is not None, f"{where}: null, but the app requires it"
    if isinstance(kind, dict):
        assert isinstance(value, dict), f"{where}: {value!r} isn't an object"
        for key, inner in kind.items():
            if key not in value:
                assert isinstance(inner, Opt), f"{where}.{key}: missing, but the app requires it"
                continue
            _check(value[key], inner, f"{where}.{key}")
    elif isinstance(kind, Map):
        assert isinstance(value, dict), f"{where}: {value!r} isn't an object"
        for key, inner in value.items():
            _check(inner, kind.kind, f"{where}.{key}")
    elif isinstance(kind, list):
        assert isinstance(value, list), f"{where}: {value!r} isn't a list"
        for i, item in enumerate(value):
            _check(item, kind[0], f"{where}[{i}]")
    elif kind is bool:
        assert type(value) is bool, f"{where}: {value!r} isn't a Bool"
    elif kind is int:
        assert type(value) is int, f"{where}: {value!r} isn't an Int"
    elif kind is float:  # Swift's Double takes an integer too
        assert type(value) in (int, float), f"{where}: {value!r} isn't a Double"
    elif kind is str:
        assert isinstance(value, str), f"{where}: {value!r} isn't a String"
    elif kind == UUID:
        assert isinstance(value, str), f"{where}: {value!r} isn't a UUID"
        uuid.UUID(value)
    elif kind == DATE:
        assert isinstance(value, str) and _server_date(value), f"{where}: {value!r} isn't a date"
    elif kind == DAY:  # DayKey: yyyy-MM-dd
        assert isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), where
    else:
        raise AssertionError(f"unknown kind {kind!r}")


def _decoded(response, kind: Any, status: int = 200) -> Any:
    assert response.status_code == status, response.text
    body = response.json()
    _check(body, kind)
    return body


def test_the_checks_catch_what_would_break_the_app():
    for bad in (
        {"version": None},  # null where required
        {},  # missing where required
        {"version": 1},  # a number for a String
    ):
        with pytest.raises(AssertionError):
            _check(bad, VERSION)
    with pytest.raises(AssertionError):
        _check({**dict.fromkeys(JOB, 0), "job_id": "j", "status": "queued"}, JOB)  # 0 for a Bool
    with pytest.raises(AssertionError):
        _check({"day": "2026-12-07", "steps": 1.5}, DAY_TOTALS)  # a fraction for an Int
    with pytest.raises(AssertionError):
        _check({"measured_at": "2026-12-07"}, {"measured_at": DATE})  # a day for a date
    with pytest.raises(AssertionError):
        _check({"presets": {"Workout": "Leg Day"}, "defaults": True}, NAME_PRESETS)  # not a list
    with pytest.raises(AssertionError):
        _check({"days": [["Leg Day", 3]]}, ROTATION_RULES)  # a number among the names
    _check({"day": "2026-12-07", "steps": None}, DAY_TOTALS)  # null or missing optionals
    _check({}, ROTATION_RULES)  # all optional
    _check({"value": 3}, {"value": float})  # a Double from an integer


# --- Helpers ---------------------------------------------------------------------------------


def _not_again(asked: list[Any], page: Any) -> None:
    """Fails if a page asked for already is next: read on, it would never end."""
    assert page not in asked, f"the same page again: {page}"
    asked.append(page)


def _bearer(body: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {body['access_token']}"}


def _device_body(**device: Any) -> dict:
    """DeviceLoginRequest, as the app encodes it (keys sorted; nil fields left out)."""
    return {
        "device": {
            "app_version": "1.0 (12)",
            "name": "Ada's iPhone",
            "platform": "ios",
            "push_payload_version": APP_PAYLOAD_VERSION,
            "push_sandbox": True,
            "push_token": TOKEN,
            "client_id": INSTALL,
            **device,
        },
        "email": EMAIL,
        "password": PASSWORD,
    }


async def _log_in(client, **device: Any) -> dict:
    r = await client.post(f"{API}/auth/device-login", json=_device_body(**device))
    return _decoded(r, DEVICE_TOKENS, 201)


@pytest.fixture
def fake(monkeypatch) -> FakeStrava:
    f = FakeStrava()
    monkeypatch.setattr(strava, "new_client", f)
    return f


@pytest.fixture
async def account(client, fake) -> uuid.UUID:
    """A user (signed up as on the web) with Strava linked, write permission and two shoes."""
    r = await client.post(f"{API}/auth/register", json={"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 201, r.text
    user_id = _user_id()
    with sync_session() as s:
        s.add(
            StravaAccount(
                user_id=user_id,
                athlete_id=ATHLETE_ID,
                scope="read,activity:read_all,activity:write",
                access_token_enc=encrypt("a"),
                refresh_token_enc=encrypt("r"),
                expires_at=datetime(2100, 1, 1, tzinfo=NOW.tzinfo),
            )
        )
        for gear_id, name, primary in (("g1", "Pegasus 41", True), ("g2", "Vaporfly 3", False)):
            s.add(
                StravaGear(
                    user_id=user_id,
                    athlete_id=ATHLETE_ID,
                    strava_id=gear_id,
                    kind="shoe",
                    name=name,
                    primary=primary,
                    fetched_at=NOW,
                )
            )
        s.commit()
    return user_id


def _activity(activity_id: uuid.UUID | str) -> StravaActivity:
    with sync_session() as s:
        return s.get(StravaActivity, uuid.UUID(str(activity_id)))


# --- A session, in the app's order ----------------------------------------------------------


async def test_version_needs_no_login(client):
    """About and bug reports, from the login screen too: outside /api/v1."""
    _decoded(await client.get("/version"), VERSION)


def _signups(monkeypatch, mode: str) -> None:
    monkeypatch.setattr(get_settings(), "signups", mode)


async def test_signing_up(client, monkeypatch):
    """Sign-up in the app (not built yet; docs: accounts.md, "Signing up in the app"): it asks
    whether the server takes sign-ups, signs up, then logs in as usual. A retry whose first
    answer was lost gets a 409 (the email is taken now), and logging in with the same email
    and password finishes it."""
    _signups(monkeypatch, "open")
    assert _decoded(await client.get(f"{API}/auth/signups"), SIGNUPS) == {"signups": "open"}
    body = {"email": EMAIL, "password": PASSWORD, "full_name": "Ada"}
    made = _decoded(await client.post(f"{API}/auth/register", json=body), REGISTERED, 201)
    assert made["email"] == EMAIL
    again = await client.post(f"{API}/auth/register", json=body)
    assert _decoded(again, ERROR, 409)["detail"] == "That email is already registered."
    await _log_in(client)  # DEVICE_TOKENS, 201

    # Its checks: a password too short (8 to 128) is a 422, as FastAPI says it.
    short = {"email": "short@example.com", "password": "short"}
    _decoded(await client.post(f"{API}/auth/register", json=short), VALIDATION_ERROR, 422)

    # An invite-only server: the code is needed, and works once.
    _signups(monkeypatch, "invite")
    assert (await client.get(f"{API}/auth/signups")).json() == {"signups": "invite"}
    invited = {"email": "invited@example.com", "password": PASSWORD}
    r = await client.post(f"{API}/auth/register", json=invited)
    assert _decoded(r, ERROR, 403)["detail"].startswith("Sign-ups need an invite code")
    with sync_session() as s:
        admin = s.exec(select(User)).one()
    code = await _invite(admin.id)
    r = await client.post(f"{API}/auth/register", json={**invited, "invite_code": code})
    _decoded(r, REGISTERED, 201)
    r = await client.post(
        f"{API}/auth/register", json={**invited, "email": "late@example.com", "invite_code": code}
    )
    assert "invite code isn't valid" in _decoded(r, ERROR, 403)["detail"]

    # A closed server: the screen isn't offered; a sign-up sent anyway is a 403.
    _signups(monkeypatch, "closed")
    assert (await client.get(f"{API}/auth/signups")).json() == {"signups": "closed"}
    r = await client.post(f"{API}/auth/register", json={**invited, "email": "no@example.com"})
    assert _decoded(r, ERROR, 403)["detail"].startswith("Sign-ups are closed")

    # Too many from one address: a 429 with Retry-After.
    _signups(monkeypatch, "open")
    monkeypatch.setattr(get_settings(), "signups_per_ip_per_hour", 1)
    r = await client.post(f"{API}/auth/register", json={**invited, "email": "many@example.com"})
    _decoded(r, ERROR, 429)
    assert int(r.headers["Retry-After"]) > 0


async def _invite(admin_id: uuid.UUID) -> str:
    """An invite code, as Admin makes one."""
    async for session in get_async_session():
        admin = await session.get(User, admin_id)
        assert admin is not None
        # Without a client_id, nothing goes to Redis.
        _, code, _ = await users.create_invite(session, None, admin, None, 7)  # type: ignore[arg-type]
        return code
    raise AssertionError("no session")


async def test_inviting_someone(client, account):
    """Settings > Invite someone (its 0.38.0, for the server's superusers): `POST /admin/invites`
    with an empty body, for the defaults, showing the code, the link and a QR code of it. With
    its own id as `client_id` (once the server takes it, 0.82.0), an invite whose answer was
    lost comes back with the same code when sent again."""
    headers = _bearer(await _log_in(client))
    r = await client.post(f"{API}/admin/invites", json={}, headers=headers)
    assert _decoded(r, ERROR, 403)["detail"]  # not a superuser: Settings doesn't offer it
    with sync_session() as s:
        user = s.exec(select(User)).one()
        user.is_superuser = True
        s.add(user)
        s.commit()
    me = _decoded(await client.get(f"{API}/users/me", headers=headers), USER)
    assert me["is_superuser"] is True  # what the app reads to offer it

    made = _decoded(
        await client.post(f"{API}/admin/invites", json={}, headers=headers), INVITE, 201
    )
    assert made["code"].startswith("inv_")
    assert urlparse(made["link"]).scheme == "terminator"  # a URL Swift reads
    assert parse_qs(urlparse(made["link"]).query)["code"] == [made["code"]]

    body = {"client_id": "C1D2E3F4-A5B6-4C7D-8E9F-0A1B2C3D4E5F"}  # its own id, a Swift UUID
    first = _decoded(
        await client.post(f"{API}/admin/invites", json=body, headers=headers), INVITE, 201
    )
    again = _decoded(await client.post(f"{API}/admin/invites", json=body, headers=headers), INVITE)
    assert again["code"] == first["code"] and again["link"] == first["link"]


async def test_logging_in_and_the_settings_screen(client, account):
    tokens = await _log_in(client)
    headers = _bearer(tokens)

    me = _decoded(await client.get(f"{API}/users/me", headers=headers), USER)
    assert me["email"] == EMAIL and me["notify_new_activities"] is False

    # PreferencesUpdate sends only what changed; 0 removes the step goal.
    update = {"daily_step_goal": 8000, "notify_new_activities": True, "units": "imperial"}
    r = await client.patch(f"{API}/users/me/preferences", json=update, headers=headers)
    me = _decoded(r, USER)
    assert (me["daily_step_goal"], me["notify_new_activities"], me["units"]) == (
        8000,
        True,
        "imperial",
    )
    r = await client.patch(
        f"{API}/users/me/preferences",
        json={"daily_step_goal": 0, "notify_always": True},
        headers=headers,
    )
    me = _decoded(r, USER)
    assert me["daily_step_goal"] is None and me["notify_always"] is True
    assert me["units"] == "imperial"  # left out, so kept

    # Each switch on its own, as the app sends them: a kind, the post-run stretch and its
    # window, and every run; and (its 0.19.0, Settings > Preferences) the week's first day.
    for update in (
        {"week_start": "sunday"},
        {"notify_yoga": False},
        {"stretch_reminders": False},
        {"stretch_window_h": 5},
        {"notify_run_always": True},
        # Its 0.23.0: a sync finishing, and the check-in reminder and its hour.
        {"notify_sync_done": True},
        {"check_in_reminders": True},
        {"check_in_reminder_hour": 7},
        {"time_zone": "Asia/Tokyo"},  # its 0.24.0, Settings > Preferences
    ):
        r = await client.patch(f"{API}/users/me/preferences", json=update, headers=headers)
        me = _decoded(r, USER)
        assert {k: me[k] for k in update} == update
    assert me["notify_yoga"] is False and me["stretch_reminders"] is False  # kept

    # Its 0.27.0, Settings > Measurement goals: MeasurementGoalChanges, a kind's goal or null
    # to remove it, merged into the user's.
    assert me["is_superuser"] is False and me["measurement_goals"] == {}
    goals = {"measurement_goals": {"weight": "lose", "waist": "keep"}}
    r = await client.patch(f"{API}/users/me/preferences", json=goals, headers=headers)
    assert _decoded(r, USER)["measurement_goals"] == {"weight": "lose", "waist": "keep"}
    goals = {"measurement_goals": {"waist": None}}
    r = await client.patch(f"{API}/users/me/preferences", json=goals, headers=headers)
    assert _decoded(r, USER)["measurement_goals"] == {"weight": "lose"}
    # The server's zone again is "" (PreferencesUpdate.timeZone(nil)); an unknown one is a 422.
    r = await client.patch(f"{API}/users/me/preferences", json={"time_zone": ""}, headers=headers)
    assert _decoded(r, USER)["time_zone"] is None
    r = await client.patch(
        f"{API}/users/me/preferences", json={"time_zone": "Mars/Olympus_Mons"}, headers=headers
    )
    assert _decoded(r, VALIDATION_ERROR, 422)["detail"][0]["msg"]

    # Devices: this phone, current, sandbox as it said.
    (device,) = _decoded(await client.get(f"{API}/devices", headers=headers), [DEVICE])
    assert device["id"] == tokens["device_id"]
    assert (device["current"], device["has_push_token"], device["push_sandbox"]) == (
        True,
        True,
        True,
    )
    assert device["app_version"] == "1.0 (12)" and "push_token" not in device

    assert _payload_version(tokens) == APP_PAYLOAD_VERSION

    # On each launch: a new token and version (DeviceUpdate leaves nil fields out).
    r = await client.patch(
        f"{API}/devices/current",
        json={
            "app_version": "1.1 (13)",
            "push_payload_version": APP_PAYLOAD_VERSION,
            "push_sandbox": False,
            "push_token": NEW_TOKEN,
        },
        headers=headers,
    )
    device = _decoded(r, DEVICE)
    assert (device["app_version"], device["push_sandbox"], device["name"]) == (
        "1.1 (13)",
        False,
        "Ada's iPhone",
    )
    # Notifications turned off on the phone: clearPushToken sends null, and the payload version
    # (left out) is kept.
    r = await client.patch(f"{API}/devices/current", json={"push_token": None}, headers=headers)
    assert _decoded(r, DEVICE)["has_push_token"] is False
    assert _payload_version(tokens) == APP_PAYLOAD_VERSION
    # A test notification now has nowhere to go: 409, with a detail the app shows.
    r = await client.post(f"{API}/devices/current/test-push", headers=headers)
    assert _decoded(r, ERROR, 409)["detail"]


def _payload_version(tokens: dict) -> int | None:
    with sync_session() as s:
        return s.get(Device, uuid.UUID(tokens["device_id"])).push_payload_version


@pytest.mark.no_database
def test_every_documented_payload_decodes_as_the_app_reads_it():
    """Every kind's example in docs/push-notifications.md (which tests/test_push_examples.py
    checks is what's sent), the two of its 0.23.0 (a sync finishing, a check-in reminder's
    `injury_ids`) included."""
    examples = _examples()
    assert {category for category, _ in examples} == {c.value for c in push.Category}
    for (category, _), example in examples.items():
        _check(example["terminator"], PUSH_PAYLOAD, category)


def test_the_app_reads_the_servers_payload_version():
    """The app sends the version it reads; were the server's newer, every notification would be
    held back from it (`old_app`), so a new payload version needs a new app first."""
    assert push.PAYLOAD_VERSION == APP_PAYLOAD_VERSION


async def test_a_test_notification(client, account, fake_apns):
    headers = _bearer(await _log_in(client))
    job = _decoded(await client.post(f"{API}/devices/current/test-push", headers=headers), JOB, 202)
    (request,) = fake_apns.requests
    assert str(request.url) == f"{apns.SANDBOX}/3/device/{TOKEN}"  # push_sandbox: true
    r = await client.get(f"{API}/jobs/{job['job_id']}", headers=headers)
    assert r.json()["result"] == "sent"


async def test_a_strava_sync_and_its_job(client, account, fake):
    """Its 0.26.0's "Get everything from Strava again" (offered to admins only since its
    0.27.0, by `is_superuser`), and its job's state, read with `GET /jobs/{id}`."""
    headers = _bearer(await _log_in(client))
    # Not an admin: a 403, which it reads as "only the server's admins can".
    r = await client.post(f"{API}/strava/sync", params={"full": "true"}, headers=headers)
    assert _decoded(r, ERROR, 403)["detail"] == "Requires a superuser"
    job = _decoded(await client.post(f"{API}/strava/sync", headers=headers), JOB, 202)
    state = _decoded(await client.get(f"{API}/jobs/{job['job_id']}", headers=headers), JOB_STATUS)
    assert state["status"] == "finished" and state["error"] is None
    # The account's first sync: full though not asked for, as `full` says.
    assert job["full"] is True and state["full"] is True

    # An admin's full sync (its 0.29.0 reads `full`: false would mean an update was already
    # under way, which it follows, then asks again once).
    with sync_session() as s:
        user = s.get(User, account)
        user.is_superuser = True
        s.add(user)
        s.commit()
    r = await client.post(f"{API}/strava/sync", params={"full": "true"}, headers=headers)
    job = _decoded(r, JOB, 202)
    assert job["full"] is True
    state = _decoded(await client.get(f"{API}/jobs/{job['job_id']}", headers=headers), JOB_STATUS)
    assert state["full"] is True


async def test_a_full_sync_asked_for_during_an_update(client, account, fake, async_queue):
    """Its 0.29.0: a full sync asked for while an ordinary update is queued gets that job,
    `full` false, in the answer and from `GET /jobs/{id}`; it follows the job until it's done,
    then asks for the full sync again once, which is a full one."""
    with sync_session() as s:
        user = s.get(User, account)
        user.is_superuser = True
        s.add(user)
        s.commit()
    headers = _bearer(await _log_in(client))
    await client.post(f"{API}/strava/sync", headers=headers)  # the first sync: a full one
    run_jobs(async_queue)
    update = _decoded(await client.post(f"{API}/strava/sync", headers=headers), JOB, 202)
    assert (update["full"], update["already_queued"]) == (False, False)

    r = await client.post(f"{API}/strava/sync", params={"full": "true"}, headers=headers)
    job = _decoded(r, JOB, 202)
    assert job["job_id"] == update["job_id"]
    assert (job["full"], job["already_queued"]) == (False, True)
    state = _decoded(await client.get(f"{API}/jobs/{job['job_id']}", headers=headers), JOB_STATUS)
    assert (state["status"], state["full"]) == ("queued", False)
    run_jobs(async_queue)
    state = _decoded(await client.get(f"{API}/jobs/{job['job_id']}", headers=headers), JOB_STATUS)
    assert (state["status"], state["full"]) == ("finished", False)

    r = await client.post(f"{API}/strava/sync", params={"full": "true"}, headers=headers)
    again = _decoded(r, JOB, 202)
    assert again["job_id"] != job["job_id"]
    assert (again["full"], again["already_queued"]) == (True, False)


async def test_the_servers_feature_switches(client, account):
    """Since its 0.4.0 (docs: ios-app.md): read on each refresh, as defaults for its FeatureFlag
    switches, which Settings > Developer can still override."""
    tokens = await _log_in(client)
    r = await client.get(f"{API}/client-config", headers=_bearer(tokens))
    config = _decoded(r, CLIENT_CONFIG)
    # The app's own defaults, so nothing changes until a superuser turns one off.
    assert config["features"] == {
        "health_sync": True,
        "background_refresh": True,
        "notification_actions": True,
        "verbose_logging": False,
    }
    assert config["web_app"] is True  # its "Open on the server" links reach a web app


async def test_an_expired_login_is_refreshed(client, account):
    """APIClient: a 401 refreshes once, saves both new tokens, and retries."""
    tokens = await _log_in(client)
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    fresh = _decoded(r, TOKENS)
    (device,) = (await client.get(f"{API}/devices", headers=_bearer(fresh))).json()
    assert device["current"] is True  # still this phone's login

    # A refused refresh token is a 401, which logs the app out.
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": "not-a-token"})
    assert r.status_code == 401
    r = await client.get(f"{API}/users/me", headers={"Authorization": "Bearer not-a-token"})
    assert r.status_code == 401


async def test_a_wrong_password_and_a_bad_request(client, account):
    body = _device_body()
    body["password"] = "wrong-password"
    r = await client.post(f"{API}/auth/device-login", json=body)
    assert _decoded(r, ERROR, 401)["detail"]
    body = _device_body(platform="android")
    r = await client.post(f"{API}/auth/device-login", json=body)
    assert _decoded(r, VALIDATION_ERROR, 422)["detail"][0]["msg"]


async def test_a_login_retried_after_a_lost_answer(client, account, queue):
    """With the install's own id (`client_id`, sent since its 0.7.0), a login sent again after
    its answer was lost gets the same device, not a second one."""
    install = INSTALL
    first = await _log_in(client, client_id=install)
    again = await _log_in(client, client_id=install, push_token=NEW_TOKEN)
    assert again["device_id"] == first["device_id"]
    (device,) = _decoded(await client.get(f"{API}/devices", headers=_bearer(again)), [DEVICE])
    assert device["id"] == first["device_id"] and device["has_push_token"] is True
    # The same device body through a QR code's pairing: that install's device again.
    with sync_session() as s:
        epoch = s.get(User, account).session_epoch
    made = pairing.create(queue.connection, account, epoch, "https://terminator.example.com/")
    code = parse_qs(urlparse(made.link).query)["code"][0]
    body = {"code": code, "device": _device_body(client_id=install)["device"]}
    paired = _decoded(await client.post(f"{API}/auth/device-pair", json=body), DEVICE_TOKENS, 201)
    assert paired["device_id"] == first["device_id"]
    # Its answer lost too: the same code, from the same install, logs it in again.
    again = _decoded(await client.post(f"{API}/auth/device-pair", json=body), DEVICE_TOKENS, 201)
    assert again["device_id"] == first["device_id"]


async def test_logging_in_with_a_qr_code(client, account, queue):
    """The app (since its 0.3.0) reads the QR code's link (accounts.md, "Logging in with a QR
    code"), refuses a `v` it doesn't know, and sends the code as the link has it with the same
    device as `/auth/device-login` (DevicePairRequest); the answer is the same."""
    with sync_session() as s:
        epoch = s.get(User, account).session_epoch
    made = pairing.create(queue.connection, account, epoch, "https://terminator.example.com/")
    link = urlparse(made.link)
    assert (link.scheme, link.netloc) == ("terminator", "pair")
    query = {k: v[0] for k, v in parse_qs(link.query).items()}
    assert query["v"] == "1" and query["server"] == "https://terminator.example.com"

    device = _device_body()["device"]
    r = await client.post(f"{API}/auth/device-pair", json={"code": query["code"], "device": device})
    tokens = _decoded(r, DEVICE_TOKENS, 201)
    me = _decoded(await client.get(f"{API}/users/me", headers=_bearer(tokens)), USER)
    assert me["email"] == EMAIL
    (phone,) = _decoded(await client.get(f"{API}/devices", headers=_bearer(tokens)), [DEVICE])
    assert (phone["id"], phone["current"], phone["push_sandbox"]) == (
        tokens["device_id"],
        True,
        True,
    )
    assert _payload_version(tokens) == APP_PAYLOAD_VERSION
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    _decoded(r, TOKENS)

    # Used once: on another phone (another install's id), refused, shown as the app shows any
    # refusal, from `detail`. (The same install may send it again for a while: a retry.)
    other = {**device, "client_id": IPAD}
    r = await client.post(f"{API}/auth/device-pair", json={"code": query["code"], "device": other})
    assert "show a new one on Settings" in _decoded(r, ERROR, 401)["detail"]


async def test_activities_and_renaming(client, account, fake):
    user_id = account
    garmin = _add(
        user_id,
        3,
        START,
        name="Morning Run",
        moving_time_s=1500,
        elapsed_time_s=1600,
        total_elevation_gain_m=42.5,
        average_heartrate=151.2,
        gear_id="g1",
        device_name="Garmin Forerunner 265",
    )
    workout = _add(user_id, 2, START - timedelta(hours=1), sport_type="Workout", name="Workout")
    _add(user_id, 1, None, name=None, sport_type=None, distance_m=None)  # nearly empty
    headers = _bearer(await _log_in(client))

    # Paged as the app pages (its 0.29.0), newest first: the next page by `next_cursor`.
    page = _decoded(await client.get(f"{API}/activities?limit=2", headers=headers), PAGE)
    assert (page["total"], len(page["items"])) == (3, 2) and page["next_cursor"]
    first = page["items"][0]
    assert first["id"] == str(garmin) and first["strava_id"] == 3
    assert first["attribution"] == "Garmin Forerunner 265"  # Garmin's, wherever it's shown
    assert first["generic_name"] is True and first["gear_id"] == "g1"
    # Strava's primary shoes (the default), its name, no post-run stretch after it.
    assert first["missing"] == ["shoes", "name", "stretch"]
    url = f"{API}/activities?limit=2&cursor={page['next_cursor']}"
    rest = _decoded(await client.get(url, headers=headers), PAGE)
    assert [a["strava_id"] for a in rest["items"]] == [1] and rest["next_cursor"] is None

    # Renamed here only: Strava isn't called.
    r = await client.post(
        f"{API}/activities/{str(garmin).lower()}/rename",
        json={"name": "Tempo", "preset": False, "strava": False},
        headers=headers,
    )
    renamed = _decoded(r, ACTIVITY)
    assert (renamed["local_name"], renamed["name"], renamed["generic_name"]) == (
        "Tempo",
        "Morning Run",
        False,
    )
    assert not [c for c in fake.calls if c[0] == "update_activity"]

    # On Strava too: Strava's answer is stored.
    r = await client.post(
        f"{API}/activities/{garmin}/rename",
        json={"name": "Long Run", "preset": False, "strava": True},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["name"] == "Long Run"
    (update,) = [c[1] for c in fake.calls if c[0] == "update_activity"]
    assert update["id"] == 3 and update["name"] == "Long Run"

    # The app sends names already tidied (its ActivityName, a port of names.tidy), so the name
    # it shows is the one kept: a family emoji and a flag (with a variation selector) included.
    flag = "\U0001f3f4\ufe0f" + "".join(chr(0xE0000 + ord(c)) for c in "gbsct") + "\U000e007f"
    tidied = f"Park run \U0001f468\u200d\U0001f467 {flag}"
    assert names.tidy(tidied) == tidied
    r = await client.post(
        f"{API}/activities/{garmin}/rename",
        json={"name": tidied, "preset": False, "strava": False},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["local_name"] == tidied

    # A workout renamed with one of the presets is linked to it.
    r = await client.post(
        f"{API}/activities/{workout}/rename",
        json={"name": PRESET, "preset": True, "strava": False},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["preset_name"] == PRESET
    # A preset that isn't one is refused, and changes nothing.
    r = await client.post(
        f"{API}/activities/{workout}/rename",
        json={"name": "Not a preset", "preset": True, "strava": False},
        headers=headers,
    )
    assert _decoded(r, ERROR, 422)["detail"]
    assert _activity(workout).preset_name == PRESET


def _edit_body(**edit: Any) -> dict:
    """ActivityEdit as the app encodes it: fields left nil aren't sent, and `remove_gear` only
    when true (never false)."""
    body = {k: v for k, v in edit.items() if v is not None and k != "remove_gear"}
    if edit.get("remove_gear"):
        body["remove_gear"] = True
    return body


async def test_activities_filtered_and_their_totals(client, account):
    """The app's 0.21.0 (terminator-iOS#38) filters its cached activities by sport type
    (`unknown`: none), gear (`none`: none) and a date range, and asks `GET /activities/totals`
    for the same filter, online only: `period`, `by_sport=true` when split by sport, then
    `sport_type` and `gear_id` each repeated and sorted, and `after` with its offset."""
    headers = _bearer(await _log_in(client))
    day = datetime(2026, 12, 6, 12, tzinfo=NOW.tzinfo)  # a Sunday
    run = {"gear_id": "g1", "moving_time_s": 1800, "total_elevation_gain_m": 42.0}
    _add(account, 1, day, name="Long run", device_name="Garmin Forerunner 265", **run)
    _add(account, 2, day - timedelta(days=1), sport_type=None, name="Something", distance_m=0.0)
    _add(account, 3, day - timedelta(days=3), sport_type="Workout", name=PRESET)
    _add(account, 4, day - timedelta(days=70), name="Old run", gear_id="g1")

    # All of them, per year: one bucket, oldest first, the Garmin device named.
    totals_url = f"{API}/activities/totals"
    r = await client.get(totals_url, params={"period": "year"}, headers=headers)
    totals = _decoded(r, TOTALS)
    assert [(b["start"], b["count"]) for b in totals["buckets"]] == [("2026-01-01", 4)]
    assert totals["garmin_devices"] == ["Garmin Forerunner 265"]

    # The filter: runs and no sport, on g1 or no gear, since 10 November (the start of a day on
    # the phone, with its offset), per week by sport.
    query = [
        ("period", "week"),
        ("by_sport", "true"),
        ("sport_type", "Run"),
        ("sport_type", "unknown"),
        ("gear_id", "g1"),
        ("gear_id", "none"),
        ("after", "2026-11-10T08:00:00Z"),
    ]
    totals = _decoded(await client.get(totals_url, params=query, headers=headers), TOTALS)
    assert totals["week_start"] == "monday"
    assert [(b["start"], b["sport_type"], b["count"]) for b in totals["buckets"]] == [
        ("2026-11-30", "Run", 1),
        ("2026-11-30", "unknown", 1),
    ]
    assert (totals["total"]["count"], totals["total"]["moving_time_s"]) == (2, 1800)
    # Weeks follow the user's preference (Settings > Preferences): the Sunday starts its own.
    r = await client.patch(
        f"{API}/users/me/preferences", json={"week_start": "sunday"}, headers=headers
    )
    _decoded(r, USER)
    totals = _decoded(await client.get(totals_url, params=query, headers=headers), TOTALS)
    assert totals["week_start"] == "sunday"
    assert [(b["start"], b["sport_type"]) for b in totals["buckets"]] == [
        ("2026-11-29", "unknown"),
        ("2026-12-06", "Run"),
    ]

    # Nothing matches: no buckets, zero sums, no devices.
    query = [("period", "month"), ("sport_type", "Yoga")]
    totals = _decoded(await client.get(totals_url, params=query, headers=headers), TOTALS)
    assert (totals["buckets"], totals["total"]["count"], totals["garmin_devices"]) == ([], 0, [])


async def test_records_and_runs_without_details(client, account):
    """The app's 0.33.0 (terminator-iOS#61) shows records: `GET /activities/records` for all
    time, or a year as `after=YYYY-01-01&before=YYYY+1-01-01` without an offset (read in the
    account's time zone), offering the answer's `years`; and lists the runs without full details,
    whose best efforts may be missing, as `GET /activities?limit=50&details=false`, each running
    sport type and the same period's `after` and `before` (so the list matches the count), with
    `cursor` for the next page."""
    headers = _bearer(await _log_in(client))
    detailed = {"details_fetched_at": NOW, "details_version": strava.DETAILS_VERSION}
    tempo = _add(
        account,
        1,
        datetime(2026, 11, 2, 7, tzinfo=NOW.tzinfo),
        name="Tempo",
        device_name="Garmin Forerunner 265",
        **detailed,
    )
    # Last year's, on New Year's Eve in the evening: still last year.
    old = _add(account, 2, datetime(2025, 12, 31, 20, tzinfo=NOW.tzinfo), name=None, **detailed)
    with sync_session() as s:
        for activity_id, name, metres, seconds, rank in (
            (tempo, "5K", 5000.0, 1450, 1),
            (tempo, "1K", 1000.0, 270, None),
            (old, "5K", 5000.0, 1500, None),
        ):
            s.add(
                StravaBestEffort(
                    activity_id=activity_id,
                    name=name,
                    distance_m=metres,
                    elapsed_time_s=seconds,
                    moving_time_s=seconds,
                    pr_rank=rank,
                )
            )
        s.commit()
    # Runs of each kind without full details (two this year, one last), and a ride (not a run)
    # without them either.
    _add(account, 3, datetime(2026, 12, 1, 7, tzinfo=NOW.tzinfo), sport_type="TrailRun")
    _add(account, 4, datetime(2026, 10, 1, 7, tzinfo=NOW.tzinfo), sport_type="VirtualRun")
    _add(account, 5, datetime(2026, 9, 1, 7, tzinfo=NOW.tzinfo), sport_type="Ride")
    _add(account, 6, datetime(2025, 6, 1, 7, tzinfo=NOW.tzinfo))

    url = f"{API}/activities/records"
    records = _decoded(await client.get(url, headers=headers), RECORDS)
    assert [
        (d["name"], [e["elapsed_time_s"] for e in d["efforts"]]) for d in records["distances"]
    ] == [
        ("1K", [270]),
        ("5K", [1450, 1500]),
    ]
    best = records["distances"][1]["efforts"][0]
    assert (best["activity_id"], best["activity_name"], best["pr_rank"]) == (str(tempo), "Tempo", 1)
    assert best["attribution"] == "Garmin Forerunner 265"
    assert records["distances"][1]["efforts"][1]["activity_name"] is None  # untitled
    assert records["garmin_devices"] == ["Garmin Forerunner 265"]
    assert records["runs_without_details"] == 3
    assert records["years"] == [2026, 2025]  # the periods the app offers, after all time

    year = [("after", "2025-01-01"), ("before", "2026-01-01")]
    records = _decoded(await client.get(url, params=year, headers=headers), RECORDS)
    assert [
        (d["name"], [e["activity_id"] for e in d["efforts"]]) for d in records["distances"]
    ] == [("5K", [str(old)])]
    assert (records["garmin_devices"], records["runs_without_details"]) == ([], 1)

    # The runs without details, a page at a time (50 in the app; 1 here, to page): all time, and
    # each year, matching the records' count for the same period.
    running = [("sport_type", t) for t in ("Run", "TrailRun", "VirtualRun")]
    for period, listed in (
        ([], [3, 4, 6]),
        ([("after", "2026-01-01"), ("before", "2027-01-01")], [3, 4]),
        (year, [6]),
    ):
        counted = _decoded(await client.get(url, params=period, headers=headers), RECORDS)
        query = [("limit", "1"), ("details", "false"), *running, *period]
        page = _decoded(await client.get(f"{API}/activities", params=query, headers=headers), PAGE)
        assert page["total"] == counted["runs_without_details"] == len(listed)
        seen = [a["strava_id"] for a in page["items"]]
        for _ in range(len(listed)):  # a page each, so a cursor that never ends fails
            if not page["next_cursor"]:
                break
            next_page = [*query, ("cursor", page["next_cursor"])]
            r = await client.get(f"{API}/activities", params=next_page, headers=headers)
            page = _decoded(r, PAGE)
            seen += [a["strava_id"] for a in page["items"]]
        assert seen == listed and page["next_cursor"] is None, period


async def test_editing_an_activity_and_its_gear(client, account, fake):
    """The app (since its 0.3.0) edits activities on Strava (PATCH /activities/{id}), picking
    gear from GET /gear."""
    fake.activities = [  # Strava always sends both flags
        make_activity(3, name="Morning Run", sport_type="Run", gear_id="g1")
        | {"commute": False, "trainer": False}
    ]
    activity_id = _add(account, 3, START, name="Morning Run", gear_id="g1")
    headers = _bearer(await _log_in(client))

    gear = _decoded(await client.get(f"{API}/gear", headers=headers), [GEAR])
    assert {(g["strava_id"], g["kind"], g["name"], g["default"]) for g in gear} == {
        ("g1", "shoe", "Pegasus 41", True),
        ("g2", "shoe", "Vaporfly 3", False),
    }
    assert all(g["active"] for g in gear)

    url = f"{API}/activities/{str(activity_id).lower()}"
    body = _edit_body(
        sport_type="TrailRun", gear_id="g2", description="Felt good", commute=True, trainer=False
    )
    edited = _decoded(await client.patch(url, json=body, headers=headers), ACTIVITY)
    assert (edited["sport_type"], edited["gear_id"], edited["commute"], edited["trainer"]) == (
        "TrailRun",
        "g2",
        True,
        False,
    )
    assert edited["description"].startswith("Felt good")  # with the server's edit note after
    (sent,) = [c[1] for c in fake.calls if c[0] == "update_activity"]
    assert sent["sport_type"] == "TrailRun" and sent["gear_id"] == "g2"

    # An unknown sport type: 422, nothing sent.
    r = await client.patch(url, json=_edit_body(sport_type="Quidditch"), headers=headers)
    assert _decoded(r, ERROR, 422)["detail"]

    # Taking the gear off: 403 until the user allows it (Settings), then done.
    r = await client.patch(url, json=_edit_body(remove_gear=True), headers=headers)
    assert "Allow it in Settings" in _decoded(r, ERROR, 403)["detail"]
    assert _activity(activity_id).gear_id == "g2"
    with sync_session() as s:
        user = s.get(User, account)
        user.allow_gear_removal = True
        s.add(user)
        s.commit()
    r = await client.patch(url, json=_edit_body(remove_gear=True), headers=headers)
    assert _decoded(r, ACTIVITY)["gear_id"] is None
    assert len([c for c in fake.calls if c[0] == "update_activity"]) == 2


async def test_the_profile_tabs_gear(client, account, fake, queue):
    """The app's Profile tab (its 0.7.0, terminator-iOS#9) changes the user's own settings for
    an item of gear, one field at a time, with an explicit null to follow Strava again
    (GearUpdateBody), and asks for one to be fetched from Strava again."""
    _add(account, 3, START, name="Morning Run", gear_id="g1", distance_m=10000.0)
    headers = _bearer(await _log_in(client))
    url = f"{API}/gear/g2"

    async def change(body: dict) -> dict:
        return _decoded(await client.patch(url, json=body, headers=headers), GEAR)

    async def gear_by_id() -> dict[str, dict]:
        listed = _decoded(await client.get(f"{API}/gear", headers=headers), [GEAR])
        return {g["strava_id"]: g for g in listed}

    retired = await change({"is_active": False})
    assert (retired["is_active"], retired["active"]) == (False, False)
    back = await change({"is_active": None})  # follows Strava again
    assert (back["is_active"], back["active"]) == (None, True)
    assert (await change({"is_running": False}))["running"] is False
    assert (await change({"is_running": None}))["running"] is True  # shoes are
    assert (await change({"local_default": True}))["default"] is True
    gear = await gear_by_id()
    assert (gear["g1"]["default"], gear["g2"]["default"]) == (False, True)
    assert (gear["g1"]["activity_count"], gear["g1"]["activity_distance_m"]) == (1, 10000.0)
    assert (await change({"local_default": False}))["default"] is False
    r = await client.patch(f"{API}/gear/g999", json={"is_active": False}, headers=headers)
    assert _decoded(r, ERROR, 404)["detail"]

    # Fetched again (the job runs at once here): Strava's name and total.
    fake.gear = {"g2": make_gear("g2", name="Vaporfly 3 (old)", distance=420000.0)}
    r = await client.post(f"{API}/gear/g2/refresh", headers=headers)
    assert _decoded(r, GEAR_REFRESH, 202)["queued"] == 1
    gear = await gear_by_id()
    assert (gear["g2"]["name"], gear["g2"]["distance_m"]) == ("Vaporfly 3 (old)", 420000.0)
    r = await client.post(f"{API}/gear/g999/refresh", headers=headers)
    assert _decoded(r, ERROR, 404)["detail"]


async def test_getting_an_activitys_full_details(client, account, fake, queue):
    """The app's "Get its full details from Strava" on an activity without them (its 0.23.0,
    terminator-iOS#43): `fetch-details` answers with the activity; on a 429 (Strava's limit
    used up) the app queues a `details-job` instead. Since its 0.24.0 (terminator-iOS#44) it
    reads laps, splits and best efforts from `raw`, reads one's own `GET` for them when its
    cache lacks them, and offers "Get them again"."""
    run = _add(account, 3, START, name="Morning Run")
    headers = _bearer(await _log_in(client))
    listed = _decoded(await client.get(f"{API}/activities", headers=headers), PAGE)
    assert listed["items"][0]["details_fetched_at"] is None  # so the app offers the button

    # Strava's laps, splits and best efforts, which the app reads from `raw` (its 0.24.0).
    breakdown = {
        "laps": [{"name": "Lap 1", "lap_index": 1, "distance": 1000.0, "moving_time": 300}],
        "splits_metric": [{"split": 1, "distance": 1000.0, "elevation_difference": 2.5}],
        "splits_standard": [{"split": 1, "distance": 1609.3, "moving_time": 480}],
        "best_efforts": [{"name": "1k", "distance": 1000, "elapsed_time": 290, "pr_rank": 1}],
    }
    fake.detail_extra = {"calories": 640.0, "average_temp": 14.0, **breakdown}
    r = await client.post(f"{API}/activities/{run}/fetch-details", headers=headers)
    fetched = _decoded(r, ACTIVITY)
    assert fetched["id"] == str(run) and fetched["details_fetched_at"] is not None
    assert (fetched["calories_kcal"], fetched["average_temp_c"]) == (640.0, 14.0)
    assert {k: fetched["raw"][k] for k in breakdown} == breakdown

    # Opening one whose cache lacks them (it came with a sync): its own GET, with `raw`.
    shown = _decoded(await client.get(f"{API}/activities/{run}", headers=headers), ACTIVITY)
    assert {k: shown["raw"][k] for k in breakdown} == breakdown
    r = await client.get(f"{API}/activities/{uuid.uuid4()}", headers=headers)
    assert _decoded(r, ERROR, 404)["detail"]

    # "Get them again from Strava" (its 0.24.0): the same call on one that has them.
    fake.detail_extra = {"calories": 655.0, **breakdown}
    again = _decoded(
        await client.post(f"{API}/activities/{run}/fetch-details", headers=headers), ACTIVITY
    )
    assert again["calories_kcal"] == 655.0

    def limited(activity_id: int, include_all_efforts: bool = False) -> None:
        raise exc.RateLimitExceeded("Rate limit exceeded")

    fake.get_activity = limited  # type: ignore[method-assign]
    r = await client.post(f"{API}/activities/{run}/fetch-details", headers=headers)
    assert _decoded(r, ERROR, 429)["detail"]
    r = await client.post(f"{API}/activities/{run}/details-job", headers=headers)
    assert _decoded(r, JOB, 202)["job_id"]
    r = await client.post(f"{API}/activities/{uuid.uuid4()}/fetch-details", headers=headers)
    assert _decoded(r, ERROR, 404)["detail"]


async def test_renaming_on_strava_without_write_permission_is_refused(client, account, fake):
    with sync_session() as s:
        linked = s.exec(select(StravaAccount)).one()
        linked.scope = "read,activity:read_all"
        s.add(linked)
        s.commit()
    activity_id = _add(account, 3, START, name="Morning Run")
    headers = _bearer(await _log_in(client))
    r = await client.post(
        f"{API}/activities/{activity_id}/rename",
        json={"name": "Tempo", "preset": False, "strava": True},
        headers=headers,
    )
    assert _decoded(r, ERROR, 403)["detail"]  # permanent: the app drops the queued change
    assert _activity(activity_id).name == "Morning Run"
    # Editing likewise (the app's 0.3.0).
    r = await client.patch(
        f"{API}/activities/{activity_id}", json=_edit_body(commute=True), headers=headers
    )
    assert _decoded(r, ERROR, 403)["detail"]
    assert _activity(activity_id).commute is None


async def test_apple_health_upload_and_screens(client, account):
    headers = _bearer(await _log_in(client))
    # HealthUpload as HealthSyncService builds it: stored units, dates as `.iso8601` (no
    # fraction, Z), days as yyyy-MM-dd, running steps 0 on a day without a run.
    upload = {
        "daily": [
            {"date": "2026-12-06", "type": "steps", "unit": "count", "value": 9000.0},
            {"date": "2026-12-06", "type": "running_steps", "unit": "count", "value": 0.0},
            {"date": "2026-12-07", "type": "steps", "unit": "count", "value": 12000.0},
            {"date": "2026-12-07", "type": "running_steps", "unit": "count", "value": 5000.0},
            {"date": "2026-12-07", "type": "walking_running_distance", "unit": "m", "value": 8e3},
            {"date": "2026-12-07", "type": "flights_climbed", "unit": "count", "value": 4.0},
            {"date": "2026-12-07", "type": "active_energy", "unit": "kcal", "value": 612.5},
        ],
        "deleted": [],
        "samples": [
            {
                "date": "2026-12-07T07:30:00Z",
                "id": "7E1C0B8A-0000-4000-8000-000000000001",
                "source_name": "Withings",
                "type": "weight",
                "unit": "kg",
                "value": 81.5,
            },
            {
                "date": "2026-12-07T07:30:00Z",
                "id": "7E1C0B8A-0000-4000-8000-000000000002",
                "source_name": "Withings",
                "type": "body_fat",
                "unit": "fraction",  # HealthKit's percent unit gives 0 to 1
                "value": 0.182,
            },
            {
                "date": "2026-12-07T07:30:00Z",
                "id": "7E1C0B8A-0000-4000-8000-000000000003",
                "type": "bmi",
                "unit": "count",
                "value": 24.1,
            },
            {
                "date": "2026-12-01T07:30:00Z",
                "id": "7E1C0B8A-0000-4000-8000-000000000004",
                "type": "waist",
                "unit": "m",
                "value": 0.84,
            },
        ],
    }
    result = _decoded(
        await client.post(f"{API}/apple-health/samples", json=upload, headers=headers),
        UPLOAD_RESULT,
    )
    assert (result["stored"], result["refused"], result["daily"]["stored"]) == (4, [], 7)

    # Sent again (a retry after the answer was lost): nothing new.
    again = (await client.post(f"{API}/apple-health/samples", json=upload, headers=headers)).json()
    assert (again["unchanged"], again["daily"]["unchanged"]) == (4, 7)

    # Deleted in Health, and a sample the server can't take, refused alone.
    upload = {
        "daily": [],
        "deleted": ["7E1C0B8A-0000-4000-8000-000000000004"],
        "samples": [{"date": "2026-12-07T08:00:00Z", "type": "weight", "unit": "kg", "value": -1}],
    }
    result = _decoded(
        await client.post(f"{API}/apple-health/samples", json=upload, headers=headers),
        UPLOAD_RESULT,
    )
    assert result["deleted"] == 1 and [r["index"] for r in result["refused"]] == [0]

    # The Health screen.
    rows = _decoded(
        await client.get(f"{API}/apple-health/measurements?limit=100", headers=headers),
        [MEASUREMENT],
    )
    by_kind = {m["kind"]: m for m in rows}
    assert set(by_kind) == {"weight", "body_fat", "bmi"}
    assert (by_kind["body_fat"]["value"], by_kind["body_fat"]["unit"]) == (0.182, "fraction")
    assert by_kind["weight"]["sample_id"] == "7E1C0B8A-0000-4000-8000-000000000001"
    assert by_kind["weight"]["source"] == "health"
    days = _decoded(
        await client.get(f"{API}/apple-health/daily?limit=30", headers=headers), [DAY_TOTALS]
    )
    assert [d["day"] for d in days] == ["2026-12-07", "2026-12-06"]
    # Its 0.29.0 pages both (5000 at a time; 1 here, so it takes every page).
    paged = await _measurements(client, headers, "limit=1")
    assert len(rows) > 1 and sorted(m["id"] for m in paged) == sorted(m["id"] for m in rows)
    weights = await _measurements(client, headers, "kind=weight&limit=1")
    assert {m["kind"] for m in weights} == {"weight"}
    assert len(weights) == sum(m["kind"] == "weight" for m in rows)
    assert [d["day"] for d in await _daily_totals(client, headers, 1)] == [
        "2026-12-07",
        "2026-12-06",
    ]
    assert (days[0]["steps"], days[0]["running_steps"], days[0]["walking_steps"]) == (
        12000,
        5000,
        7000,
    )
    assert days[1]["walking_steps"] == 9000  # 0 running steps sent, so walking is worked out

    # Its 0.27.0: each kind's keep_within, for colouring a change by a keep goal.
    kinds = _decoded(
        await client.get(f"{API}/apple-health/kinds", headers=headers), [MEASUREMENT_KIND]
    )
    assert {k["kind"] for k in kinds} >= {"weight", "waist", "body_fat"}

    # One added by hand (its 0.46.0), in the user's units, with its local id as its `client_id`:
    # sent again after a lost answer, the same one comes back. Then deleting.
    body = {
        "kind": "weight",
        "measured_at": "2026-12-07T19:00:00Z",
        "unit": "lb",
        "value": 180,
        "client_id": "1E2D3C4B-5A69-4788-96A5-B4C3D2E1F001",
    }
    url = f"{API}/apple-health/measurements"
    added = _decoded(await client.post(url, json=body, headers=headers), MEASUREMENT, 201)
    again = _decoded(await client.post(url, json=body, headers=headers), MEASUREMENT)
    assert again == added and added["client_id"] == body["client_id"]
    assert (added["unit"], added["source"]) == ("kg", "manual")
    assert added["value"] == pytest.approx(180 * 0.45359237)
    r = await client.delete(
        f"{API}/apple-health/measurements/{added['id'].lower()}", headers=headers
    )
    assert r.status_code == 204
    r = await client.delete(f"{API}/apple-health/daily/2026-12-06", headers=headers)
    assert r.status_code == 204
    days = (await client.get(f"{API}/apple-health/daily?limit=30", headers=headers)).json()
    assert [d["day"] for d in days] == ["2026-12-07"]


async def test_an_upload_of_the_apps_largest_batch(client, account):
    """HealthUploadBatcher splits at 1000 of each: the server takes exactly that, no more."""
    headers = _bearer(await _log_in(client))
    samples = [
        {
            "date": "2026-12-07T07:30:00Z",
            "id": f"S-{i}",
            "type": "weight",
            "unit": "kg",
            "value": 80,
        }
        for i in range(1001)
    ]
    r = await client.post(
        f"{API}/apple-health/samples",
        json={"daily": [], "deleted": [], "samples": samples[:1000]},
        headers=headers,
    )
    assert _decoded(r, UPLOAD_RESULT)["stored"] == 1000
    r = await client.post(
        f"{API}/apple-health/samples",
        json={"daily": [], "deleted": [], "samples": samples},
        headers=headers,
    )
    assert r.status_code == 422


def _injury_fields(**fields: Any) -> dict:
    """InjuryFields as the app encodes it: every field, with explicit nulls (a null clears a
    field in PATCH), and its local id as `client_id` when adding (#60)."""
    return {
        "name": "Sprained ankle",
        "body_part": None,
        "side": None,
        "started_on": "2026-12-01",
        "ended_on": None,
        "note": None,
        **fields,
    }


async def test_injuries_and_check_ins_added_offline(client, account, clock):
    """The app's 0.7.0 adds injuries and check-ins offline and sends them from its outbox, each
    with its local id as `client_id`: sent again after a lost answer, the first comes back
    (200), never a second copy."""
    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    headers = _bearer(await _log_in(client))
    local_id = "6B1F0C9E-2D7A-4E5B-8C3D-9A0B1C2D3E4F"
    body = _injury_fields(body_part="Ankle", side="left", client_id=local_id)
    first = _decoded(await client.post(f"{API}/injuries", json=body, headers=headers), INJURY, 201)
    again = _decoded(await client.post(f"{API}/injuries", json=body, headers=headers), INJURY)
    assert again["id"] == first["id"]
    injury = first["id"]

    check_in = {
        "checked_on": "2026-12-08",
        "pain": 4,
        "feeling": "better",
    }  # the empty note left out
    url = f"{API}/injuries/{injury}/check-ins"
    sent = {**check_in, "client_id": "0D1C2B3A-4F5E-6D7C-8B9A-0F1E2D3C4B5A"}
    added = _decoded(await client.post(url, json=sent, headers=headers), CHECK_IN, 201)
    assert (
        _decoded(await client.post(url, json=sent, headers=headers), CHECK_IN)["id"] == added["id"]
    )

    # Changed whole, with explicit nulls: `ended_on` set ends it, the side cleared.
    r = await client.patch(
        f"{API}/injuries/{injury}",
        json=_injury_fields(body_part="Ankle", ended_on="2026-12-09"),
        headers=headers,
    )
    changed = _decoded(r, INJURY)
    assert (changed["side"], changed["ended_on"]) == (None, "2026-12-09")
    (listed,) = _decoded(await client.get(f"{API}/injuries", headers=headers), [INJURY])
    assert listed["last_check_in"]["id"] == added["id"]
    one = _decoded(await client.get(f"{API}/injuries/{injury}", headers=headers), INJURY)
    assert [c["id"] for c in one["check_ins"]] == [added["id"]]

    assert (await client.delete(f"{url}/{added['id']}", headers=headers)).status_code == 204
    assert (await client.delete(f"{API}/injuries/{injury}", headers=headers)).status_code == 204
    assert _decoded(await client.get(f"{API}/injuries", headers=headers), [INJURY]) == []


async def test_an_injurys_course(client, account):
    """The app's 0.20.0 shows an injury's course (`GET /injuries/{id}/course`), online only:
    each day's check-ins beside that day's activities, newest first, narrowed to sport types
    (`unknown`: none) and name presets, each repeated in the query, sorted."""
    headers = _bearer(await _log_in(client))
    body = _injury_fields(ended_on="2026-12-05")
    injury = _decoded(await client.post(f"{API}/injuries", json=body, headers=headers), INJURY, 201)
    url = f"{API}/injuries/{injury['id']}"
    for on, pain in (("2026-12-02", 5), ("2026-12-04", 2)):
        check_in = {"checked_on": on, "pain": pain}
        r = await client.post(f"{url}/check-ins", json=check_in, headers=headers)
        _decoded(r, CHECK_IN, 201)
    noon = datetime(2026, 12, 2, 12, tzinfo=NOW.tzinfo)
    run = _add(account, 1, noon, name="Easy run", device_name="Garmin Forerunner 265")
    workout = _add(account, 2, noon + timedelta(days=1), sport_type="Workout", name=PRESET)
    unknown = _add(account, 3, noon + timedelta(days=2), sport_type=None, name="Something")
    _add(account, 4, noon + timedelta(days=10), name="After it ended")

    days = _decoded(await client.get(f"{url}/course", headers=headers), [COURSE_DAY])
    assert [(d["date"], len(d["check_ins"]), [a["id"] for a in d["activities"]]) for d in days] == [
        ("2026-12-04", 1, [str(unknown)]),
        ("2026-12-03", 0, [str(workout)]),
        ("2026-12-02", 1, [str(run)]),
    ]
    assert days[2]["activities"][0]["attribution"] == "Garmin Forerunner 265"

    # CourseFilter's query: `sport_type` then `preset`, each sorted. Check-ins are always there.
    query = [("sport_type", "Run"), ("sport_type", "unknown")]
    days = _decoded(await client.get(f"{url}/course", params=query, headers=headers), [COURSE_DAY])
    assert [a["id"] for d in days for a in d["activities"]] == [str(unknown), str(run)]
    assert sum(len(d["check_ins"]) for d in days) == 2
    r = await client.get(f"{url}/course", params=[("preset", PRESET)], headers=headers)
    days = _decoded(r, [COURSE_DAY])
    assert [a["id"] for d in days for a in d["activities"]] == [str(workout)]

    # One that isn't there (deleted on the web, say): 404, with a detail the app shows.
    r = await client.get(f"{API}/injuries/{uuid.uuid4()}/course", headers=headers)
    assert _decoded(r, ERROR, 404)["detail"]


# What the app sends of an exercise: every field, explicit nulls and empty lists for the rest.
EXERCISE_TEXTS = (
    *("sanskrit", "category", "level", "equipment", "mechanic", "force"),
    *("description", "breath", "gaze", "hold_s"),
)
EXERCISE_LISTS = ("alt_names", "muscles", "secondary_muscles", "cues", "modifications", "avoid_if")
# The page sizes it asks for.
EXERCISE_PAGE, WORKOUT_PAGE = 500, 100
CURL = str(item_id(ExerciseKind.exercise, "Barbell_Curl"))


def _new_exercise(name: str, client_id: str, kind: str = "exercise", **fields: Any) -> dict:
    """`WithClientID<NewExercise>`."""
    return {
        "name": name,
        **dict.fromkeys(EXERCISE_TEXTS),
        **{field: [] for field in EXERCISE_LISTS},
        **fields,
        "kind": kind,
        "client_id": client_id,
    }


async def _pages(client, headers, path: str, kind: Any, limit: int, **query: str) -> list[dict]:
    """Every page by `next_cursor`, with the same filters, until it's null (its 0.49.0)."""
    items: list[dict] = []
    cursor: dict[str, str] = {}
    asked: list[Any] = []
    while True:
        _not_again(asked, cursor)
        params = {"limit": limit, **cursor, **query}
        r = await client.get(f"{API}/{path}", params=params, headers=headers)
        page = _decoded(r, kind)
        items += page["items"]
        if page["next_cursor"] is None:
            break
        cursor = {"cursor": page["next_cursor"]}
    assert len({i["id"] for i in items}) == len(items) == page["total"]
    return items


async def _all_exercises(client, headers, source: str | None = None) -> list[dict]:
    query = {"source": source} if source else {}
    return await _pages(client, headers, "exercises", EXERCISES, EXERCISE_PAGE, **query)


async def test_the_exercise_library_and_changes_to_it(client, account):
    """The app's 0.47.0 keeps the library on the phone (after a `reset`, read whole if the
    server's version changed, else only the user's), and adds, changes and deletes exercises from
    its outbox."""
    headers = _bearer(await _log_in(client))
    library = await _all_exercises(client, headers)
    assert {i["source"] for i in library} == {"library"}
    assert len(library) > EXERCISE_PAGE  # more than a page

    # Added offline: sent again after a lost answer, the first comes back.
    url = f"{API}/exercises"
    body = _new_exercise(
        "Sled push",
        "7A1B2C3D-4E5F-4061-8273-8495A6B7C8D9",
        category="strength",
        equipment="other",
        muscles=["quadriceps", "glutes"],
        cues=["Stay low"],
    )
    added = _decoded(await client.post(url, json=body, headers=headers), EXERCISE, 201)
    assert (added["source"], added["client_id"]) == ("own", body["client_id"])
    assert {key: added[key] for key in body} == body
    assert _decoded(await client.post(url, json=body, headers=headers), EXERCISE) == added
    pose = _new_exercise(
        "Wall rest", "8B2C3D4E-5F60-4172-9384-95A6B7C8D9E0", "pose", category="floor", hold_s=60
    )
    pose = _decoded(await client.post(url, json=pose, headers=headers), EXERCISE, 201)

    # Changed: only the fields edited, null for one cleared. A built-in one keeps its id.
    change = {"name": "Heavy sled push", "equipment": None, "cues": []}
    r = await client.patch(f"{url}/{added['id']}", json=change, headers=headers)
    assert _decoded(r, EXERCISE) == {**added, **change}
    curl = _decoded(await client.get(f"{url}/{CURL}", headers=headers), EXERCISE)
    r = await client.patch(f"{url}/{CURL}", json={"name": "My curl"}, headers=headers)
    changed = _decoded(r, EXERCISE)
    assert changed == {**curl, "name": "My curl", "source": "customized"}

    # What a later `reset` reads: the user's own, and those changed.
    own = await _all_exercises(client, headers, "own")
    assert {i["id"] for i in own} == {added["id"], pose["id"]}
    assert await _all_exercises(client, headers, "customized") == [changed]

    # "Undo my changes": deleted, then read as it came. One of their own is gone, and deleting
    # it again (a lost answer) is a 404, which the app takes as done.
    assert (await client.delete(f"{url}/{CURL}", headers=headers)).status_code == 204
    assert _decoded(await client.get(f"{url}/{CURL}", headers=headers), EXERCISE) == curl
    for status in (204, 404):
        r = await client.delete(f"{url}/{added['id']}", headers=headers)
        assert r.status_code == status
    _decoded(await client.get(f"{url}/{added['id']}", headers=headers), ERROR, 404)


async def test_the_exercise_choices_the_app_offers(client, account):
    """The app's lists (`ExerciseWords`), which its form offers and filters by: one the server
    no longer took would be refused after it's queued."""
    headers = _bearer(await _log_in(client))
    offered = {
        "muscles": "abdominals abductors adductors biceps calves chest forearms glutes hamstrings "
        "hip_flexors lats lower_back middle_back neck quadriceps shoulders traps triceps",
        "equipment": "band barbell body_weight cable dumbbell exercise_ball ez_curl_bar "
        "foam_roller kettlebell machine medicine_ball other",
        "levels": "beginner intermediate expert",
        "mechanics": "compound isolation",
        "forces": "push pull static",
    }
    categories = {
        "exercise": "strength stretching plyometrics powerlifting cardio olympic_weightlifting "
        "strongman",
        "pose": "standing floor arm_balance inversion chair breath transition",
    }
    words = (await client.get(f"{API}/labels", headers=headers)).json()["exercises"]
    for key, values in offered.items():
        assert {w["value"] for w in words[key]} >= set(values.split()), key
    for kind in words["kinds"]:
        values = {c["value"] for c in kind["categories"]}
        assert values >= set(categories.pop(kind["kind"]).split()), kind
    assert not categories


async def test_the_most_the_app_lets_through(client, account, clock):
    """What the app checks before queueing (`ExerciseRules`, `WorkoutRules`): a lower limit here
    would refuse what it already shows as saved."""
    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    headers = _bearer(await _log_in(client))
    assert exercises.MAX_PER_USER >= 500  # added and changed together: its `maxPerUser`
    line, lines = "é" * 200, [f"{n:02}" + "x" * 198 for n in range(20)]
    body = _new_exercise(
        "N" * 100,
        "9C3D4E5F-6071-4283-94A5-A6B7C8D9E0F1",
        "pose",
        description="d" * 5000,
        hold_s=3600,
        **dict.fromkeys(("sanskrit", "breath", "gaze"), line),
        **dict.fromkeys(("alt_names", "cues", "modifications", "avoid_if"), lines),
    )
    r = await client.post(f"{API}/exercises", json=body, headers=headers)
    pose = _decoded(r, EXERCISE, 201)
    assert {key: pose[key] for key in body} == body

    most = {"reps": 10_000, "weight_kg": 1000, "duration_s": 86_400}
    entries = [{"exercise_id": pose["id"].upper(), "sets": [most], "note": "n" * 500}] * 100
    entries[0] = {**entries[0], "sets": [most] * 100}
    body = {
        "name": "N" * 100,
        "done_on": "2026-12-09",
        "note": "n" * 2000,
        "entries": entries,
        "client_id": "AD4E5F60-7182-4394-A5B6-B7C8D9E0F102",
    }
    r = await client.post(f"{API}/workouts", json=body, headers=headers)
    workout = _decoded(r, WORKOUT, 201)
    assert [len(e["sets"]) for e in workout["entries"]] == [100] + [1] * 99

    # `RoutineRules` (its 0.49.0).
    assert routines.MAX_PER_USER >= 100
    body = {
        "name": "N" * 100,
        "note": "n" * 2000,
        "entries": [{**entries[1], "sets": [most] * 20}] * 50,
        "client_id": "BF506172-8394-45A6-B7C8-D9E0F1021304",
    }
    r = await client.post(f"{API}/routines", json=body, headers=headers)
    routine = _decoded(r, ROUTINE, 201)
    assert [len(e["sets"]) for e in routine["entries"]] == [20] * 50


async def test_logging_workouts(client, account, clock):
    """The app's 0.48.0 logs workouts from its outbox, on their own or for an activity. Nulls in
    a new one, an entry and a set are left out; ids in bodies are uppercase."""
    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    headers = _bearer(await _log_in(client))
    url = f"{API}/workouts"
    sled = _new_exercise("Sled push", "BE5F6071-8293-44A5-B6C7-C8D9E0F10213")
    r = await client.post(f"{API}/exercises", json=sled, headers=headers)
    sled = _decoded(r, EXERCISE, 201)["id"]
    lifted = _add(account, 1, NOW, sport_type="WeightTraining", name="Lifting")

    # For an activity, and sent again after a lost answer.
    entries = [
        {
            "exercise_id": CURL.upper(),
            "sets": [{"reps": 5, "weight_kg": 61.23496995}, {"reps": 12}],
            "note": "Slow",
        },
        {"exercise_id": sled.upper(), "sets": [{"duration_s": 40, "weight_kg": 80}]},
        {"exercise_id": CURL.upper(), "sets": []},
    ]
    body = {
        "done_on": "2026-12-09",
        "activity_id": str(lifted).upper(),
        "entries": entries,
        "client_id": "CF607182-93A4-45B6-87D8-D9E0F1021324",
    }
    first = _decoded(await client.post(url, json=body, headers=headers), WORKOUT, 201)
    assert _decoded(await client.post(url, json=body, headers=headers), WORKOUT) == first
    assert (first["activity_id"], first["client_id"]) == (str(lifted), body["client_id"])
    assert [(e["exercise_id"], len(e["sets"])) for e in first["entries"]] == [
        (CURL, 2),
        (sled, 1),
        (CURL, 0),
    ]
    assert first["entries"][0]["sets"][0]["weight_kg"] == 61.23496995  # exact, as it was sent

    # Refused for good: the activity has one already, and a day after the account's today. The
    # app keeps the workout, and shows why.
    for refused in (
        {**body, "client_id": "D0718293-A4B5-46C7-98E9-E0F102132435"},
        {"done_on": "2026-12-10", "entries": [], "client_id": "x"},
    ):
        assert _decoded(await client.post(url, json=refused, headers=headers), ERROR, 422)

    # Changed: only what was edited, null for what was cleared, the entries whole.
    one = f"{url}/{first['id']}"
    r = await client.patch(one, json={"name": "Arms", "note": "Good"}, headers=headers)
    changed = _decoded(r, WORKOUT)
    assert (changed["name"], changed["note"]) == ("Arms", "Good")
    assert changed["entries"] == first["entries"]
    edit = {"note": None, "activity_id": None, "done_on": "2026-12-08", "entries": entries[1:2]}
    changed = _decoded(await client.patch(one, json=edit, headers=headers), WORKOUT)
    assert (changed["name"], changed["note"], changed["activity_id"]) == ("Arms", None, None)
    assert changed["done_on"] == "2026-12-08"
    assert [e["exercise_id"] for e in changed["entries"]] == [sled]
    r = await client.patch(one, json={"activity_id": str(lifted).upper()}, headers=headers)
    changed = _decoded(r, WORKOUT)

    # An activity's page: its workout, if any; and a cached one that isn't there any more, by id.
    query = {"limit": 1, "activity_id": str(lifted)}
    found = _decoded(await client.get(url, params=query, headers=headers), WORKOUTS)
    assert (found["total"], found["items"]) == (1, [changed])
    assert _decoded(await client.get(one, headers=headers), WORKOUT) == changed

    # An exercise deleted since: its entry keeps its name, and can be sent back.
    r = await client.delete(f"{API}/exercises/{sled}", headers=headers)
    assert r.status_code == 204
    (entry,) = _decoded(await client.get(one, headers=headers), WORKOUT)["entries"]
    assert (entry["name"], entry["exercise_deleted"]) == ("Sled push", True)
    edit = {"entries": [*entries[1:2], entries[0]]}
    changed = _decoded(await client.patch(one, json=edit, headers=headers), WORKOUT)
    assert [e["exercise_deleted"] for e in changed["entries"]] == [True, False]

    # Deleting it again (a lost answer) is a 404, which the app takes as done.
    for status in (204, 404):
        assert (await client.delete(one, headers=headers)).status_code == status
    _decoded(await client.get(one, headers=headers), ERROR, 404)
    found = _decoded(await client.get(url, params=query, headers=headers), WORKOUTS)
    assert found == {**found, "total": 0, "items": []}


async def test_reading_back_through_workouts(client, account, clock):
    """The latest page, then older ones from the last day read back (`last`), that day again; a
    day with more than a page is read on by `next_cursor` (its 0.49.0), with the same `last`."""
    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    headers = _bearer(await _log_in(client))
    url = f"{API}/workouts"
    for n, day in enumerate((9, 8, 8, 8, 7)):
        body = {
            "done_on": f"2026-12-0{day}",
            "entries": [{"exercise_id": CURL.upper(), "sets": [{"reps": n + 1}]}],
            "client_id": str(uuid.uuid4()).upper(),
        }
        _decoded(await client.post(url, json=body, headers=headers), WORKOUT, 201)

    async def page(limit: int, **query: Any) -> dict:
        r = await client.get(url, params={"limit": limit, **query}, headers=headers)
        return _decoded(r, WORKOUTS)

    whole = await page(WORKOUT_PAGE)
    everything = whole["items"]
    assert [w["done_on"][-1] for w in everything] == list("98887")
    assert whole["next_cursor"] is None  # so there are no older ones to read
    latest = await page(2)
    assert (latest["total"], latest["items"]) == (5, everything[:2]) and latest["next_cursor"]
    older = await page(2, last="2026-12-08")
    assert (older["total"], older["items"]) == (4, everything[1:3])
    more = await page(2, cursor=older["next_cursor"], last="2026-12-08")
    assert (more["total"], more["items"]) == (4, everything[3:5])  # reaches the 7th
    assert more["next_cursor"] is None

    # The day it is for an account without a time zone: the server's, from Home without a `tz`.
    home = _decoded(await client.get(f"{API}/home", headers=headers), HOME)
    assert home["timezone"] == str(get_settings().timezone)


async def test_routines(client, account, clock):
    """The app's 0.49.0 keeps them all on the phone, and adds, changes and deletes the user's own
    from its outbox; one is saved from a workout, and a workout logged from one, by id only when
    an exercise in it has been deleted (the server takes that one only as part of the other)."""
    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    headers = _bearer(await _log_in(client))
    url = f"{API}/routines"
    built_in = _decoded(await client.get(url, headers=headers), ROUTINES)["items"]
    assert built_in and {r["source"] for r in built_in} == {"library"}
    sled = _new_exercise("Sled push", "C0617283-94A5-46B7-88D9-E0F102132435")
    r = await client.post(f"{API}/exercises", json=sled, headers=headers)
    sled = _decoded(r, EXERCISE, 201)["id"]

    # Added (a note only when there is one), and sent again after a lost answer.
    curls = {"exercise_id": CURL.upper(), "sets": [{"reps": 8, "weight_kg": 20.5}, {"reps": 12}]}
    push = {"exercise_id": sled.upper(), "sets": [{"duration_s": 40}], "note": "Low"}
    body = {
        "name": "Arms",
        "entries": [curls, push],
        "client_id": "D1728394-A5B6-47C8-99EA-F10213243546",
    }
    added = _decoded(await client.post(url, json=body, headers=headers), ROUTINE, 201)
    assert _decoded(await client.post(url, json=body, headers=headers), ROUTINE) == added
    assert (added["source"], added["client_id"]) == ("own", body["client_id"])
    assert [e["exercise_id"] for e in added["entries"]] == [CURL, sled]
    listed = _decoded(await client.get(url, headers=headers), ROUTINES)["items"]
    assert listed == [added, *built_in]  # the user's own first: the order the app shows

    # Changed: only what was edited, null for a cleared note, the entries whole.
    one = f"{url}/{added['id']}"
    r = await client.patch(one, json={"name": "Arm day", "note": "Slow"}, headers=headers)
    changed = _decoded(r, ROUTINE)
    assert (changed["name"], changed["note"]) == ("Arm day", "Slow")
    assert changed["entries"] == added["entries"]
    r = await client.patch(one, json={"note": None, "entries": [push, curls]}, headers=headers)
    changed = _decoded(r, ROUTINE)
    assert (changed["name"], changed["note"]) == ("Arm day", None)
    assert [e["exercise_id"] for e in changed["entries"]] == [sled, CURL]

    # An exercise in it deleted: a workout logged from it names the routine, and what was saved on
    # the phone follows.
    r = await client.delete(f"{API}/exercises/{sled}", headers=headers)
    assert r.status_code == 204
    body = {
        "done_on": "2026-12-09",
        "routine_id": added["id"].upper(),
        "client_id": "E28394A5-B6C7-48D9-8AFB-021324354657",
    }
    r = await client.post(f"{API}/workouts", json=body, headers=headers)
    logged = _decoded(r, WORKOUT, 201)
    assert [e["exercise_deleted"] for e in logged["entries"]] == [True, False]
    workout = f"{API}/workouts/{logged['id']}"
    done = [{**push, "sets": [{"duration_s": 45}, {"duration_s": 30}]}, curls]
    r = await client.patch(workout, json={"name": "Arm day", "entries": done}, headers=headers)
    logged = _decoded(r, WORKOUT)
    assert [(e["name"], len(e["sets"])) for e in logged["entries"]] == [
        ("Sled push", 2),
        (logged["entries"][1]["name"], 2),
    ]

    # The other way: that workout saved as a routine.
    body = {
        "name": "As done",
        "workout_id": logged["id"].upper(),
        "client_id": "F394A5B6-C7D8-49EA-9B0C-132435465768",
    }
    saved = _decoded(await client.post(url, json=body, headers=headers), ROUTINE, 201)
    assert [e["exercise_deleted"] for e in saved["entries"]] == [True, False]
    copy = f"{url}/{saved['id']}"
    r = await client.patch(copy, json={"entries": [done[0]]}, headers=headers)
    assert [e["name"] for e in _decoded(r, ROUTINE)["entries"]] == ["Sled push"]

    # Deleted: its workout stays, and deleting it again is a 404, which the app takes as done.
    for status in (204, 404):
        assert (await client.delete(one, headers=headers)).status_code == status
    assert _decoded(await client.get(workout, headers=headers), WORKOUT) == logged


async def test_workout_totals_and_an_exercises_progress(client, account, clock):
    """Read as their screens show (its 0.49.0), not cached."""
    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    headers = _bearer(await _log_in(client))
    sled = _new_exercise(
        "Sled push", "04A5B6C7-D8E9-4AFB-8C1D-243546576879", muscles=["quadriceps"]
    )
    r = await client.post(f"{API}/exercises", json=sled, headers=headers)
    sled = _decoded(r, EXERCISE, 201)["id"]
    r = await client.get(f"{API}/exercises", params={"kind": "pose", "limit": 1}, headers=headers)
    pose = _decoded(r, EXERCISES)["items"][0]
    progress = f"{API}/exercises/{CURL}/progress"
    never = _decoded(await client.get(progress, headers=headers), EXERCISE_PROGRESS)
    assert (never["days"], never["heaviest"], never["longest"]) == ([], None, None)
    totals = f"{API}/workouts/totals"
    none = _decoded(
        await client.get(totals, params={"period": "week"}, headers=headers), WORKOUT_TOTALS
    )
    assert none["buckets"] == none["muscles"] == none["exercises"] == []

    for day, entries in (
        ("2026-11-20", [{"exercise_id": CURL.upper(), "sets": [{"reps": 5, "weight_kg": 40}]}]),
        (
            "2026-12-08",
            [
                {"exercise_id": CURL.upper(), "sets": [{"reps": 5, "weight_kg": 42.5}] * 2},
                {"exercise_id": sled.upper(), "sets": [{"duration_s": 40, "weight_kg": 80}]},
                {"exercise_id": pose["id"].upper(), "sets": [{"duration_s": 60}]},
            ],
        ),
    ):
        body = {"done_on": day, "entries": entries, "client_id": str(uuid.uuid4()).upper()}
        r = await client.post(f"{API}/workouts", json=body, headers=headers)
        _decoded(r, WORKOUT, 201)
    r = await client.delete(f"{API}/exercises/{sled}", headers=headers)
    assert r.status_code == 204

    async def read(**params: str) -> dict:
        r = await client.get(totals, params=params, headers=headers)
        got = _decoded(r, WORKOUT_TOTALS)
        assert got["period"] == params["period"] and got["week_start"] in ("monday", "sunday")
        return got

    for period, starts in (
        ("week", ["2026-11-16", "2026-12-07"]),
        ("month", ["2026-11-01", "2026-12-01"]),
        ("year", ["2026-01-01"]),
    ):
        got = await read(period=period)
        assert [b["start"] for b in got["buckets"]] == starts, period
        assert (got["total"]["workouts"], got["total"]["volume_kg"]) == (2, 625), period
    by_id = {e["exercise_id"]: e for e in got["exercises"]}
    assert by_id.keys() == {CURL, sled, pose["id"]}
    assert (by_id[sled]["name"], by_id[sled]["exercise_deleted"]) == ("Sled push", True)
    assert by_id[pose["id"]]["attribution"] == pose["attribution"] and pose["attribution"]
    # Since a day, and only the exercises that work a muscle most.
    got = await read(period="month", first="2026-12-01", muscle="biceps")
    assert (got["total"]["workouts"], got["total"]["sets"]) == (1, 2)
    assert [e["exercise_id"] for e in got["exercises"]] == [CURL]

    done = _decoded(await client.get(progress, headers=headers), EXERCISE_PROGRESS)
    assert [(d["done_on"], d["heaviest_kg"]) for d in done["days"]] == [
        ("2026-11-20", 40),
        ("2026-12-08", 42.5),
    ]
    assert done["heaviest"]["weight_kg"] == 42.5 and done["longest"] is None
    assert done["one_rep_max"]["one_rep_max_kg"] > 42.5


async def test_an_add_sent_again_once_a_new_one_would_be_refused(
    client, account, clock, monkeypatch
):
    """Deleted on the phone before its add's answer came: the app (its 0.49.0) sends the add
    again to learn its id, then deletes it. So one stored already is answered before anything
    else is checked: whatever has changed since, or it would stay on the server for good."""
    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    headers = _bearer(await _log_in(client))
    lifted = _add(account, 1, NOW, sport_type="WeightTraining", name="Lifting")
    stored: list[tuple[str, dict, dict, dict]] = []

    async def add(path: str, body: dict, kind: dict) -> dict:
        body = {**body, "client_id": str(uuid.uuid4()).upper()}
        r = await client.post(f"{API}/{path}", json=body, headers=headers)
        stored.append((path, body, kind, _decoded(r, kind, 201)))
        return stored[-1][3]

    async def delete(path: str) -> None:
        assert (await client.delete(f"{API}/{path}", headers=headers)).status_code == 204

    async def sent_again(path: str, body: dict, kind: dict, was: dict) -> None:
        r = await client.post(f"{API}/{path}", json=body, headers=headers)
        assert _decoded(r, kind)["id"] == was["id"], path
        new = {**body, "client_id": str(uuid.uuid4()).upper()}
        r = await client.post(f"{API}/{path}", json=new, headers=headers)
        assert _decoded(r, ERROR, 422)["detail"], path

    sled = await add("exercises", _new_exercise("Sled push", ""), EXERCISE)
    entries = [{"exercise_id": sled["id"].upper(), "sets": [{"reps": 5}]}]
    logged = await add(
        "workouts",
        {"done_on": "2026-12-09", "activity_id": str(lifted).upper(), "entries": entries},
        WORKOUT,
    )
    routine = await add("routines", {"name": "Copy", "workout_id": logged["id"].upper()}, ROUTINE)
    await add("workouts", {"done_on": "2026-12-09", "routine_id": routine["id"].upper()}, WORKOUT)
    await add("workouts", {"done_on": "2026-12-09", "entries": entries}, WORKOUT)
    await add("routines", {"name": "Own", "entries": entries}, ROUTINE)
    injury = await add("injuries", _injury_fields(), INJURY)
    check_in = {"checked_on": "2026-12-08", "pain": 3}
    await add(f"injuries/{injury['id']}/check-ins", check_in, CHECK_IN)
    weight = {"kind": "weight", "measured_at": "2026-12-07T19:00:00Z", "unit": "kg", "value": 80}
    await add("apple-health/measurements", weight, MEASUREMENT)

    # The activity has another workout by now; the exercise, the workout and the routine they
    # name are gone.
    one = f"{API}/workouts/{logged['id']}"
    _decoded(await client.patch(one, json={"activity_id": None}, headers=headers), WORKOUT)
    other = {"activity_id": str(lifted).upper(), "done_on": "2026-12-09", "entries": []}
    r = await client.post(f"{API}/workouts", json=other, headers=headers)
    _decoded(r, WORKOUT, 201)
    exercise, first, copied, from_routine, plain, own, *rest = stored
    await sent_again(*first)
    await delete(f"exercises/{sled['id']}")
    for again in (plain, own):
        await sent_again(*again)
    await delete(f"workouts/{logged['id']}")
    await sent_again(*copied)
    await delete(f"routines/{routine['id']}")
    await sent_again(*from_routine)

    # At the most each can have.
    exercise = ("exercises", *exercise[1:])
    r = await client.post(f"{API}/exercises", json=exercise[1], headers=headers)
    again = _decoded(r, EXERCISE, 201)  # (deleted above, so this is another)
    for module in (exercises, workouts, routines, injuries, apple_health):
        monkeypatch.setattr(module, "MAX_PER_USER", 1)
    monkeypatch.setattr(injuries, "MAX_CHECK_INS", 1)
    left = [(*exercise[:3], again), from_routine, plain, own, *rest]
    for each in left:
        await sent_again(*each)
    # And then it's deleted, by the id that answered.
    for path, _, _, was in reversed(left):
        await delete(f"{path}/{was['id']}")


async def test_devices_and_logging_out(client, account):
    phone = await _log_in(client)
    ipad = await _log_in(client, name="Ada's iPad", push_token=NEW_TOKEN, client_id=IPAD)
    headers = _bearer(phone)
    devices = _decoded(await client.get(f"{API}/devices", headers=headers), [DEVICE])
    assert sorted((d["name"], d["current"]) for d in devices) == [
        ("Ada's iPad", False),
        ("Ada's iPhone", True),
    ]

    # Removing the iPad from the phone (the id lowercased, as the app sends it) logs it out.
    r = await client.delete(f"{API}/devices/{ipad['device_id'].lower()}", headers=headers)
    assert r.status_code == 204
    assert (await client.get(f"{API}/users/me", headers=_bearer(ipad))).status_code == 401
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": ipad["refresh_token"]})
    assert r.status_code == 401

    # Log out (this phone): its tokens stop working.
    r = await client.delete(f"{API}/devices/current", headers=headers)
    assert r.status_code == 204
    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 401

    # Log out everywhere: every login, this one included.
    first = await _log_in(client)
    second = await _log_in(client, push_token=NEW_TOKEN, client_id=IPAD)
    r = await client.post(f"{API}/auth/logout-all", headers=_bearer(first))
    assert r.status_code == 204
    for tokens in (first, second):
        assert (await client.get(f"{API}/users/me", headers=_bearer(tokens))).status_code == 401


async def test_changing_the_password(client, account):
    """The app's 0.18.0 (terminator-iOS#33) changes the password from Settings > Account,
    online only and never queued: this phone keeps its device and stores the answer's tokens in
    place of its old ones; every other login ends. It checks the new one's length first (8 to
    128 characters), so the server's 422 isn't what it shows."""
    phone = await _log_in(client)
    ipad = await _log_in(client, name="Ada's iPad", push_token=NEW_TOKEN, client_id=IPAD)
    url = f"{API}/users/me/password"
    new_password = "correct horse battery"

    # A wrong current password: 403, which the app shows as its own words, and nothing changes.
    body = {"current_password": "wrong-password", "new_password": new_password}
    r = await client.post(url, json=body, headers=_bearer(phone))
    assert _decoded(r, ERROR, 403)["detail"]
    assert (await client.get(f"{API}/users/me", headers=_bearer(ipad))).status_code == 200

    body = {"current_password": PASSWORD, "new_password": new_password}
    tokens = _decoded(await client.post(url, json=body, headers=_bearer(phone)), TOKENS)
    # The old tokens stop working, the new ones work and refresh, and the phone is still a
    # device (its notifications keep coming); the iPad is logged out.
    assert (await client.get(f"{API}/users/me", headers=_bearer(phone))).status_code == 401
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": phone["refresh_token"]})
    assert r.status_code == 401
    headers = _bearer(tokens)
    (device,) = _decoded(await client.get(f"{API}/devices", headers=headers), [DEVICE])
    assert (device["id"], device["current"]) == (phone["device_id"], True)
    r = await client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    _decoded(await client.get(f"{API}/users/me", headers=_bearer(_decoded(r, TOKENS))), USER)
    assert (await client.get(f"{API}/users/me", headers=_bearer(ipad))).status_code == 401

    # Logging in again (the iPad) takes the new one.
    r = await client.post(
        f"{API}/auth/device-login",
        json={**_device_body(push_token=NEW_TOKEN, client_id=IPAD), "password": new_password},
    )
    _decoded(r, DEVICE_TOKENS, 201)


async def test_deleting_the_account(client, account, fake):
    headers = _bearer(await _log_in(client))
    r = await client.request(
        "DELETE", f"{API}/users/me", json={"password": "wrong-password"}, headers=headers
    )
    assert _decoded(r, ERROR, 403)["detail"]
    r = await client.request(
        "DELETE", f"{API}/users/me", json={"password": PASSWORD}, headers=headers
    )
    assert r.status_code == 204
    assert ("deauthorize", "a") in fake.calls  # access revoked at Strava first
    with sync_session() as s:
        assert s.exec(select(User)).all() == []
    assert (await client.get(f"{API}/users/me", headers=headers)).status_code == 401


# --- Notifications and their actions ---------------------------------------------------------


def _new(user_id: uuid.UUID, strava_id: int, **extra: Any) -> uuid.UUID:
    activity_id = _add(user_id, strava_id, START, **extra)
    followups.new_activities(user_id, [activity_id])
    return activity_id


async def _opted_in(client) -> dict[str, str]:
    """Logged in on the phone, with notifications turned on in the app's settings."""
    headers = _bearer(await _log_in(client))
    r = await client.patch(
        f"{API}/users/me/preferences", json={"notify_new_activities": True}, headers=headers
    )
    assert r.status_code == 200, r.text
    return headers


def _payloads(fake_apns) -> list[tuple[str, dict]]:
    """Each notification's category and `terminator` part, checked as the app decodes them."""
    found = []
    for body in fake_apns.bodies():
        _check(body["terminator"], PUSH_PAYLOAD)
        assert body["terminator"]["v"] == push.PAYLOAD_VERSION
        assert body["aps"]["category"] in {c.value for c in push.Category}
        found.append((body["aps"]["category"], body["terminator"]))
    fake_apns.requests.clear()
    return found


async def test_a_new_runs_two_notifications_and_their_actions(
    client,
    account,
    fake,
    fake_apns,
):
    headers = await _opted_in(client)
    # As Strava sends a new run: its name, and the primary shoes it put on by itself (which
    # count as missing, but are the run's current ones).
    garmin = {"name": "Morning Run", "device_name": "Garmin Forerunner 265", "gear_id": "g1"}
    fake.activities = [make_activity(3, **garmin)]
    run = _new(account, 3, **garmin)

    # The test queue runs the stretch reminder at once (it's scheduled for later).
    (shoes_category, shoes), (rename_category, rename), (stretch_category, stretch) = _payloads(
        fake_apns
    )
    assert (shoes_category, rename_category) == ("terminator.run.shoes", "terminator.run.rename")
    for payload in (shoes, rename):
        assert payload["activity_id"] == str(run) and payload["rename_on_strava"] is True
        assert payload["missing"] == ["shoes", "name", "stretch"]
    # The post-run stretch reminder: no actions, what's missing, the app's payload version.
    assert stretch_category == "terminator.run.stretch"
    assert stretch["event"] == "activity.stretch" and stretch["activity_id"] == str(run)
    assert stretch["missing"] == ["shoes", "name", "stretch"]
    assert not {"shoes", "presets", "rename"} & set(stretch)
    assert [(s["id"], s["current"]) for s in shoes["shoes"]] == [("g1", True), ("g2", False)]
    assert rename["rename"] is True

    # The shoes action (`shoes:<id>`): PATCH the activity's gear.
    r = await client.patch(
        f"{API}/activities/{shoes['activity_id']}", json={"gear_id": "g2"}, headers=headers
    )
    assert _decoded(r, ACTIVITY)["gear_id"] == "g2"
    # The rename action: the typed name, on Strava as the payload says.
    r = await client.post(
        f"{API}/activities/{rename['activity_id']}/rename",
        json={"name": "Hill repeats", "strava": rename["rename_on_strava"]},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["name"] == "Hill repeats"
    edits = [c[1] for c in fake.calls if c[0] == "update_activity"]
    assert [e.get("gear_id") for e in edits] == ["g2", None]
    assert edits[1]["name"] == "Hill repeats"
    stored = _activity(run)
    assert (stored.gear_id, stored.name) == ("g2", "Hill repeats")


async def test_a_workouts_preset_and_yogas_rename(client, account, fake, fake_apns):
    headers = await _opted_in(client)
    fake.activities = [
        make_activity(4, name="Workout", sport_type="Workout", type="Workout"),
        make_activity(5, name="Evening Yoga", sport_type="Yoga", type="Yoga"),
    ]
    _new(account, 4, name="Workout", sport_type="Workout")
    _new(account, 5, name="Evening Yoga", sport_type="Yoga")
    (workout_category, workout), (yoga_category, yoga) = _payloads(fake_apns)
    assert (workout_category, yoga_category) == ("terminator.workout", "terminator.yoga")

    # A preset (`preset:<index>`): renamed with it, linked to it.
    preset = workout["presets"][0]
    r = await client.post(
        f"{API}/activities/{workout['activity_id']}/rename",
        json={"name": preset, "preset": True, "strava": workout["rename_on_strava"]},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["preset_name"] == preset
    r = await client.post(
        f"{API}/activities/{yoga['activity_id']}/rename",
        json={"name": "Flow", "strava": yoga["rename_on_strava"]},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["name"] == "Flow"


async def test_without_write_permission_actions_stay_here(
    client,
    account,
    fake,
    fake_apns,
):
    """No shoes notification, and the rename's `rename_on_strava` is false: renamed here."""
    with sync_session() as s:
        linked = s.exec(select(StravaAccount)).one()
        linked.scope = "read,activity:read_all"
        s.add(linked)
        s.commit()
    headers = await _opted_in(client)
    fake.activities = [make_activity(3, name="Morning Run")]
    _new(account, 3, name="Morning Run")
    (category, rename), (stretch_category, _) = _payloads(fake_apns)
    assert category == "terminator.run.rename" and rename["rename_on_strava"] is False
    assert stretch_category == "terminator.run.stretch"
    r = await client.post(
        f"{API}/activities/{rename['activity_id']}/rename",
        json={"name": "Easy", "strava": rename["rename_on_strava"]},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["local_name"] == "Easy"
    assert not [c for c in fake.calls if c[0] == "update_activity"]


# --- Home, the rotation and name presets (its 0.10.0 and 0.12.0) ---------------------------


async def test_home_the_rotation_and_name_presets(client, account):
    headers = _bearer(await _log_in(client))
    tz = "tz=America/Los_Angeles"  # the phone's time zone, so Home's today is the phone's

    # Before a rotation is set up: Strava's freshness, and no rotation.
    home = _decoded(await client.get(f"{API}/home?{tz}", headers=headers), HOME)
    assert home["rotation"] is None and home["strava"] is not None
    # A time zone the server doesn't know: 422, with a detail the app shows.
    assert _decoded(await client.get(f"{API}/home?tz=Mars/Base", headers=headers), ERROR, 422)

    # The presets offered for renaming, by sport type, and that they're the defaults.
    r = await client.get(f"{API}/users/me/name-presets", headers=headers)
    offered = _decoded(r, NAME_PRESETS)
    assert offered["defaults"] is True and offered["presets"]["Workout"][0] == PRESET

    # No rotation yet, as the app reads it (RotationRules.none), then one set up as it sends it:
    # whole, so sending it again (an answer lost) stores the same.
    r = await client.get(f"{API}/rotation/rules", headers=headers)
    assert _decoded(r, ROTATION_RULES)["days"] == []
    rules = {
        "days": [["Leg Day"], ["Back & Bis", "Chest & Tris"]],
        "paused": ["Leg Day"],
        "show_on_home": True,
    }
    for _ in range(2):
        r = await client.put(f"{API}/rotation/rules", json=rules, headers=headers)
        assert _decoded(r, ROTATION_RULES) == {**rules, "routines": {}}
    r = await client.get(f"{API}/rotation/rules", headers=headers)
    assert _decoded(r, ROTATION_RULES) == {**rules, "routines": {}}

    # Home shows it: its first day's only workout is paused, so every day is the second.
    rotation = _decoded(await client.get(f"{API}/home?{tz}", headers=headers), HOME)["rotation"]
    assert rotation["paused"] == ["Leg Day"]
    assert rotation["today"]["workouts"] == ["Back & Bis", "Chest & Tris"]
    assert rotation["today"]["routines"] == []

    # A routine for a preset (its 0.49.0): sent only when they were changed, else left out, and
    # the server keeps its own. Home has those of each day's workouts, by their names.
    r = await client.get(f"{API}/routines", headers=headers)
    routine = _decoded(r, ROUTINES)["items"][0]
    linked = {**rules, "routines": {"Back & Bis": routine["id"].upper()}}
    for body in (linked, rules):
        r = await client.put(f"{API}/rotation/rules", json=body, headers=headers)
        got = _decoded(r, ROTATION_RULES)
        assert got["routines"] == {"Back & Bis": routine["id"]}
    rotation = _decoded(await client.get(f"{API}/home?{tz}", headers=headers), HOME)["rotation"]
    assert rotation["today"]["routines"] == [
        {"workout": "Back & Bis", "routine_id": routine["id"], "name": routine["name"]}
    ]
    r = await client.put(f"{API}/rotation/rules", json={**rules, "routines": {}}, headers=headers)
    assert _decoded(r, ROTATION_RULES)["routines"] == {}
    # Not shown on Home: none there.
    r = await client.put(
        f"{API}/rotation/rules", json={**rules, "show_on_home": False}, headers=headers
    )
    _decoded(r, ROTATION_RULES)
    assert _decoded(await client.get(f"{API}/home?{tz}", headers=headers), HOME)["rotation"] is None


async def test_editing_name_presets(client, account):
    """The app's 0.19.0 edits name presets in Settings > Preferences, online only: one sport
    type's names replaced whole (`PUT`, none removes it), a sport type removed (`DELETE`), all
    back to the defaults (`DELETE`); each answer is the presets as they are now, which it keeps.
    It checks the server's limits first, and shows the server's reason if it refuses."""
    headers = _bearer(await _log_in(client))
    url = f"{API}/users/me/name-presets"

    r = await client.put(f"{url}/Yoga", json={"names": ["Vinyasa", "Yin"]}, headers=headers)
    edited = _decoded(r, NAME_PRESETS)
    assert edited["defaults"] is False and edited["presets"]["Yoga"] == ["Vinyasa", "Yin"]
    # Reordered, as its editor sends it: the whole list again.
    r = await client.put(f"{url}/Yoga", json={"names": ["Yin", "Vinyasa"]}, headers=headers)
    assert _decoded(r, NAME_PRESETS)["presets"]["Yoga"] == ["Yin", "Vinyasa"]
    # No names left removes the sport type, as removing it does.
    r = await client.put(f"{url}/Yoga", json={"names": []}, headers=headers)
    assert "Yoga" not in _decoded(r, NAME_PRESETS)["presets"]
    r = await client.delete(f"{url}/Workout", headers=headers)
    assert "Workout" not in _decoded(r, NAME_PRESETS)["presets"]
    # More than 30 names: 422 with the server's reason as `detail` (a string, which it shows).
    names = [f"Name {n}" for n in range(31)]
    r = await client.put(f"{url}/Run", json={"names": names}, headers=headers)
    assert _decoded(r, ERROR, 422)["detail"]
    # Back to the defaults.
    reset = _decoded(await client.delete(url, headers=headers), NAME_PRESETS)
    assert reset["defaults"] is True and reset["presets"]["Workout"][0] == PRESET
    assert _decoded(await client.get(url, headers=headers), NAME_PRESETS) == reset


# --- Syncing with GET /changes (its 0.16.0) --------------------------------------------------


async def _sync(client, headers: dict[str, str], since: str | None = None) -> dict:
    """A pull as the app's 0.16.0 makes one (SyncEngine.pullAll): its profile, what changed
    since its cursor (none the first time after logging in, with a new cache, after a change
    the server refused, or on pull to refresh), then the rotation and Home. The answer to
    `/changes`, as the app decodes it."""
    _decoded(await client.get(f"{API}/users/me", headers=headers), USER)
    params = {"since": since} if since else {}
    r = await client.get(f"{API}/changes", params=params, headers=headers)
    changes = _decoded(r, CHANGES)
    _decoded(await client.get(f"{API}/rotation/rules", headers=headers), ROTATION_RULES)
    _decoded(await client.get(f"{API}/home?tz=America/Los_Angeles", headers=headers), HOME)
    return changes


async def _activities(client, headers: dict[str, str]) -> list[dict]:
    """Every activity, paged as the app pages (after a `reset` or `refetch_activities`): by
    `next_cursor`, with the same `limit`, until it's null (its 0.29.0)."""
    got: list[dict] = []
    url = f"{API}/activities?limit=2"
    asked: list[Any] = []
    while True:
        _not_again(asked, url)
        page = _decoded(await client.get(url, headers=headers), PAGE)
        got += page["items"]
        if page["next_cursor"] is None:
            return got
        url = f"{API}/activities?limit=2&cursor={page['next_cursor']}"


async def _measurements(client, headers: dict[str, str], query: str) -> list[dict]:
    """Measurements as the app reads them (its 0.29.0): following the `Link` header's next
    page, which it resolves against the request and follows only on the same scheme, host and
    port, until an answer has none."""
    url = f"http://test{API}/apple-health/measurements?{query}"
    got: list[dict] = []
    asked: list[Any] = []
    while True:
        _not_again(asked, url)
        r = await client.get(url, headers=headers)
        got += _decoded(r, [MEASUREMENT])
        link = r.headers.get("link")
        if link is None:
            return got
        target, rel = link.split(";", 1)
        assert rel.strip() == 'rel="next"' and target.startswith("<") and target.endswith(">")
        assert target.startswith(f"<{API}/apple-health/measurements?")  # relative to the server
        following = urljoin(url, target[1:-1])
        assert urlsplit(following)[:2] == urlsplit(url)[:2]  # the same server
        url = following


async def _daily_totals(client, headers: dict[str, str], limit: int) -> list[dict]:
    """Daily totals as the app reads them (its 0.29.0): `limit`, then `until` the day before the
    oldest one received, until a page comes back short."""
    got: list[dict] = []
    query = f"limit={limit}"
    asked: list[Any] = []
    while True:
        _not_again(asked, query)
        r = await client.get(f"{API}/apple-health/daily?{query}", headers=headers)
        page = _decoded(r, [DAY_TOTALS])
        got += page
        if len(page) < limit:
            return got
        oldest = date.fromisoformat(page[-1]["day"])
        query = f"limit={limit}&until={(oldest - timedelta(days=1)).isoformat()}"


async def _injury_check_ins(client, headers: dict[str, str], injuries: list[dict]) -> dict:
    """Each injury's check-ins, fetched one injury at a time, for those with a check-in (the
    app fetches only current ones and those whose latest check-in it doesn't have: these are
    all of them on a first pull)."""
    found = {}
    for injury in injuries:
        if injury["last_check_in"] is not None:
            r = await client.get(f"{API}/injuries/{injury['id']}", headers=headers)
            found[injury["id"]] = [c["id"] for c in _decoded(r, INJURY)["check_ins"]]
    return found


def _days(*steps: tuple[str, float]) -> dict:
    """A HealthUpload with only daily steps, as HealthSyncService sends them."""
    daily = [{"date": d, "type": "steps", "unit": "count", "value": v} for d, v in steps]
    return {"daily": daily, "deleted": [], "samples": []}


async def test_syncing_with_changes_since_the_last_pull(client, account):
    """The app's 0.16.0 (terminator-iOS#14) pulls only what changed (#84): the first time a
    `reset` and everything the usual way (each injury's check-ins one injury at a time); then
    deletions first, what changed by id, gear and injuries whole when they changed, and
    activities again when what their `missing` depends on changed. Since its 0.19.0
    (terminator-iOS#35) check-ins come from `/changes` too (`check_ins`, `deleted.check_ins`),
    not from each injury again."""
    from tests.test_changes import _age  # every row's last change before the cursor's overlap

    run = _add(account, 1, START, name="Morning Run", gear_id="g1")
    gone = _add(account, 2, START - timedelta(days=1), sport_type="Workout", name="Workout")
    headers = _bearer(await _log_in(client))
    upload = _days(("2026-12-06", 9000.0), ("2026-12-07", 12000.0))
    upload["samples"] = [
        {"date": "2026-12-07T07:30:00Z", "id": "S-1", "type": "weight", "unit": "kg", "value": 81.5}
    ]
    _decoded(
        await client.post(f"{API}/apple-health/samples", json=upload, headers=headers),
        UPLOAD_RESULT,
    )
    body = _injury_fields(ended_on="2026-12-05", client_id="0A6E8F2D-1B3C-4D5E-9F7A-8B6C5D4E3F2A")
    injury = _decoded(await client.post(f"{API}/injuries", json=body, headers=headers), INJURY, 201)
    check_ins = f"{API}/injuries/{injury['id']}/check-ins"
    check_in = {"checked_on": "2026-12-04", "pain": 3, "feeling": "better"}
    r = await client.post(check_ins, json=check_in, headers=headers)
    first_check_in = _decoded(r, CHECK_IN, 201)["id"]
    _age()

    # The first pull after logging in asks without a cursor: a reset, and nothing else in it.
    first = await _sync(client, headers)
    assert first["reset"] is True and first["cursor"]
    assert (first["activities"], first["gear"], first["injuries"]) == ([], None, None)
    # So the app pulls everything the usual way, then keeps the reset answer's cursor.
    assert {a["id"] for a in await _activities(client, headers)} == {str(run), str(gone)}
    assert len(await _measurements(client, headers, "limit=5000")) == 1
    days = await _daily_totals(client, headers, 5000)
    assert [d["day"] for d in days] == ["2026-12-07", "2026-12-06"]
    assert len(_decoded(await client.get(f"{API}/gear", headers=headers), [GEAR])) == 2
    injuries = _decoded(await client.get(f"{API}/injuries", headers=headers), [INJURY])
    assert await _injury_check_ins(client, headers, injuries) == {injury["id"]: [first_check_in]}

    # Meanwhile: a run renamed on the phone, a workout gone from Strava, a day deleted in
    # Health and sent again, a pair of shoes retired here, a check-in on an injury that's over
    # and its first one deleted.
    r = await client.post(
        f"{API}/activities/{run}/rename",
        json={"name": "Tempo", "preset": False, "strava": False},
        headers=headers,
    )
    _decoded(r, ACTIVITY)
    with sync_session() as s:
        row = s.get(StravaActivity, gone)
        s.delete(row)
        s.commit()
    # A rename or edit of it still queued on the phone gets 404, so the app drops its row then
    # (`/changes` lists a deletion only once, and a pull keeps a row with a change queued).
    for method, path, body in (
        ("POST", "rename", {"name": "Legs", "preset": False, "strava": False}),
        ("PATCH", "", _edit_body(commute=True)),
    ):
        url = f"{API}/activities/{gone}/{path}".rstrip("/")
        r = await client.request(method, url, json=body, headers=headers)
        assert _decoded(r, ERROR, 404)["detail"]
    assert (
        await client.delete(f"{API}/apple-health/daily/2026-12-06", headers=headers)
    ).status_code == 204
    upload = _days(("2026-12-06", 500.0))
    _decoded(
        await client.post(f"{API}/apple-health/samples", json=upload, headers=headers),
        UPLOAD_RESULT,
    )
    _decoded(await client.patch(f"{API}/gear/g2", json={"is_active": False}, headers=headers), GEAR)
    check_in = {**check_in, "checked_on": "2026-12-08", "pain": 1}
    second_check_in = _decoded(
        await client.post(check_ins, json=check_in, headers=headers), CHECK_IN, 201
    )["id"]
    r = await client.delete(f"{check_ins}/{first_check_in}", headers=headers)
    assert r.status_code == 204

    got = await _sync(client, headers, first["cursor"])
    assert (got["reset"], got["refetch_activities"]) == (False, False)
    # Deleted first: the workout, the day (sent again since, so it's in `days` too) and the
    # check-in.
    assert got["deleted"] == {
        "activities": [str(gone)],
        "measurements": [],
        "days": ["2026-12-06"],
        "check_ins": [first_check_in],
        "exercises": [],
        "workouts": [],
    }
    assert [(a["id"], a["local_name"]) for a in got["activities"]] == [(str(run), "Tempo")]
    assert [(d["day"], d["steps"]) for d in got["days"]] == [("2026-12-06", 500)]
    assert got["measurements"] == []
    # Gear whole: what isn't in it was deleted.
    assert {(g["strava_id"], g["active"]) for g in got["gear"]} == {("g1", True), ("g2", False)}
    # Injuries whole (its latest check-in changed), and the new check-in stored by id under
    # its injury, with nothing fetched one injury at a time.
    assert [i["id"] for i in got["injuries"]] == [injury["id"]]
    assert got["injuries"][0]["last_check_in"]["id"] == second_check_in
    assert [(c["id"], c["injury_id"]) for c in got["check_ins"]] == [
        (second_check_in, injury["id"])
    ]

    # Name presets changed (on the web, say): every activity's `missing` may have, so the app
    # pulls activities again; the rest of the answer still applies.
    _age()
    cursor = got["cursor"]
    r = await client.put(
        f"{API}/users/me/name-presets/WeightTraining", json={"names": ["Leg day"]}, headers=headers
    )
    assert r.status_code == 200, r.text
    got = await _sync(client, headers, cursor)
    assert (got["reset"], got["refetch_activities"]) == (False, True)
    assert [a["id"] for a in await _activities(client, headers)] == [str(run)]

    # Likewise another pair made the default (from the app's Gear screen, say).
    _age()
    cursor = got["cursor"]
    r = await client.patch(f"{API}/gear/g2", json={"local_default": True}, headers=headers)
    _decoded(r, GEAR)
    got = await _sync(client, headers, cursor)
    assert got["refetch_activities"] is True and got["gear"] is not None

    # The injury deleted: it leaves the list, and its check-ins go with it, unlisted.
    _age()
    cursor = got["cursor"]
    r = await client.delete(f"{API}/injuries/{injury['id']}", headers=headers)
    assert r.status_code == 204
    got = await _sync(client, headers, cursor)
    assert got["injuries"] == [] and got["check_ins"] == []
    assert got["deleted"]["check_ins"] == []


async def test_syncing_exercises_workouts_and_routines(client, account, clock, monkeypatch):
    """Since the app's 0.49.0 (terminator-iOS#90) they come with each sync: `deleted` first, then
    exercises and workouts stored by id, and `routines`, when not null, replacing its list."""
    from tests.test_changes import _age

    clock(datetime(2026, 12, 9, 12, tzinfo=NOW.tzinfo))
    lifted = _add(account, 1, NOW, sport_type="WeightTraining", name="Lifting")
    headers = _bearer(await _log_in(client))

    async def send(method: str, path: str, shape: Any = None, /, **body: Any) -> dict:
        r = await client.request(method, f"{API}/{path}", json=body or None, headers=headers)
        if shape is None:
            assert r.status_code == 204, r.text
            return {}
        return _decoded(r, shape, 201 if method == "POST" else 200)

    sled, gone = [
        await send("POST", "exercises", EXERCISE, **_new_exercise(name, str(uuid.uuid4()).upper()))
        for name in ("Sled push", "Rope climb")
    ]
    entries = [{"exercise_id": sled["id"].upper(), "sets": [{"reps": 5}]}]
    curl = _decoded(await client.get(f"{API}/exercises/{CURL}", headers=headers), EXERCISE)
    changed = await send("PATCH", f"exercises/{CURL}", EXERCISE, name="My curl")
    routine = await send("POST", "routines", ROUTINE, name="Legs", entries=entries)
    dated = {"done_on": "2026-12-09", "entries": entries}
    with_sled = await send("POST", "workouts", WORKOUT, **dated, activity_id=str(lifted).upper())
    curls = [{"exercise_id": CURL.upper(), "sets": []}]
    plain = await send("POST", "workouts", WORKOUT, done_on="2026-12-08", entries=curls)
    _age()

    # A `reset` has none of them: the app reads the user's exercises (all of them, the library
    # too, if it has none yet or the version changed), the workouts and the routines.
    async def everything() -> tuple[list[dict], list[dict], list[dict]]:
        _decoded(await client.get("/version", headers=headers), VERSION)
        own = await _all_exercises(client, headers, "own")
        own += await _all_exercises(client, headers, "customized")
        logged = await _pages(client, headers, "workouts", WORKOUTS, WORKOUT_PAGE)
        kept = _decoded(await client.get(f"{API}/routines", headers=headers), ROUTINES)["items"]
        return own, logged, kept

    got = await _sync(client, headers)
    assert got["reset"] is True and got["routines"] is None
    assert got["exercises"] == got["workouts"] == []
    assert got["refetch_exercises"] is got["refetch_workouts"] is False
    own, logged, kept = await everything()
    assert {e["id"] for e in own} == {sled["id"], gone["id"], CURL} and changed in own
    assert [w["id"] for w in logged] == [with_sled["id"], plain["id"]] and routine in kept
    # Nothing changed since: the routines come once more (they may have changed and changed back
    # as they were read), then not again.
    for routines_sent in (kept, None):
        got = await _sync(client, headers, got["cursor"])
        assert got["exercises"] == got["workouts"] == [] and got["routines"] == routines_sent

    # An exercise renamed: it, and the workouts and routines that have it, under its new name.
    # Another deleted, and a built-in one's changes undone: as it came.
    renamed = await send("PATCH", f"exercises/{sled['id']}", EXERCISE, name="Prowler")
    await send("DELETE", f"exercises/{gone['id']}")
    await send("DELETE", f"exercises/{CURL}")
    got = await _sync(client, headers, got["cursor"])
    assert (got["reset"], got["refetch_exercises"], got["refetch_workouts"]) == (False,) * 3
    assert got["deleted"]["exercises"] == [gone["id"]]
    assert {e["id"]: e for e in got["exercises"]} == {sled["id"]: renamed, CURL: curl}
    by_id = {w["id"]: w for w in got["workouts"]}
    assert by_id.keys() == {with_sled["id"], plain["id"]}
    assert by_id[with_sled["id"]]["entries"][0]["name"] == "Prowler"
    (theirs,) = [r for r in got["routines"] if r["source"] == "own"]
    assert (theirs["id"], theirs["entries"][0]["name"]) == (routine["id"], "Prowler")
    assert len(got["routines"]) == len(kept)  # the whole list, built-in ones too

    # A workout deleted, its routine too, and an activity gone from Strava: its workout stays.
    _age()
    await send("DELETE", f"workouts/{plain['id']}")
    await send("DELETE", f"routines/{routine['id']}")
    with sync_session() as s:
        s.delete(s.get(StravaActivity, lifted))
        s.commit()
    got = await _sync(client, headers, got["cursor"])
    assert got["deleted"]["workouts"] == [plain["id"]]
    assert [(w["id"], w["activity_id"]) for w in got["workouts"]] == [(with_sled["id"], None)]
    assert {r["source"] for r in got["routines"]} == {"library"}

    # More workouts changed than are sent: read again, as after a `reset`, and one that isn't
    # where it was is asked for by its id. The rest of the answer still applies.
    _age()
    monkeypatch.setattr(changes, "MAX_WORKOUTS", 1)
    more = [await send("POST", "workouts", WORKOUT, **dated) for _ in range(2)]
    got = await _sync(client, headers, got["cursor"])
    assert (got["reset"], got["refetch_workouts"], got["workouts"]) == (False, True, [])
    _, logged, _ = await everything()
    assert {w["id"] for w in logged} == {with_sled["id"], *(w["id"] for w in more)}
    _decoded(await client.get(f"{API}/workouts/{plain['id']}", headers=headers), ERROR, 404)

    # An update with another library: read whole again.
    monkeypatch.setattr(exercise_library, "version", lambda: "another")
    got = await _sync(client, headers, got["cursor"])
    assert (got["reset"], got["refetch_exercises"]) == (False, True)
    assert {e["id"] for e in await _all_exercises(client, headers)} >= {CURL, sled["id"]}


# --- Bug reports (its 0.12.0) ----------------------------------------------------------------


async def test_a_bug_report_sent_again_is_stored_once(client, account):
    headers = _bearer(await _log_in(client))
    upload = {  # BugReportUpload, as the app encodes it
        "app_version": "0.12.0 (20)",
        "client_id": "5D2C8E1A-3B4F-4C6D-9E7A-1B2C3D4E5F60",  # SendAttempt's id, a Swift UUID
        "report": "## What happened\n\nHome was empty.\n",
        "summary": "Home was empty.",
    }
    r = await client.post(f"{API}/bug-reports", json=upload, headers=headers)
    first = _decoded(r, BUG_REPORT_RECEIPT, 201)
    assert first["client_id"] == upload["client_id"]
    # Its answer lost, sent again: the same report, 200.
    r = await client.post(f"{API}/bug-reports", json=upload, headers=headers)
    assert _decoded(r, BUG_REPORT_RECEIPT, 200)["id"] == first["id"]


@pytest.mark.parametrize("source", [None, "crash_report"])
async def test_a_crash_report_the_app_sends_by_itself(client, account, source):
    """Its 0.39.0 sends iOS's crash reports (MetricKit) as bug reports, without `source`; once
    the server has it (0.85.0), with `source: "crash_report"`, counted apart from a person's."""
    headers = _bearer(await _log_in(client))
    upload = {
        "app_version": "0.38.1 (46)",  # the version it happened in
        "client_id": "metrickit-" + "0123456789abcdef" * 2,  # a digest of the report
        "report": "## Crash\n\nEXC_BAD_ACCESS (SIGSEGV)\n0 Terminator +0x1a2b3c\n",
        "summary": "Sent by the app: the app crashed (EXC_BAD_ACCESS, SIGSEGV) on 2026-12-19, "
        "in 0.38.1 (46).",
    }
    if source:
        upload["source"] = source
        upload["signature"] = "v1:4f2a9c0e1b7d3a85"  # which crash, once the app sends one
    r = await client.post(f"{API}/bug-reports", json=upload, headers=headers)
    receipt = _decoded(r, BUG_REPORT_RECEIPT, 201)
    assert receipt["source"] == (source or "user")
    assert receipt["signature"] == upload.get("signature")
    r = await client.post(f"{API}/bug-reports", json=upload, headers=headers)
    assert _decoded(r, BUG_REPORT_RECEIPT, 200)["id"] == receipt["id"]


# --- Samples, their dry runs, and sending again (its 0.8.0 and 0.14.0) -----------------------


async def test_a_sample_its_dry_runs_and_sending_again(client, account, fake, fake_apns):
    run = _add(account, 1, START, name="Morning Run", gear_id="g1")
    headers = _bearer(await _log_in(client))

    # A sample of the newest run's notifications (SampleKind.run), every button offered.
    r = await client.post(f"{API}/devices/current/test-push", json={"kind": "run"}, headers=headers)
    _decoded(r, JOB, 202)
    sent = [body["terminator"] for body in fake_apns.bodies()]
    assert sent and all(p["sample"] is True and p["activity_id"] == str(run) for p in sent)
    for payload in sent:
        _check(payload, PUSH_PAYLOAD)

    # Its buttons as dry runs: the answer is the activity as it would be, and nothing changes,
    # here or on Strava.
    r = await client.post(
        f"{API}/activities/{run}/rename?dry_run=true",
        json={"name": "Tempo", "preset": False, "strava": True},
        headers=headers,
    )
    assert _decoded(r, ACTIVITY)["name"] == "Tempo"
    r = await client.patch(
        f"{API}/activities/{run}?dry_run=true", json={"gear_id": "g2"}, headers=headers
    )
    assert _decoded(r, ACTIVITY)["gear_id"] == "g2"
    assert not [c for c in fake.calls if c[0] == "update_activity"]
    stored = _activity(run)
    assert (stored.name, stored.local_name, stored.gear_id) == ("Morning Run", None, "g1")

    # Its notifications sent again (its 0.14.0), as a new one's: a job, read as JobAccepted.
    r = await client.post(f"{API}/activities/{run}/notify", headers=headers)
    _decoded(r, JOB, 202)


async def test_activities_with_a_conditions_summary(client, auth_headers, sources):
    """Lists, one activity and /changes carry the summary the app shows on rows and Home."""
    _opt_in()
    uid = _user_id()
    run = _add(uid, 1, NOW - timedelta(hours=1), **WHERE)
    cursor = (await client.get(f"{API}/changes", headers=auth_headers)).json()["cursor"]
    followups.new_activities(uid, [run])
    page = _decoded(await client.get(f"{API}/activities", headers=auth_headers), PAGE)
    summary = page["items"][0]["conditions_summary"]
    assert summary["temperature_c"] is not None and summary["aqi"] is not None
    assert summary["weather_source"] and summary["air_quality_source"]
    one = _decoded(await client.get(f"{API}/activities/{run}", headers=auth_headers), ACTIVITY)
    assert one["conditions_summary"] == summary
    r = await client.get(f"{API}/changes", headers=auth_headers, params={"since": cursor})
    changed = _decoded(r, CHANGES)
    assert changed["activities"][0]["conditions_summary"] == summary


async def test_weather_and_air_quality(client, account, sources, monkeypatch):
    """Its 0.40.0: Settings turns each source on (PreferencesUpdate.lookUp, one at a time), an
    activity's page reads every source's reading, and "Look up missing" queues the lookups."""
    from tests.test_conditions import START

    monkeypatch.setattr(get_settings(), "open_meteo", True)
    tokens = await _log_in(client)
    headers = _bearer(tokens)
    for choice in ("look_up_weather", "look_up_air_quality", "look_up_open_meteo"):
        r = await client.patch(f"{API}/users/me/preferences", json={choice: True}, headers=headers)
        assert _decoded(r, USER)[choice] is True
    config = _decoded(await client.get(f"{API}/client-config", headers=headers), CLIENT_CONFIG)
    assert all(source["on"] for source in config["conditions"].values())

    run = _add(_user_id(EMAIL), 99, START, **WHERE)
    followups.new_activities(_user_id(EMAIL), [run])
    r = await client.get(f"{API}/activities/{run}/conditions", headers=headers)
    found = _decoded(r, CONDITIONS)
    assert [w["provider"] for w in found["weather_sources"]] == ["nws", "open_meteo"]
    assert [a["provider"] for a in found["air_quality_sources"]] == ["airnow", "open_meteo"]

    r = await client.post(f"{API}/activities/conditions/lookup-missing", headers=headers)
    job = _decoded(r, LOOKUP_QUEUED, 202)
    state = _decoded(await client.get(f"{API}/jobs/{job['job_id']}", headers=headers), JOB_STATUS)
    assert state["status"] == "finished"
    _check(state["result"], LOOKUP_RESULT)
    r = await client.get(f"{API}/activities/conditions/lookup-missing", headers=headers)
    assert _decoded(r, LOOKUP_PROGRESS)["done"] is True  # nothing was missing
