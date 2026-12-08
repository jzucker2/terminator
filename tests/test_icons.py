"""Icons by sport type and gear kind: the sprite, the lookup and where pages show them."""

import re

from app.models.strava import GearKind
from app.services.strava import SPORT_TYPES
from app.web import icons, routes
from tests.test_web import _add_activity, signup


def _symbols() -> set[str]:
    return set(re.findall(r'<symbol id="([\w-]+)"', (routes.STATIC_DIR / "icons.svg").read_text()))


def _shown(html: str) -> list[str]:
    """The icons in some HTML, in order."""
    svg = r'<svg class="icon" aria-hidden="true" focusable="false">'
    return re.findall(svg + r'<use href="/static/icons\.svg\?v=\w+#([\w-]+)"/></svg>', html)


def test_every_icon_is_in_the_sprite_and_every_symbol_is_used():
    used = {*icons.SPORT_ICONS.values(), *icons.GEAR_ICONS.values(), icons.GENERIC}
    assert used == _symbols()


def test_sport_types_and_gear_kinds_map_to_icons():
    assert set(icons.SPORT_ICONS) <= set(SPORT_TYPES)  # only Strava's own names
    assert icons.sport_icon("TrailRun") == "run"
    assert icons.sport_icon("GravelRide") == "ride"
    assert icons.sport_icon("Pickleball") == icons.GENERIC  # no icon of its own
    assert icons.sport_icon(None) == icons.sport_icon("") == icons.GENERIC
    assert {icons.gear_icon(k) for k in GearKind} == {"shoe", "ride", "gear-other"}


def test_icons_are_hidden_from_screen_readers_and_escaped():
    html = icons.icon_svg('/x"y', "run")
    assert 'aria-hidden="true"' in html and 'focusable="false"' in html
    assert 'href="/x&#34;y#run"' in html


async def test_activity_lists_show_the_sport_s_icon(client, clock):
    from datetime import UTC, datetime

    clock(datetime(2026, 12, 9, 12, tzinfo=UTC))
    await signup(client)
    _add_activity(1, "2026-12-08T12:00:00+00:00", "WeightTraining", 40)
    _add_activity(2, "2026-12-07T12:00:00+00:00", "Pickleball", 60)

    page = (await client.get("/activities")).text
    rows = page.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    assert _shown(rows) == ["weights", "activity"]
    assert "</svg>Weight Training</span>" in rows  # the sport's name too, spaced

    home = (await client.get("/")).text
    cards = re.findall(r'<a class="card sport-card"[^>]*>\s*<h2>(.*?)</h2>', home, re.S)
    assert sorted((tuple(_shown(h)), h.rsplit(">", 1)[1].strip()) for h in cards) == [
        (("activity",), "Pickleball"),
        (("weights",), "Weight Training"),
    ]

    activity_id = re.search(r'href="/activities/([0-9a-f-]{36})"', rows)
    assert activity_id
    page = (await client.get(f"/activities/{activity_id.group(1)}")).text
    subtitle = page.split('<p class="muted">', 1)[1].split("</p>", 1)[0]
    assert _shown(subtitle) == ["weights"]
