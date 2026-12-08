"""The web GUI. Mounted by create_app when WEB_ENABLED (see `mount`)."""

from fastapi import FastAPI, Request
from fastapi.exception_handlers import (
    http_exception_handler,
    request_validation_exception_handler,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from app.core.config import Settings
from app.web.routes import STATIC_DIR, error_page, router
from app.web.session import LoginRequired, login_redirect

# Paths that belong to the API and other machine endpoints: their errors stay JSON.
NOT_GUI = ("/docs", "/redoc", "/health", "/metrics", "/version", "/static")


def _is_gui(request: Request, settings: Settings) -> bool:
    path = request.url.path
    if path.startswith((settings.api_v1_prefix, *NOT_GUI)):
        return False
    return "text/html" in request.headers.get("accept", "")


def mount(app: FastAPI, settings: Settings) -> None:
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    app.include_router(router)

    async def on_login_required(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, LoginRequired)
        return login_redirect(request, exc)

    async def on_http_error(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, HTTPException)
        if _is_gui(request, settings) and exc.status_code >= 400:
            return error_page(request, exc.status_code, str(exc.detail))
        return await http_exception_handler(request, exc)

    async def on_invalid(request: Request, exc: Exception) -> Response:
        assert isinstance(exc, RequestValidationError)
        if _is_gui(request, settings):
            return error_page(request, 400, "Some of the values in that request aren't valid.")
        return await request_validation_exception_handler(request, exc)

    app.add_exception_handler(LoginRequired, on_login_required)
    app.add_exception_handler(HTTPException, on_http_error)
    app.add_exception_handler(RequestValidationError, on_invalid)
