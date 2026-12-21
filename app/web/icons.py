"""Which icon (a symbol in static/icons.svg) each sport type and gear kind gets, and the markup.

Icons are decorative: the sport type or gear kind is always written beside them, so they're
hidden from screen readers. Which symbol each gets is in `app.services.labels` (shared with
`GET /labels`, for the phone app): a sport type not listed there gets the generic `activity`
icon; a name preset not listed gets none.
"""

from markupsafe import Markup

from app.services.labels import GEAR_ICONS, GENERIC, GROUP_ICONS, PRESET_ICONS, SPORT_ICONS

__all__ = ["GEAR_ICONS", "GENERIC", "PRESET_ICONS", "SPORT_ICONS", "gear_icon", "icon_svg"]
__all__ += ["preset_icon", "sport_icon"]


def sport_icon(sport_type: str | None) -> str:
    """A sport type's icon, or a group's (sports.SPORT_GROUPS: "Running")."""
    key = sport_type or ""
    return SPORT_ICONS.get(key) or GROUP_ICONS.get(key, GENERIC)


def gear_icon(kind: str | None) -> str:
    return GEAR_ICONS.get(kind or "", "gear-other")


def preset_icon(name: str | None) -> str | None:
    return PRESET_ICONS.get(name or "")


def icon_svg(sprite_url: str, name: str) -> Markup:
    """An inline <svg> showing symbol `name` from the sprite at `sprite_url`."""
    svg = Markup('<svg class="icon" aria-hidden="true" focusable="false"><use href="{}"/></svg>')
    return svg.format(f"{sprite_url}#{name}")  # format escapes it
