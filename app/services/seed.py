"""Made-up data for a development server: a new account with plausible activities, gear,
body measurements and daily totals, so a development deployment or a fresh local stack has
something to show without linking Strava (`python -m app.cli seed`).

Nothing here calls Strava or anyone else. The account has no linked Strava athlete, so syncs,
details jobs and webhook events never pick it (they need a link), and its activities are
stored as if their full details had been fetched (`details_version`), so no backfill counts
them as missing. Activity ids are negative, which Strava never uses, so they can't collide with
real ones; gear ids are `g-seed-...` and `b-seed-...`. The same email, days and day give the
same data (a seeded `random.Random`), up to now: nothing later today. Refused on production:
it's for looking at, not for keeping.
"""

import math
import random
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from sqlmodel import Session, col, func, select

from app.core import time as server_time
from app.core.config import get_settings
from app.models import AppleHealthDaily, AppleHealthMeasurement, StravaActivity, StravaGear, User
from app.models.apple_health import DailyKind, MeasurementKind, Source
from app.models.strava import GearKind
from app.services import strava
from app.services.strava import DETAILS_VERSION

DAYS = 90  # the default: about three months
MAX_DAYS = 730
STEP_GOAL = 10_000
# Somewhere to run: a park-sized area (made up; any open space would do).
HOME = (37.7694, -122.4862)
GARMIN = "Garmin Forerunner 265"
WATCH = "Apple Watch Series 9"
HEIGHT_M = 1.78


class SeedRefusedError(Exception):
    """Seeding isn't allowed here (production), or `days` is out of range."""


@dataclass(frozen=True)
class Seeded:
    activities: int
    gear: int
    measurements: int
    daily: int

    def summary(self) -> str:
        return (
            f"{self.activities} activities, {self.gear} gear, "
            f"{self.measurements} measurements, {self.daily} daily totals"
        )


def check_allowed(days: int) -> None:
    if get_settings().environment == "production":
        raise SeedRefusedError(
            "made-up data is for development servers: ENVIRONMENT is production here"
        )
    if not 1 <= days <= MAX_DAYS:
        raise SeedRefusedError(f"days must be 1 to {MAX_DAYS}")


def encode_polyline(points: list[tuple[float, float]]) -> str:
    """Google's encoded polyline format (Strava's `summary_polyline`), the inverse of
    `app.web.charts.decode_polyline`."""
    out: list[str] = []
    last = (0, 0)
    for lat, lng in points:
        here = (round(lat * 1e5), round(lng * 1e5))
        for delta in (here[0] - last[0], here[1] - last[1]):
            value = ~(delta << 1) if delta < 0 else delta << 1
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        last = here
    return "".join(out)


def _loop(rng: random.Random, distance_m: float) -> list[tuple[float, float]]:
    """A wobbly loop of about `distance_m`, starting and ending near HOME."""
    radius_m = distance_m / (2 * math.pi)
    centre_bearing = rng.uniform(0, 2 * math.pi)
    lat0 = HOME[0] + radius_m * math.cos(centre_bearing) / 111_320
    lng0 = HOME[1] + radius_m * math.sin(centre_bearing) / (
        111_320 * math.cos(math.radians(HOME[0]))
    )
    points = []
    start = centre_bearing + math.pi  # HOME is on the loop
    for i in range(41):
        angle = start + 2 * math.pi * i / 40
        r = radius_m * (1 + 0.15 * math.sin(3 * angle + centre_bearing)) if 0 < i < 40 else radius_m
        points.append(
            (
                lat0 + r * math.cos(angle) / 111_320,
                lng0 + r * math.sin(angle) / (111_320 * math.cos(math.radians(lat0))),
            )
        )
    return points


@dataclass(frozen=True)
class _Plan:
    sport: str
    distance_m: float | None
    moving_s: int
    name: str | None = None  # None: Strava's generic name ("Morning Run")
    workout_type: int | None = None
    outdoor: bool = True


def _plan(rng: random.Random, day: date) -> list[_Plan]:
    """What was done on `day`: a week of runs, a ride, strength and a rest day or two."""
    weekday = day.weekday()  # Monday 0
    if weekday == 0 or rng.random() < 0.08:
        return []  # rest
    plans: list[_Plan] = []
    pace = rng.uniform(290, 345)  # seconds a km
    if weekday == 1:
        km = rng.uniform(8, 11)
        plans.append(_Plan("Run", km * 1000, int(km * pace * 0.9), "Tempo Tuesday", 3))
    elif weekday in (2, 4):
        km = rng.uniform(5, 8)
        plans.append(_Plan("Run", km * 1000, int(km * pace)))
    elif weekday == 3:
        plans.append(_Plan("WeightTraining", None, rng.randint(35, 55) * 60, outdoor=False))
        if rng.random() < 0.5:
            plans.append(_Plan("Yoga", None, rng.randint(20, 40) * 60, outdoor=False))
    elif weekday == 5:
        km = rng.uniform(16, 24)
        plans.append(_Plan("Run", km * 1000, int(km * pace * 1.08), "Long run", 2))
    else:  # Sunday
        if rng.random() < 0.7:
            km = rng.uniform(30, 70)
            plans.append(_Plan("Ride", km * 1000, int(km / rng.uniform(24, 30) * 3600)))
        else:
            km = rng.uniform(1.5, 3)
            plans.append(_Plan("Swim", km * 1000, int(km * rng.uniform(1500, 1900))))
    if rng.random() < 0.25:
        km = rng.uniform(2, 5)
        plans.append(_Plan("Walk", km * 1000, int(km * rng.uniform(600, 720))))
    return plans


def _generic_name(sport: str, hour: int) -> str:
    when = (
        "Morning"
        if hour < 11
        else "Lunch"
        if hour < 14
        else "Afternoon"
        if hour < 18
        else "Evening"
    )
    label = {"WeightTraining": "Weight Training"}.get(sport, sport)
    return f"{when} {label}"


def _first_id(session: Session) -> int:
    """The next free made-up activity id: below every negative one stored."""
    lowest = session.exec(select(func.min(col(StravaActivity.strava_id)))).one()
    return min(lowest or 0, 0) - 1


def _gear(user: User, now: datetime) -> list[StravaGear]:
    short = user.id.hex[:8]

    def gear(kind: GearKind, n: int, name: str, brand: str, model: str, **extra: Any) -> StravaGear:
        gear_id = f"{'g' if kind is GearKind.shoe else 'b'}-seed-{short}-{n}"
        return StravaGear(
            user_id=user.id,
            athlete_id=0,  # no Strava athlete
            strava_id=gear_id,
            kind=kind,
            name=name,
            brand_name=brand,
            model_name=model,
            fetched_at=now,
            distance_m=0.0,
            raw={"id": gear_id, "name": name, "made_up": True},
            **extra,
        )

    return [
        gear(GearKind.shoe, 1, "Daily trainers", "Example", "Cruiser 4", primary=True),
        gear(GearKind.shoe, 2, "Race day", "Example", "Rocket Pro"),
        gear(GearKind.shoe, 3, "Old trainers", "Example", "Cruiser 3", retired=True),
        gear(GearKind.bike, 1, "Road bike", "Example", "Road Two", primary=True),
    ]


def _activity(
    rng: random.Random,
    user: User,
    strava_id: int,
    day: date,
    plan: _Plan,
    hour: int,
    gear_id: str | None,
    now: datetime,
) -> StravaActivity:
    tz = get_settings().timezone
    local = datetime.combine(day, time(hour, rng.randint(0, 59)))
    start = local.replace(tzinfo=tz).astimezone(UTC)
    offset = local.replace(tzinfo=tz).strftime("%z")
    name = plan.name or _generic_name(plan.sport, hour)
    distance = round(plan.distance_m, 1) if plan.distance_m else None
    speed = distance / plan.moving_s if distance else None
    moving = plan.sport in ("Run", "Ride", "Walk")
    route = _loop(rng, plan.distance_m) if plan.outdoor and plan.distance_m and moving else None
    heart = rng.uniform(128, 158) if plan.sport != "Yoga" else rng.uniform(85, 105)
    climb = round(distance / 1000 * rng.uniform(4, 15), 1) if route and distance else None
    device = GARMIN if plan.sport in ("Run", "Ride", "Swim") else WATCH
    values: dict[str, Any] = {
        "strava_id": strava_id,
        "name": name,
        "sport_type": plan.sport,
        "start_date": start,
        "start_date_local": local,
        "timezone": f"(GMT{offset[:3]}:{offset[3:]}) {tz.key}",
        "distance_m": distance,
        "moving_time_s": plan.moving_s,
        "elapsed_time_s": plan.moving_s + rng.randint(0, 420),
        "total_elevation_gain_m": climb or 0.0,
        "average_speed_mps": round(speed, 3) if speed else None,
        "max_speed_mps": round(speed * rng.uniform(1.2, 1.6), 3) if speed else None,
        "average_heartrate": round(heart, 1),
        "max_heartrate": round(heart + rng.uniform(15, 30), 1),
        "elev_high_m": round(20 + (climb or 0) / 3, 1) if route else None,
        "elev_low_m": 12.0 if route else None,
        "start_lat": route[0][0] if route else None,
        "start_lng": route[0][1] if route else None,
        "end_lat": route[-1][0] if route else None,
        "end_lng": route[-1][1] if route else None,
        "summary_polyline": encode_polyline(route) if route else None,
        "achievement_count": rng.randint(0, 4) if route else 0,
        "kudos_count": rng.randint(0, 12),
        "workout_type": plan.workout_type,
        "device_name": device,
        "average_watts": round(rng.uniform(150, 210), 1) if plan.sport == "Ride" else None,
        "description": "Made-up data for trying the app out." if plan.name else None,
        "calories_kcal": round(plan.moving_s / 60 * rng.uniform(7, 12), 0),
        "perceived_exertion": float(rng.randint(3, 8)),
        "trainer": not plan.outdoor,
        "commute": False,
        "manual": False,
        "private": False,
        "gear_id": gear_id,
    }
    return StravaActivity(
        user_id=user.id,
        athlete_id=None,  # no Strava athlete
        # As full details would have them: the GUI reads the description from `raw`.
        raw={
            "id": strava_id,
            "made_up": True,
            "name": name,
            "sport_type": plan.sport,
            "description": values["description"],
            "device_name": device,
            **(_breakdowns(rng, distance, plan.moving_s, heart) if plan.sport == "Run" else {}),
        },
        details_fetched_at=now,
        details_version=DETAILS_VERSION,
        seen_at=now,
        **values,
    )


METRES_PER_MILE = 1609.344
# Strava's best effort distances (name, metres), as its full details name them.
BEST_EFFORTS = (
    ("400m", 400.0),
    ("1/2 mile", 805.0),
    ("1K", 1000.0),
    ("1 mile", 1609.0),
    ("2 mile", 3219.0),
    ("5K", 5000.0),
    ("10K", 10000.0),
    ("15K", 15000.0),
    ("10 mile", 16090.0),
    ("20K", 20000.0),
    ("Half-Marathon", 21097.0),
)


def _splits(
    rng: random.Random, distance: float, moving_s: int, heart: float, every: float
) -> list[dict[str, Any]]:
    """Made-up splits of `every` metres (the last what's left), around the run's pace."""
    rows, left, n = [], distance, 1
    while left > 1:
        part = min(every, left)
        # At least a second: the last part can be a few metres.
        seconds = max(1, round(part / distance * moving_s * rng.uniform(0.95, 1.05)))
        rows.append(
            {
                "split": n,
                "distance": round(part, 1),
                "elapsed_time": seconds + rng.randint(0, 5),
                "moving_time": seconds,
                "average_speed": round(part / seconds, 3),
                "elevation_difference": round(rng.uniform(-6, 6), 1),
                "average_heartrate": round(heart + rng.uniform(-6, 6), 1),
            }
        )
        left -= part
        n += 1
    return rows


def _breakdowns(
    rng: random.Random, distance: float | None, moving_s: int, heart: float
) -> dict[str, Any]:
    """A made-up run's splits, laps (2 km each, from 8 km) and best efforts, as Strava's full
    details have them in `raw`."""
    if not distance:
        return {}
    laps = [
        {**lap, "lap_index": lap["split"], "name": f"Lap {lap['split']}"}
        for lap in _splits(rng, distance, moving_s, heart, 2000.0)
    ]
    efforts = []
    for name, metres in BEST_EFFORTS:
        if metres > distance:
            break
        # Shorter stretches go a little faster than the run's average.
        seconds = round(metres / distance * moving_s * rng.uniform(0.88, 0.99))
        rank = rng.choice((None, None, None, 1, 2, 3))
        efforts.append(
            {"name": name, "distance": metres, "elapsed_time": seconds, "moving_time": seconds}
            | ({"pr_rank": rank} if rank else {})
        )
    return {
        "splits_metric": _splits(rng, distance, moving_s, heart, 1000.0),
        "splits_standard": _splits(rng, distance, moving_s, heart, METRES_PER_MILE),
        **({"laps": laps} if distance >= 8000 else {}),
        "best_efforts": efforts,
    }


def _activities(
    session: Session,
    rng: random.Random,
    user: User,
    days: list[date],
    gear: list[StravaGear],
    now: datetime,
) -> list[StravaActivity]:
    shoes = {g.name: g for g in gear if g.kind is GearKind.shoe}
    bike = next(g for g in gear if g.kind is GearKind.bike)
    rows: list[StravaActivity] = []
    next_id = _first_id(session)
    for day in days:
        hours = iter(sorted(rng.sample([6, 7, 12, 17, 18, 19], 3)))
        for plan in _plan(rng, day):
            gear_row: StravaGear | None = None
            if plan.sport == "Run":
                gear_row = shoes["Race day" if plan.workout_type == 3 else "Daily trainers"]
                if day < days[len(days) // 3]:  # the old pair, early on
                    gear_row = shoes["Old trainers"] if plan.workout_type is None else gear_row
            elif plan.sport == "Ride":
                gear_row = bike
            row = _activity(
                rng,
                user,
                next_id,
                day,
                plan,
                next(hours),
                gear_row.strava_id if gear_row else None,
                now,
            )
            if (
                row.start_date is None
                or row.start_date + timedelta(seconds=row.elapsed_time_s or 0) > now
            ):
                continue  # later today: not done yet
            if gear_row is not None and plan.distance_m:
                gear_row.distance_m = (gear_row.distance_m or 0) + plan.distance_m
            rows.append(row)
            next_id -= 1
    return rows


def _measurements(
    rng: random.Random, user: User, days: list[date], now: datetime
) -> list[AppleHealthMeasurement]:
    tz = get_settings().timezone
    rows: list[AppleHealthMeasurement] = []
    weight = rng.uniform(74, 78)

    def add(kind: MeasurementKind, value: float, day: date) -> None:
        at = datetime.combine(day, time(7, rng.randint(0, 30)), tzinfo=tz).astimezone(UTC)
        if at > now:
            return  # later today
        rows.append(
            AppleHealthMeasurement(
                user_id=user.id, kind=kind, value=value, measured_at=at, source=Source.manual
            )
        )

    add(MeasurementKind.height, HEIGHT_M, days[0])
    for i, day in enumerate(days):
        weight += rng.uniform(-0.25, 0.2)  # drifting down a little
        if rng.random() < 0.45:
            add(MeasurementKind.weight, round(weight, 1), day)
            add(MeasurementKind.bmi, round(weight / HEIGHT_M**2, 1), day)
        if day.weekday() == 6:
            fat = round(rng.uniform(0.16, 0.18) - i * 0.0001, 3)
            add(MeasurementKind.body_fat, fat, day)
            add(MeasurementKind.lean_body_mass, round(weight * (1 - fat), 1), day)
        if i % 14 == 0:
            add(MeasurementKind.waist, round(rng.uniform(0.82, 0.86), 3), day)
    return rows


def _daily(
    rng: random.Random,
    user: User,
    days: list[date],
    activities: list[StravaActivity],
    now: datetime,
) -> list[AppleHealthDaily]:
    local_now = now.astimezone(get_settings().timezone)
    midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    so_far = (local_now - midnight) / timedelta(days=1)  # today's totals: the day so far
    run_steps: dict[date, float] = {}
    for a in activities:
        if a.sport_type == "Run" and a.start_date_local and a.moving_time_s:
            day = a.start_date_local.date()
            run_steps[day] = run_steps.get(day, 0) + a.moving_time_s / 60 * rng.uniform(165, 178)
    rows: list[AppleHealthDaily] = []
    for day in days:
        running = round(run_steps.get(day, 0))
        part = so_far if day == local_now.date() else 1.0
        steps = running + round(rng.randint(4_000, 11_000) * part)
        values = {
            DailyKind.steps: steps,
            DailyKind.running_steps: running,
            DailyKind.walking_running_distance: round(steps * rng.uniform(0.72, 0.8)),
            DailyKind.flights_climbed: round(rng.randint(2, 18) * part),
            DailyKind.active_energy: round(steps * 0.04 + rng.uniform(150, 300) * part),
        }
        rows += [
            AppleHealthDaily(user_id=user.id, kind=kind, day=day, value=float(value))
            for kind, value in values.items()
        ]
    return rows


def seed(session: Session, user: User, days: int = DAYS) -> Seeded:
    """Fill `user`'s account with `days` of made-up data up to today. For a new account (the
    CLI makes one): it adds, never replaces."""
    check_allowed(days)
    rng = random.Random(f"{user.email}:{days}")  # noqa: S311 - made-up data, not secrets
    now = server_time.now().astimezone(UTC)  # tests pin it with `clock`
    today = now.astimezone(get_settings().timezone).date()
    span = [today - timedelta(days=n) for n in range(days - 1, -1, -1)]
    gear = _gear(user, now)
    activities = _activities(session, rng, user, span, gear, now)
    measurements = _measurements(rng, user, span, now)
    daily = _daily(rng, user, span, activities, now)
    user.daily_step_goal = STEP_GOAL
    session.add(user)
    session.add_all([*gear, *activities, *measurements, *daily])
    session.flush()
    for activity in activities:
        strava.store_best_efforts(session, activity.id, activity.raw, activity.sport_type)
    session.commit()
    return Seeded(len(activities), len(gear), len(measurements), len(daily))
