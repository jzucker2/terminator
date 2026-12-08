from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import build_api_router
from app.api.routes import health
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.core.version import get_version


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
    if settings.metrics_enabled:
        # Imported here so nothing else (worker, migrations, CLI) loads prometheus_client.
        from app.core.metrics import Metrics, metrics_router

        metrics = Metrics(get_version())
        app.state.metrics = metrics
        # Added last, so it's the outermost middleware and times everything inside it.
        metrics.instrument(app)
        app.include_router(metrics_router(metrics))
    app.include_router(health.router)
    app.include_router(build_api_router(), prefix=settings.api_v1_prefix)
    if settings.web_enabled:
        from app.web import mount

        mount(app, settings)
    return app


app = create_app()
