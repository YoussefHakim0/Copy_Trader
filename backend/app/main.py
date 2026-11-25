import logging

from fastapi import FastAPI, Response
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import get_engine
from app.core.logging_setup import setup_logging
from app.core.redis_client import get_redis

settings = get_settings()  # fails fast at startup if config is invalid
setup_logging()  # from here on, every log line is redacted
logger = logging.getLogger("app")

app = FastAPI(
    title=settings.app_name,
    docs_url=None if settings.app_env == "prod" else "/docs",
    redoc_url=None,
    openapi_url=None if settings.app_env == "prod" else "/openapi.json",
)

logger.info("Trade Copier starting (env=%s)", settings.app_env)


@app.get("/health")
def health() -> dict[str, str]:
    """Is the API process alive?"""
    return {"status": "ok", "env": settings.app_env}


@app.get("/health/ready")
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