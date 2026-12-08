"""Browser sessions and CSRF protection for the web GUI.

The JSON API takes `Authorization: Bearer` tokens; browsers don't send those by themselves,
so the GUI logs in with a cookie instead:

- `terminator_session`: a signed JWT of type "web_session" (so an API token can't be used
  as one, or the reverse). httpOnly, SameSite=Lax, and Secure when SECURE_COOKIES=true.
  It lasts REFRESH_TOKEN_EXPIRE_DAYS. Logging out deletes it.
- `terminator_csrf`: a random token every page embeds in its forms (field `csrf`) and in an
  `X-CSRF-Token` header for HTMX requests. Every POST must send it back, matching the
  cookie. Another site can make a browser send our cookies, but can't read them to forge
  the matching field ("double submit"). SameSite=Lax blocks most such requests anyway.
"""

import hmac
import secrets
from datetime import timedelta
from typing import Annotated
from urllib.parse import quote

from fastapi import Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse

from app.api.deps import SessionDep
from app.core.config import get_settings
from app.core.security import InvalidTokenError, create_token, decode_claims
from app.core.urls import safe_path
from app.models import User

SESSION_COOKIE = "terminator_session"
CSRF_COOKIE = "terminator_csrf"
CSRF_FIELD = "csrf"
CSRF_HEADER = "X-CSRF-Token"


def _secure() -> bool:
    return get_settings().secure_cookies


def start_session(response: Response, user: User) -> None:
    days = get_settings().refresh_token_expire_days
    token = create_token(user.id, "web_session", timedelta(days=days), user.session_epoch)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=days * 24 * 3600,
        httponly=True,
        secure=_secure(),
        samesite="lax",
    )
    # A fresh CSRF token for the new session.
    set_csrf_cookie(response, new_csrf_token())


def end_session(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=_secure(), samesite="lax")
    set_csrf_cookie(response, new_csrf_token())


def new_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def set_csrf_cookie(response: Response, token: str) -> None:
    response.set_cookie(CSRF_COOKIE, token, httponly=True, secure=_secure(), samesite="lax")


def csrf_token(request: Request) -> tuple[str, bool]:
    """The request's CSRF token, and whether it's new (so the response must set the cookie)."""
    existing = request.cookies.get(CSRF_COOKIE)
    if existing:
        return existing, False
    return new_csrf_token(), True


async def check_csrf(request: Request) -> None:
    """Dependency for every state-changing route: the form field or header must match."""
    expected = request.cookies.get(CSRF_COOKIE, "")
    sent = request.headers.get(CSRF_HEADER)
    if sent is None:
        form = await request.form()
        value = form.get(CSRF_FIELD)
        sent = value if isinstance(value, str) else ""
    if not expected or not hmac.compare_digest(expected.encode(), sent.encode()):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Invalid or missing CSRF token")


CSRFChecked = Depends(check_csrf)


async def optional_user(request: Request, session: SessionDep) -> User | None:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    try:
        claims = decode_claims(token, "web_session")
    except InvalidTokenError:
        return None
    user = await session.get(User, claims.user_id)
    if user is None or not user.is_active or not claims.current_for(user.session_epoch):
        return None
    return user


class LoginRequired(Exception):  # noqa: N818  (control flow, not an error)
    """Raised for pages that need a login; turned into a redirect to /login."""

    def __init__(self, next_path: str) -> None:
        self.next_path = next_path


async def required_user(
    request: Request, user: Annotated[User | None, Depends(optional_user)]
) -> User:
    if user is None:
        path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise LoginRequired(path)
    return user


async def required_superuser(user: Annotated[User, Depends(required_user)]) -> User:
    if not user.is_superuser:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Requires a superuser")
    return user


OptionalUser = Annotated[User | None, Depends(optional_user)]
WebUser = Annotated[User, Depends(required_user)]
WebSuperuser = Annotated[User, Depends(required_superuser)]


def safe_next(value: str | None, default: str = "/") -> str:
    """Only follow `next` to a path on this site: never another host (open redirect)."""
    return safe_path(value, default)


def login_redirect(request: Request, exc: LoginRequired) -> Response:
    target = f"/login?next={quote(exc.next_path, safe='')}"
    if request.headers.get("HX-Request"):
        # HTMX would swap the login page into a fragment; make it navigate instead.
        return Response(status_code=status.HTTP_200_OK, headers={"HX-Redirect": target})
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
