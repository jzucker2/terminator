"""What `GET /labels` answers: the web app's words and icons (services/labels.py)."""

from sqlmodel import SQLModel


class SportLabel(SQLModel):
    sport_type: str  # Strava's, as stored ("TrailRun")
    label: str  # as the web app writes it ("Trail Run")
    icon: str  # a symbol in the web app's static/icons.svg


class SportGroupLabel(SQLModel):
    """Sport types the web app counts together: Home's week-to-week comparison and its 8 weeks
    (GET /home's `recent_weeks` list each sport type; add a group's up), and a choice of its own
    in its sport filters."""

    group: str  # its name, never a Strava sport type ("Running")
    label: str  # as the web app writes it
    icon: str
    sport_types: list[str]  # Strava's ("Run", "TrailRun", "VirtualRun")


class GearKindLabel(SQLModel):
    kind: str  # shoe, bike, other
    label: str  # "Shoes"
    icon: str
    # Strava's sport types done in this kind of gear ("Run", "Walk"); empty for `other`. A sport
    # type is in one kind's at most; one in none is done without gear.
    sport_types: list[str]


class PresetLabel(SQLModel):
    name: str  # a default name preset; others have no icon
    icon: str


class NotificationKindLabel(SQLModel):
    category: str  # the payload's aps.category ("terminator.run.shoes")
    label: str  # what it's called ("A run's shoes"), on Settings where it's listed
    # The preference that turns it on or off (`PATCH /users/me/preferences`); none for tests.
    preference: str | None


class Choice(SQLModel):
    value: str  # as the API gives and takes it ("lower_back")
    label: str  # as the web app writes it ("Lower back")


class ExerciseKindLabel(SQLModel):
    kind: str  # exercise, pose
    label: str
    icon: str
    categories: list[Choice]  # those one of this kind can have


class ExerciseLabels(SQLModel):
    """The words for exercises and yoga poses (GET /exercises)."""

    kinds: list[ExerciseKindLabel]
    muscles: list[Choice]
    equipment: list[Choice]
    levels: list[Choice]
    mechanics: list[Choice]
    forces: list[Choice]


class Labels(SQLModel):
    generic_icon: str  # for a sport type not in `sports`
    sports: list[SportLabel]
    gear_kinds: list[GearKindLabel]
    presets: list[PresetLabel]
    sport_groups: list[SportGroupLabel]
    notification_kinds: list[NotificationKindLabel]
    exercises: ExerciseLabels
