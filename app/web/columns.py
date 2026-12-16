"""Headings of the activity lists' and gear tables' columns (ActivityColumn, GearColumn).
Cells are rendered in templates/_activity_rows.html and gear.html."""

from app.models.user import ActivityColumn, GearColumn

C = ActivityColumn

# Column -> (heading, numeric: right-aligned).
COLUMNS: dict[ActivityColumn, tuple[str, bool]] = {
    C.date: ("Date", False),
    C.sport: ("Sport", False),
    C.distance: ("Distance", True),
    C.moving_time: ("Time", True),
    C.elapsed_time: ("Elapsed time", True),
    C.pace: ("Pace / speed", True),
    C.elevation_gain: ("Elevation", True),
    C.average_heartrate: ("Avg HR", True),
    C.max_heartrate: ("Max HR", True),
    C.average_watts: ("Avg power", True),
    C.kilojoules: ("Energy", True),
    C.calories: ("Calories", True),
    C.temperature: ("Temperature", True),
    C.perceived_exertion: ("Exertion", True),
    C.elev_high: ("Highest point", True),
    C.gear: ("Gear", False),
    C.device: ("Device", False),
    C.workout_type: ("Type", False),
    C.kudos: ("Kudos", True),
    C.achievements: ("Achievements", True),
    C.flags: ("Flags", False),
}

# Longer descriptions for the column picker, where the heading alone is unclear.
HINTS: dict[ActivityColumn, str] = {
    C.moving_time: "moving time",
    C.average_heartrate: "average heart rate",
    C.max_heartrate: "max heart rate",
    C.kilojoules: "kJ",
    C.calories: "full details only",
    C.temperature: "full details only",
    C.perceived_exertion: "perceived exertion, full details only",
    C.workout_type: "race, long run, workout",
    C.flags: "commute, trainer, manual, private",
}

G = GearColumn

# Gear table column -> (heading, numeric).
GEAR_COLUMNS: dict[GearColumn, tuple[str, bool]] = {
    G.make_model: ("Make and model", False),
    G.strava_distance: ("Strava distance", True),
    G.activity_distance: ("Synced distance", True),
    G.activities: ("Activities", True),
    G.first_used: ("First used", False),
    G.last_used: ("Last used", False),
    G.active: ("Active", False),
    G.running: ("Running", False),
    G.description: ("Description", False),
}

GEAR_HINTS: dict[GearColumn, str] = {
    G.strava_distance: "Strava's total, with distance added by hand",
    G.activity_distance: "summed over synced activities",
}
