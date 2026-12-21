"""The web app's words and icons for what it shows, for the phone app to use the same
(`GET /labels`): sport types, the groups of them counted together (runs), gear kinds, the
default name presets and kinds of notification.

The web app reads them from here too (`app.web.icons`, `charts.sport_label`, the gear page,
Settings), so the two can't drift apart. Icons are names of symbols in the web app's
`static/icons.svg`; the phone app has its own copies of the drawings.
"""

import re

from app.models.labels import (
    GearKindLabel,
    Labels,
    NotificationKindLabel,
    PresetLabel,
    SportGroupLabel,
    SportLabel,
)
from app.models.strava import GearKind
from app.services import push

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

# Sport types counted together where the web app compares weeks (Home) and as one choice in its
# sport filters (Activities, Totals): a group's name is never a Strava sport type, so a filter
# given one means all of its types.
SPORT_GROUPS: dict[str, tuple[str, ...]] = {
    "Running": ("Run", "TrailRun", "VirtualRun"),
}
GROUP_ICONS: dict[str, str] = {"Running": "run"}


def sport_types_for(sport: str) -> tuple[str, ...]:
    """The sport types a filter's `sport` means: a group's, or just that one."""
    return SPORT_GROUPS.get(sport, (sport,))


def group_of(sport_type: str) -> str:
    """The group a sport type counts in, or the sport type itself."""
    for group, types in SPORT_GROUPS.items():
        if sport_type in types:
            return group
    return sport_type


GEAR_ICONS: dict[str, str] = {
    GearKind.shoe: "shoe",
    GearKind.bike: "ride",
    GearKind.other: "gear-other",
}

# Strava's sport types done in each kind of gear (the phone app's quick menu offers that kind
# only, and the web app's edit form lists it first); a sport type in none, such as Yoga or
# Snowshoe, is done without gear. Each sport type is in one kind's at most.
GEAR_SPORTS: dict[str, tuple[str, ...]] = {
    GearKind.shoe: ("Run", "TrailRun", "VirtualRun", "Walk", "Hike"),
    GearKind.bike: (
        "Ride",
        "GravelRide",
        "MountainBikeRide",
        "EBikeRide",
        "EMountainBikeRide",
        "VirtualRide",
        "Handcycle",
        "Velomobile",
    ),
    GearKind.other: (),
}


def gear_kind_for(sport_type: str | None) -> str | None:
    """The kind of gear a sport type is done in, or None (no gear, or not known)."""
    for kind, sports in GEAR_SPORTS.items():
        if sport_type in sports:
            return kind
    return None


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
    )
