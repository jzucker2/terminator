"""`names.sql_tidy`: `names.tidy` in SQL, for the `missing=preset` filter, which compares an
activity's stored name (Strava's, untidied) with tidied presets."""

import sys
from collections.abc import Callable

import pytest
from sqlalchemy import literal
from sqlmodel import select

from app.core.db import sync_session
from app.services import names
from tests.test_rename import FAMILY, SCOTLAND, SCOTLAND_VS


def _ranges(wanted: Callable[[str], bool]) -> str:
    """The code points `wanted` accepts, as a Postgres regex bracket's contents."""
    parts: list[str] = []
    start: int | None = None

    def esc(cp: int) -> str:
        return f"\\u{cp:04X}" if cp <= 0xFFFF else f"\\U{cp:08X}"

    for cp in range(sys.maxunicode + 2):
        hit = cp <= sys.maxunicode and not 0xD800 <= cp <= 0xDFFF and wanted(chr(cp))
        if hit and start is None:
            start = cp
        elif not hit and start is not None:
            end = cp - 1
            parts.append(esc(start) if start == end else f"{esc(start)}-{esc(end)}")
            start = None
    return "".join(parts)


@pytest.mark.no_database
@pytest.mark.parametrize(
    ("written", "wanted"),
    [
        (names.SQL_CONTROL, names._control),
        (names.SQL_SPACE, str.isspace),
        (names.SQL_INVISIBLE, lambda c: names._invisible(c) and not names._tag(c)),
    ],
)
def test_the_sql_classes_are_pythons_unicode(written, wanted):
    """Written out in names.py (building them takes most of a second); a Python with newer
    Unicode tables changes them: paste the value this prints."""
    built = _ranges(wanted)
    assert written == built, f"new value: r{built!r}"


@pytest.mark.parametrize(
    "name",
    [
        "Leg Day",
        "  Leg   Day  ",
        "Leg Day\n",
        "Leg\tDay",
        "Leg\u00a0Day",  # a no-break space: whitespace to Python's split
        "\u3000Leg Day\u2028",
        "\ufeffLeg Day\u200b",
        "Leg Day \u200b ",
        "Leg\x07 Day\x1b",  # control characters, anywhere (Postgres text holds no NUL)
        "Leg\u200bDay",  # inside: kept
        f"{FAMILY} Leg Day",
        f"Leg Day {SCOTLAND}",
        f"Leg Day {SCOTLAND}\u200b ",
        f"Leg Day {SCOTLAND_VS}",
        "Leg Day\u202c\u2069\u200f",
        "\u2067Leg Day",
        "\u00adLeg Day\U0001d173",  # a soft hyphen, a musical format character
        "\u200b",
        "\u202e\u2066\u061c",
        "",
    ],
)
def test_sql_tidy_tidies_as_python_does(name):
    with sync_session() as s:
        tidied = s.exec(select(names.sql_tidy(literal(name)))).one()
    assert tidied == names.tidy(name)


def test_the_one_difference_is_stray_tags():
    """Tag characters at the end that follow no flag: tidy drops them, SQL keeps them (nobody
    types them; a flag's own tags must stay)."""
    name = "Leg Day \U000e0067\U000e007f"
    with sync_session() as s:
        tidied = s.exec(select(names.sql_tidy(literal(name)))).one()
    assert names.tidy(name) == "Leg Day" and tidied == name
