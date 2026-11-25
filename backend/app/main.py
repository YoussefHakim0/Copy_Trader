from fastapi import FastAPI

from app.core.config import get_settings

settings = get_settings()  # fails fast at startup if config is invalid

app = FastAPI(
    title=settings.app_name,
    # The API docs are useful in dev but are an information leak in production
    docs_url=None if settings.app_env == "prod" else "/docs",
    redoc_url=None,
    openapi_url=None if settings.app_env == "prod" else "/openapi.json",
)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "env": settings.app_env}