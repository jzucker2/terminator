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
    used = {
        *icons.SPORT_ICONS.values(),
        *icons.GEAR_ICONS.values(),
        *icons.PRESET_ICONS.values(),
        icons.GENERIC,
    }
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


def test_the_default_presets_have_icons_and_others_none():
    from app.services.presets import DEFAULT_PRESETS

    assert set(icons.PRESET_ICONS) == {n for names in DEFAULT_PRESETS.values() for n in names}
    assert icons.preset_icon("Leg Day") == "squat"
    assert icons.preset_icon("Tempo run") is None and icons.preset_icon(None) is None


async def test_rename_dialog_shows_the_presets_icons(client):
    await signup(client)
    _add_activity(1, "2026-12-08T12:00:00+00:00", "Workout", 40)
    page = (await client.get("/activities")).text
    activity_id = re.search(r'href="/activities/([0-9a-f-]{36})"', page)
    assert activity_id
    dialog = (await client.get(f"/activities/{activity_id.group(1)}/rename")).text
    chips = re.findall(r'<button type="submit" name="preset"[^>]*>(.*?)</button>', dialog)
    assert [(_shown(c), c.rsplit(">", 1)[-1]) for c in chips] == [
        (["plank"], "Planks &amp; Abs"),
        (["curl"], "Back &amp; Bis"),
        (["bench"], "Chest &amp; Tris"),
        (["squat"], "Leg Day"),
        (["stretch"], "Post Run Stretch"),
    ]


async def test_activities_named_like_a_preset_show_its_icon(client, clock):
    """Named on Strava or here, renamed with the preset or not: the name is enough."""
    from datetime import UTC, datetime

    from sqlmodel import select

    from app.core.db import sync_session
    from app.models import StravaActivity

    clock(datetime(2026, 12, 9, 12, tzinfo=UTC))
    await signup(client)
    _add_activity(1, "2026-12-08T12:00:00+00:00", "Workout", 40)
    _add_activity(2, "2026-12-08T13:00:00+00:00", "Workout", 20)
    with sync_session() as s:
        for a in s.exec(select(StravaActivity)).all():
            a.name = "Leg Day" if a.strava_id == 1 else "Tempo"
            s.add(a)
        s.commit()

    for path in ("/activities", "/"):
        page = (await client.get(path)).text
        rows = page.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
        cell = r'<td>((?:<svg.*?</svg>)?)<a href="/activities/[^"]+">([^<]+)</a>'
        names = re.findall(cell, rows)
        assert [(_shown(icon), name) for icon, name in names] == [
            ([], "Tempo"),
            (["squat"], "Leg Day"),
        ], path
        activity = re.search(r'<a href="/activities/([0-9a-f-]{36})">Leg Day</a>', rows)
    assert activity
    page = (await client.get(f"/activities/{activity.group(1)}")).text
    assert _shown(page.split("<h1>", 1)[1].split("</h1>", 1)[0]) == ["squat"]


async def test_preset_settings_show_the_sport_s_icon(client):
    await signup(client)
    page = (await client.get("/settings")).text
    form = page.split('<input type="hidden" name="sport" value="Workout">', 1)[1]
    label = form.split("<textarea", 1)[0]
    assert _shown(label) == ["workout"] and "</svg>Workout</span>" in label
