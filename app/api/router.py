from fastapi import APIRouter

from app.api.routes import (
    activities,
    admin,
    api_keys,
    apple_health,
    auth,
    bug_reports,
    changes,
    client_config,
    devices,
    exercises,
    gear,
    home,
    injuries,
    jobs,
    labels,
    rotation,
    routines,
    strava,
    strava_webhook,
    users,
    webhooks,
    workouts,
)
from app.core.config import get_settings


def build_api_router() -> APIRouter:
    router = APIRouter()
    router.include_router(auth.router)
    router.include_router(users.router)
    router.include_router(devices.router)
    router.include_router(client_config.router)
    router.include_router(labels.router)
    router.include_router(home.router)
    router.include_router(changes.router)
    router.include_router(activities.router)
    router.include_router(gear.router)
    router.include_router(rotation.router)
    router.include_router(injuries.router)
    router.include_router(exercises.router)
    router.include_router(workouts.router)
    router.include_router(routines.router)
    router.include_router(apple_health.router)
    router.include_router(bug_reports.router)
    router.include_router(strava.router)
    router.include_router(jobs.router)
    router.include_router(api_keys.router)
    router.include_router(admin.router)
    router.include_router(webhooks.router)
    if get_settings().strava_webhook_enabled:
        router.include_router(strava_webhook.router)
    return router
