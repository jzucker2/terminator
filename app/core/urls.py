"""Checking redirect targets that come from users (`next` parameters, return cookies)."""

from urllib.parse import urlsplit


def safe_path(value: str | None, default: str = "/") -> str:
    """`value` if it's a path on this site, else `default`. Never another host.

    Browsers are lenient with Location headers: they drop tabs and newlines, and treat a
    backslash as a slash, so `/<tab>\\evil.example` becomes `//evil.example`, another site.
    So refuse any control character or backslash outright, then require exactly one leading
    slash and no scheme or host once parsed.
    """
    if not value or "\\" in value or any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        return default
    if not value.startswith("/") or value.startswith("//"):
        return default
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return default
    return value
