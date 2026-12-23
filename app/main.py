from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.exc import DBAPIError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.errors import account_gone, invalid_request, refused_by_database
from app.api.router import build_api_router
from app.api.routes import health
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.version import get_version
from app.services.locks import AccountGoneError


class NoIndex:
    """Asks search engines not to index or follow anything (X-Robots-Tag on every response):
    a development server's pages mustn't be found in place of the real one's."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_marked(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["X-Robots-Tag"] = "noindex, nofollow"
            await send(message)

        await self.app(scope, receive, send_marked)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging()
    app = FastAPI(
        title=settings.project_name,
        version=get_version(),
        openapi_url=f"{settings.api_v1_prefix}/openapi.json",
        docs_url="/docs",
    )
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )
    if settings.environment == "development":
        app.add_middleware(NoIndex)
    if settings.metrics_enabled:
        # Imported here so nothing else (worker, migrations, CLI) loads prometheus_client.
        from app.core.metrics import Metrics, metrics_router

        metrics = Metrics(get_version())
        app.state.metrics = metrics
        # Added last, so it's the outermost middleware and times everything inside it.
        metrics.instrument(app)
        app.include_router(metrics_router(metrics))
    # The web app's own (web/__init__.py) takes its place when it's on, and calls it for the API.
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(DBAPIError, refused_by_database)
    app.add_exception_handler(AccountGoneError, account_gone)
    app.include_router(health.router)
    app.include_router(build_api_router(), prefix=settings.api_v1_prefix)
    # Whether the web app's pages are here: GET /client-config tells the phone app.
    app.state.web_app = settings.web_enabled
    if settings.web_enabled:
        from app.web import mount

        mount(app, settings)
    return app


app = create_app()
