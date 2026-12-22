"""Tidying names people type (activity renames, name presets), shared by the API and the GUI."""

import unicodedata

from sqlalchemy import ColumnElement, func

BLACK_FLAG = "\U0001f3f4"  # starts a subdivision flag (Scotland's, Wales's): then tag characters
VARIATION_SELECTOR = "\ufe0f"  # "show as emoji", sometimes between the black flag and its tags


def _tag(char: str) -> bool:
    """A tag character (U+E0020 to U+E007F), which ends a subdivision flag emoji."""
    return "\U000e0020" <= char <= "\U000e007f"


def _invisible(char: str) -> bool:
    """Whitespace or a format character (zero-width spaces, joiners, byte-order marks, bidi
    marks, overrides and isolates, ...): nothing a reader sees."""
    return char.isspace() or unicodedata.category(char) == "Cf"


def _control(char: str) -> bool:
    """A control character other than whitespace (NUL, BEL, DEL, ...)."""
    return not char.isspace() and unicodedata.category(char) == "Cc"


def tidy(name: str) -> str:
    """Single spaces, no line breaks, no control characters, and nothing invisible at either
    end (whitespace and format characters such as zero-width spaces and bidi marks), so a name
    with nothing visible comes out "" (refused as blank). Inside, they're kept: a zero-width
    joiner holds an emoji such as a family together. The tag characters ending a flag emoji
    are format characters too: they stay when they follow the flag they belong to (with or
    without a variation selector between)."""
    kept = "".join(c for c in name if not _control(c))
    tidied = " ".join(kept.split())
    start, end = 0, len(tidied)
    while start < end and _invisible(tidied[start]):
        start += 1
    while end > start:
        if _tag(tidied[end - 1]):
            run = end
            while run > start and _tag(tidied[run - 1]):
                run -= 1
            flag = run - 1
            if flag > start and tidied[flag] == VARIATION_SELECTOR:
                flag -= 1  # some keyboards put one between the flag and its tags
            if flag >= start and tidied[flag] == BLACK_FLAG:
                break  # a flag's own tags
            end = run  # tags with no flag: invisible
        elif _invisible(tidied[end - 1]):
            end -= 1
        else:
            break
    return tidied[start:end]


def tidy_text(text: str) -> str | None:
    """Text over several lines (a note, a description): plain line breaks, no control
    characters (Postgres refuses a NUL), and None when nothing is left."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n")
    return (
        "".join(c for c in lines if c in "\n\t" or unicodedata.category(c) != "Cc").strip() or None
    )


# tidy's character classes, for SQL (`sql_tidy`), as a regex bracket's contents in Postgres's
# syntax: control characters (`_control`), whitespace (`str.isspace`) and what's invisible at
# an end (`_invisible`, less a flag's tag characters, which SQL keeps: tidy drops only tags that
# follow no flag, which nobody types). Written out from Python's Unicode tables, since building
# them takes most of a second; tests/test_names.py builds them again and fails if they differ
# (a newer Python's Unicode), printing the new ones.
SQL_CONTROL = r"\u0000-\u0008\u000E-\u001B\u007F-\u0084\u0086-\u009F"
SQL_SPACE = (
    r"\u0009-\u000D\u001C-\u0020\u0085\u00A0\u1680\u2000-\u200A\u2028-\u2029\u202F"
    r"\u205F\u3000"
)
SQL_INVISIBLE = (
    r"\u0009-\u000D\u001C-\u0020\u0085\u00A0\u00AD\u0600-\u0605\u061C\u06DD\u070F"
    r"\u0890-\u0891\u08E2\u1680\u180E\u2000-\u200F\u2028-\u202F\u205F-\u2064"
    r"\u2066-\u206F\u3000\uFEFF\uFFF9-\uFFFB\U000110BD\U000110CD\U00013430-\U0001343F"
    r"\U0001BCA0-\U0001BCA3\U0001D173-\U0001D17A\U000E0001"
)


def sql_tidy(name: ColumnElement[str]) -> ColumnElement[str]:
    """`tidy` in SQL, for comparing stored names (an activity's, from Strava) with tidied ones
    in a query: no control characters, single spaces, nothing invisible at either end. The
    same character classes, from Python's Unicode tables; tests check the two agree."""
    kept = func.regexp_replace(name, f"[{SQL_CONTROL}]", "", "g")
    spaced = func.regexp_replace(kept, f"[{SQL_SPACE}]+", " ", "g")
    return func.regexp_replace(spaced, f"^[{SQL_INVISIBLE}]+|[{SQL_INVISIBLE}]+$", "", "g")
