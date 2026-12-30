"""Health checks. These work without a login, so they must not reveal anything useful."""

import logging

from fastapi import APIRouter, Response
from sqlalchemy import text

from app.api.deps import SettingsDep
from app.core.db import get_engine
from app.core.redis_client import get_redis

logger = logging.getLogger("app")
router = APIRouter(prefix="/health", tags=["health"])


@router.get("")
def health(settings: SettingsDep) -> dict[str, str]:
    """Is the API process alive?"""
    return {"status": "ok", "env": settings.app_env}


@router.get("/ready")
def ready(response: Response) -> dict[str, str]:
    """Can the API reach the database and Redis? Returns 503 if not."""
    checks = {"database": "ok", "redis": "ok"}

    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:
        checks["database"] = "down"
        logger.warning("Database readiness check failed: %s", type(exc).__name__)

    try:
        get_redis().ping()
    except Exception as exc:
        checks["redis"] = "down"
        logger.warning("Redis readiness check failed: %s", type(exc).__name__)

    if "down" in checks.values():
        response.status_code = 503
    return checks
