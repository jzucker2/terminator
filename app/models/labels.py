"""What `GET /labels` answers: the web app's words and icons (services/labels.py)."""

from sqlmodel import SQLModel


class SportLabel(SQLModel):
    sport_type: str  # Strava's, as stored ("TrailRun")
    label: str  # as the web app writes it ("Trail Run")
    icon: str  # a symbol in the web app's static/icons.svg


class GearKindLabel(SQLModel):
    kind: str  # shoe, bike, other
    label: str  # "Shoes"
    icon: str


class PresetLabel(SQLModel):
    name: str  # a default name preset; others have no icon
    icon: str


class NotificationKindLabel(SQLModel):
    category: str  # the payload's aps.category ("terminator.run.shoes")
    label: str  # what it's called ("A run's shoes"), on Settings where it's listed
    # The preference that turns it on or off (`PATCH /users/me/preferences`); none for tests.
    preference: str | None


class Labels(SQLModel):
    generic_icon: str  # for a sport type not in `sports`
    sports: list[SportLabel]
    gear_kinds: list[GearKindLabel]
    presets: list[PresetLabel]
    notification_kinds: list[NotificationKindLabel]
