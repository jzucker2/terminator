"""Tidying names people type (activity renames, name presets), shared by the API and the GUI."""

import unicodedata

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
