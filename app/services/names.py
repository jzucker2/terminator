"""Tidying names people type (activity renames, name presets), shared by the API and the GUI."""

# Invisible characters that are only ever padding, trimmed from a name's ends with whitespace:
# zero-width space, non-joiner and joiner, word joiner, byte-order mark, soft hyphen, and the
# left-to-right and right-to-left marks. Other format characters are kept: the tag characters
# that end a subdivision flag emoji (Scotland's, Wales's) are format characters too.
PADDING = frozenset("​‌‍⁠﻿­‎‏")


def _control(char: str) -> bool:
    """A control character other than whitespace (NUL, BEL, DEL, ...)."""
    return not char.isspace() and (char < " " or "\x7f" <= char <= "\x9f")


def tidy(name: str) -> str:
    """Single spaces, no line breaks, no control characters, no padding: whitespace and the
    invisible PADDING characters are trimmed from both ends, so a name with nothing visible
    comes out "" (refused as blank). Inside, they're kept: a zero-width joiner holds an emoji
    such as a family together."""
    kept = "".join(c for c in name if not _control(c))
    tidied = " ".join(kept.split())
    start, end = 0, len(tidied)
    while start < end and (tidied[start].isspace() or tidied[start] in PADDING):
        start += 1
    while end > start and (tidied[end - 1].isspace() or tidied[end - 1] in PADDING):
        end -= 1
    return tidied[start:end]
