import logging
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis import RedisError
from sqlalchemy import text

from app.api.auth import router as auth_router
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

app.include_router(auth_router)

CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def require_csrf_header(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Block requests made by other websites: they can't add this custom header."""
    if (
        request.method in CHANGING_METHODS
        and request.headers.get("X-Requested-With") != "copier"
    ):
        return JSONResponse({"detail": "missing X-Requested-With header"}, status_code=403)
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def invalid_input(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Say what is wrong, but never repeat the input: it may contain a password."""
    errors = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


@app.exception_handler(RedisError)
async def redis_down(_request: Request, exc: RedisError) -> JSONResponse:
    """Without Redis we can't check limits or sessions, so nobody gets in."""
    logger.error("Redis error: %s", type(exc).__name__)
    return JSONResponse({"detail": "service unavailable"}, status_code=503)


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