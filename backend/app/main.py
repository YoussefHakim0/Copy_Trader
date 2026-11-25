from fastapi import FastAPI, Response
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import get_engine
from app.core.redis_client import get_redis

settings = get_settings()  # fails fast at startup if config is invalid

app = FastAPI(
    title=settings.app_name,
    docs_url=None if settings.app_env == "prod" else "/docs",
    redoc_url=None,
    openapi_url=None if settings.app_env == "prod" else "/openapi.json",
)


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
    except Exception:
        checks["database"] = "down"  # no error details: they can contain hostnames

    try:
        get_redis().ping()
    except Exception:
        checks["redis"] = "down"

    if "down" in checks.values():
        response.status_code = 503
    return checks