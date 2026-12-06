from fastapi import APIRouter, Response, status
from sqlalchemy import text

from app.api.deps import QueueDep, SessionDep

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def live() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/health/ready")
async def ready(session: SessionDep, queue: QueueDep, response: Response) -> dict[str, str]:
    checks = {"database": "ok", "redis": "ok"}
    try:
        await session.exec(text("SELECT 1"))  # type: ignore[call-overload]
    except Exception:  # noqa: BLE001
        checks["database"] = "error"
    try:
        queue.connection.ping()
    except Exception:  # noqa: BLE001
        checks["redis"] = "error"
    if "error" in checks.values():
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return checks
