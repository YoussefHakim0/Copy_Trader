import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis import RedisError

from app.api.auth import router as auth_router
from app.api.health import router as health_router
from app.api.middleware import ProtectionMiddleware
from app.api.orders import router as orders_router
from app.core.config import Settings, get_settings
from app.core.logging_setup import setup_logging
from app.core.passwords import warm_up

logger = logging.getLogger("app")

CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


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


async def invalid_input(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Say what is wrong, but never repeat the input: it may contain a password."""
    errors = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


async def redis_down(_request: Request, exc: RedisError) -> JSONResponse:
    """Without Redis we can't check limits or sessions, so nobody gets in."""
    logger.error("Redis error: %s", type(exc).__name__)
    return JSONResponse({"detail": "service unavailable"}, status_code=503)


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    warm_up()
    yield


def create_app(settings: Settings) -> FastAPI:
    """Build the app. No CORS here on purpose: other websites get no access."""
    is_prod = settings.app_env == "prod"
    app = FastAPI(
        title=settings.app_name,
        docs_url=None if is_prod else "/docs",
        redoc_url=None,
        openapi_url=None if is_prod else "/openapi.json",
        lifespan=lifespan,
    )
    app.middleware("http")(require_csrf_header)
    app.add_middleware(ProtectionMiddleware, hsts=is_prod)  # added last = runs first
    app.add_exception_handler(RequestValidationError, invalid_input)
    app.add_exception_handler(RedisError, redis_down)
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(orders_router)
    return app


settings = get_settings()  # fails fast at startup if config is invalid
setup_logging()  # from here on, every log line is redacted
app = create_app(settings)
logger.info("Trade Copier starting (env=%s)", settings.app_env)
