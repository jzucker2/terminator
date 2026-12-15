"""Name presets: quick names for renaming activities, per Strava sport type.

Each user has their own, edited on the GUI's settings page. Until they edit them, they get
DEFAULT_PRESETS. Sport types without presets just take a custom name.
"""

from collections.abc import Iterable

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import User
from app.models.user import NamePresets
from app.services import names as name_rules

DEFAULT_PRESETS: dict[str, list[str]] = {
    "Workout": ["Planks & Abs", "Back & Bis", "Chest & Tris", "Leg Day", "Post Run Stretch"],
}
MAX_PRESETS = 30  # per sport type
MAX_SPORTS = 50
NAME_MAX = 255


class PresetError(ValueError):
    """Presets that can't be saved as given."""


def key(name: str) -> str:
    """What makes two names the same preset: spacing and case don't count. Lowercased (not
    casefolded) to match Postgres's lower(), which totals use to match names in SQL
    (`services/activities.workout_key`)."""
    return " ".join(name.split()).lower()


def presets(user: User) -> dict[str, list[str]]:
    """The user's presets by sport type, sorted by sport type, each tidied as renames are
    (`names.tidy`; presets saved before that tidying may hold a zero-width space), so a preset
    and the name a rename with it stores are the same."""
    stored = user.name_presets if user.name_presets is not None else DEFAULT_PRESETS
    tidied = {sport: [t for n in stored[sport] if (t := name_rules.tidy(n))] for sport in stored}
    return {sport: tidied[sport] for sport in sorted(tidied) if tidied[sport]}


def state(user: User) -> NamePresets:
    """What the API returns and the settings page shows."""
    return NamePresets(presets=presets(user), defaults=user.name_presets is None)


def find(user: User, name: str) -> str | None:
    """The preset (of any sport type) `name` is, ignoring case and spacing, as spelled in the
    presets (tidied, as `presets` gives them); None if it's not one. `name` is tidied the same
    way first."""
    wanted = key(name_rules.tidy(name))
    for names in presets(user).values():
        for preset in names:
            if key(preset) == wanted:
                return preset
    return None


def ordered(user: User) -> list[str]:
    """Every preset once (the first spelling of each), by sport type, then in their order."""
    found: dict[str, str] = {}
    for names in presets(user).values():
        for name in names:
            found.setdefault(key(name), name)
    return list(found.values())


def for_sport(user: User, sport_type: str | None) -> list[str]:
    return presets(user).get(sport_type or "", [])


def clean(names: Iterable[str]) -> list[str]:
    """Tidied as renames are (`names.tidy`), without blanks or repeats, in the order given."""
    seen: dict[str, None] = {}
    for name in names:
        tidy = name_rules.tidy(name)
        if not tidy:
            continue
        if len(tidy) > NAME_MAX:
            raise PresetError(f"Names can be at most {NAME_MAX} characters.")
        seen.setdefault(tidy, None)
    if len(seen) > MAX_PRESETS:
        raise PresetError(f"At most {MAX_PRESETS} names per sport type.")
    return list(seen)


async def set_for_sport(
    session: AsyncSession, user: User, sport_type: str, names: Iterable[str]
) -> None:
    """Replace one sport type's presets. No names removes the sport type."""
    sport = sport_type.strip()
    if not sport or len(sport) > 100:
        raise PresetError("Choose a sport type.")
    current = presets(user)
    cleaned = clean(names)
    if cleaned == current.get(sport, []):
        # Nothing changes (such as removing a sport type that has no names). Don't write, so
        # a user still on the defaults stays on them and gets later changes to them.
        return
    if cleaned:
        current[sport] = cleaned
    else:
        current.pop(sport, None)
    if len(current) > MAX_SPORTS:
        raise PresetError(f"Presets for at most {MAX_SPORTS} sport types.")
    user.name_presets = current  # a new dict, so SQLAlchemy sees the change
    session.add(user)
    await session.commit()


async def reset(session: AsyncSession, user: User) -> None:
    user.name_presets = None
    session.add(user)
    await session.commit()
