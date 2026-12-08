from fastapi import APIRouter

from app.api.routes import activities, auth, gear, jobs, strava, strava_webhook, users
from app.core.config import get_settings


def build_api_router() -> APIRouter:
    router = APIRouter()
    router.include_router(auth.router)
    router.include_router(users.router)
    router.include_router(activities.router)
    router.include_router(gear.router)
    router.include_router(strava.router)
    router.include_router(jobs.router)
    if get_settings().strava_webhook_enabled:
        router.include_router(strava_webhook.router)
    return router
