from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.router import build_api_router
from app.api.routes import health
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.version import get_version


def create_app() -> FastAPI:
    settings = get_settings()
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
    app.include_router(health.router)
    app.include_router(build_api_router(), prefix=settings.api_v1_prefix)
    return app


app = create_app()
