"""Headings of the activity lists' columns (see ActivityColumn). Cells are rendered in
templates/_activity_rows.html."""

from app.models.user import ActivityColumn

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
