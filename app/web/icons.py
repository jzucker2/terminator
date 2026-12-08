"""Which icon (a symbol in static/icons.svg) each sport type and gear kind gets, and the markup.

Icons are decorative: the sport type or gear kind is always written beside them, so they're
hidden from screen readers. A sport type not listed here gets the generic `activity` icon.
"""

from markupsafe import Markup

from app.models.strava import GearKind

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

GEAR_ICONS: dict[str, str] = {
    GearKind.shoe: "shoe",
    GearKind.bike: "ride",
    GearKind.other: "gear-other",
}


def sport_icon(sport_type: str | None) -> str:
    return SPORT_ICONS.get(sport_type or "", GENERIC)


def gear_icon(kind: str | None) -> str:
    return GEAR_ICONS.get(kind or "", "gear-other")


def icon_svg(sprite_url: str, name: str) -> Markup:
    """An inline <svg> showing symbol `name` from the sprite at `sprite_url`."""
    svg = Markup('<svg class="icon" aria-hidden="true" focusable="false"><use href="{}"/></svg>')
    return svg.format(f"{sprite_url}#{name}")  # format escapes it
