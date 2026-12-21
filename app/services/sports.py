"""Which sport types go together: the groups the web app counts as one (all runs), and the kind
of gear each sport type is done in. `GET /labels` lists both (services/labels.py).

Needing only the models, so that anything can use them (strava, gear, breakdowns) without
importing labels, which imports push.
"""

from app.models.strava import GearKind

# Sport types counted together where the web app compares weeks (Home) and as one choice in its
# sport filters (Activities, Totals): a group's name is never a Strava sport type, so a filter
# given one means all of its types.
SPORT_GROUPS: dict[str, tuple[str, ...]] = {
    "Running": ("Run", "TrailRun", "VirtualRun"),
}


def sport_types_for(sport: str) -> tuple[str, ...]:
    """The sport types a filter's `sport` means: a group's, or just that one."""
    return SPORT_GROUPS.get(sport, (sport,))


def group_of(sport_type: str) -> str:
    """The group a sport type counts in, or the sport type itself."""
    for group, types in SPORT_GROUPS.items():
        if sport_type in types:
            return group
    return sport_type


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
