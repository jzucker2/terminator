"""The web app's "Open in the app" links: a page's link to the same thing in the phone app
(docs: ios-app.md, "Open in the app").

A custom scheme, `terminator://open?v=1&server=<address>&page=<path>`, rather than universal
links: it works with any server (one on a home network, one without a public domain), where
universal links need each server's domain built into the app. Safari asks before opening it.
`page` is the web app page's own path (`activities/<id>`, `injuries/<id>`, `gear/<id>`,
`measurements`, `rotation`, `totals`, `records`), which the app maps to its screen as its
`ServerPage` maps screens to pages; `server` lets it check the link is for the server it's
logged in to.
Ids only, never a token.

Shown only to users with a phone app device (`for_user`), so nobody sees a link that does
nothing. The format is the iOS app's contract, written down case by case in
`tests/app_link_cases.json` (the app copies it): bump `LINK_VERSION` for a change that could
break the app, add its cases there, and keep the docs in step.
"""

import uuid
from enum import StrEnum
from urllib.parse import urlencode

from fastapi import Request
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models import Device

LINK_VERSION = 1
# The invite link's own version (`signup_link`), bumped on its own.
SIGNUP_VERSION = 1


class Page(StrEnum):
    """The pages with a screen in the app, by their path's first part."""

    activity = "activities"
    injury = "injuries"
    gear = "gear"
    measurements = "measurements"
    rotation = "rotation"
    totals = "totals"
    records = "records"


# Pages of one thing (by its id) and pages of a list.
WITH_ID = {Page.activity, Page.injury, Page.gear}


def path(page: Page, item: str | uuid.UUID | None = None) -> str:
    """The web app page's path, without the leading slash: `activities/<id>`, `totals`."""
    if (item is None) == (page in WITH_ID):
        raise ValueError(f"{page.value}: an id {'is needed' if item is None else 'is not taken'}")
    return page.value if item is None else f"{page.value}/{item}"


def link(server: str, page: Page, item: str | uuid.UUID | None = None) -> str:
    """The page's "Open in the app" link, for the server at `server` (its address, as the
    browser reached it)."""
    query = urlencode({"v": LINK_VERSION, "server": server.rstrip("/"), "page": path(page, item)})
    return f"terminator://open?{query}"


def signup_link(server: str, code: str) -> str:
    """An invite as a link for the phone app: `terminator://signup?v=1&server=<address>&code=
    <invite code>`, which opens its sign-up with the server and code filled in (Admin shows it as
    a QR code beside the code). The code works on the web app's sign-up page too; like the code,
    the link works once, until the invite expires."""
    query = urlencode({"v": SIGNUP_VERSION, "server": server.rstrip("/"), "code": code})
    return f"terminator://signup?{query}"


async def has_app(session: AsyncSession, user_id: uuid.UUID) -> bool:
    """Whether the user has the phone app: a device logged in with it."""
    query = select(col(Device.id)).where(Device.user_id == user_id).limit(1)
    return (await session.exec(query)).first() is not None


async def for_user(
    session: AsyncSession,
    request: Request,
    user_id: uuid.UUID,
    page: Page,
    item: str | uuid.UUID | None = None,
) -> str | None:
    """The page's link for this user, or None when they have no phone app to open it in. The
    server is the address this page was reached at (behind a proxy, as it forwards it), as for
    the QR code's login link."""
    if not await has_app(session, user_id):
        return None
    return link(str(request.base_url), page, item)
