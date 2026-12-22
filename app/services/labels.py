"""The web app's words and icons for what it shows, for the phone app to use the same
(`GET /labels`): sport types, the groups of them counted together (runs), gear kinds, the
default name presets, kinds of notification, and exercises' kinds, muscles and equipment.

The web app reads them from here too (`app.web.icons`, `charts.sport_label`, the gear page,
Settings), so the two can't drift apart. Icons are names of symbols in the web app's
`static/icons.svg`; the phone app has its own copies of the drawings.
"""

import re
from collections.abc import Iterable
from enum import StrEnum

from app.models.exercise import (
    CATEGORIES,
    Equipment,
    ExerciseKind,
    ExerciseLevel,
    Force,
    Mechanic,
    Muscle,
)
from app.models.labels import (
    Choice,
    ExerciseKindLabel,
    ExerciseLabels,
    GearKindLabel,
    Labels,
    NotificationKindLabel,
    PresetLabel,
    SportGroupLabel,
    SportLabel,
)
from app.models.strava import GearKind
from app.services import push
from app.services.sports import GEAR_SPORTS, SPORT_GROUPS

GENERIC = "activity"

SPORT_ICONS: dict[str, str] = {
    **dict.fromkeys(("Run", "TrailRun", "VirtualRun"), "run"),
    "Walk": "walk",
    **dict.fromkeys(("Hike", "RockClimbing"), "hike"),
    **dict.fromkeys(
        (
            "Ride",
            "MountainBikeRide",
            "GravelRide",
            "EBikeRide",
            "EMountainBikeRide",
            "VirtualRide",
            "Velomobile",
            "Handcycle",
        ),
        "ride",
    ),
    "Swim": "swim",
    **dict.fromkeys(("WeightTraining", "Crossfit"), "weights"),
    **dict.fromkeys(("Workout", "HighIntensityIntervalTraining"), "workout"),
    **dict.fromkeys(("Yoga", "Pilates"), "yoga"),
    **dict.fromkeys(("Rowing", "VirtualRow", "Canoeing", "Kayaking", "StandUpPaddling"), "paddle"),
    **dict.fromkeys(("AlpineSki", "BackcountrySki", "NordicSki", "Snowboard", "Snowshoe"), "snow"),
}

GROUP_ICONS: dict[str, str] = {"Running": "run"}


GEAR_ICONS: dict[str, str] = {
    GearKind.shoe: "shoe",
    GearKind.bike: "ride",
    GearKind.other: "gear-other",
}

# The default name presets (services/presets.py), by name. Other presets have no icon.
PRESET_ICONS: dict[str, str] = {
    "Planks & Abs": "plank",
    "Back & Bis": "curl",
    "Chest & Tris": "bench",
    "Leg Day": "squat",
    "Post Run Stretch": "stretch",
}

GEAR_LABELS: dict[str, str] = {
    GearKind.shoe: "Shoes",
    GearKind.bike: "Bikes",
    GearKind.other: "Other",
}


EXERCISE_KIND_LABELS: dict[str, str] = {
    ExerciseKind.exercise: "Exercise",
    ExerciseKind.pose: "Yoga pose",
}
EXERCISE_ICONS: dict[str, str] = {ExerciseKind.exercise: "weights", ExerciseKind.pose: "yoga"}


def exercise_label(value: str | None) -> str:
    """A muscle, piece of equipment, category, ..., as it's written: "lower_back" -> "Lower
    back"."""
    if value == Equipment.ez_curl_bar:
        return "EZ curl bar"
    return (value or "").replace("_", " ").capitalize()


def _choices(values: Iterable[StrEnum]) -> list[Choice]:
    return [Choice(value=v, label=exercise_label(v)) for v in values]


def exercise_labels() -> ExerciseLabels:
    return ExerciseLabels(
        kinds=[
            ExerciseKindLabel(
                kind=kind,
                label=EXERCISE_KIND_LABELS[kind],
                icon=EXERCISE_ICONS[kind],
                categories=_choices(CATEGORIES[kind]),
            )
            for kind in ExerciseKind
        ],
        muscles=_choices(Muscle),
        equipment=_choices(Equipment),
        levels=_choices(ExerciseLevel),
        mechanics=_choices(Mechanic),
        forces=_choices(Force),
    )


def sport_label(sport: str | None) -> str:
    """Strava's sport types, spaced: "WeightTraining" -> "Weight Training"."""
    if not sport:
        return "Other"
    return re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", sport)


def labels() -> Labels:
    """Everything `GET /labels` lists. Sport types are the ones with an icon of their own, by
    label; any other gets `generic_icon` and is written as `sport_label` writes it."""
    return Labels(
        generic_icon=GENERIC,
        sports=[
            SportLabel(sport_type=s, label=sport_label(s), icon=icon)
            for s, icon in sorted(SPORT_ICONS.items(), key=lambda item: sport_label(item[0]))
        ],
        gear_kinds=[
            GearKindLabel(
                kind=kind,
                label=GEAR_LABELS[kind],
                icon=GEAR_ICONS[kind],
                sport_types=list(GEAR_SPORTS[kind]),
            )
            for kind in GearKind
        ],
        presets=[PresetLabel(name=name, icon=icon) for name, icon in PRESET_ICONS.items()],
        sport_groups=[
            SportGroupLabel(group=group, label=group, icon=GROUP_ICONS[group], sport_types=list(t))
            for group, t in SPORT_GROUPS.items()
        ],
        notification_kinds=[
            NotificationKindLabel(
                category=c, label=push.KIND_LABELS[c], preference=push.KIND_SWITCHES.get(c)
            )
            for c in push.Category
        ],
        exercises=exercise_labels(),
    )
