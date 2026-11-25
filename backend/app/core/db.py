from functools import lru_cache

from sqlalchemy import Engine, create_engine

from app.core.config import get_settings


@lru_cache
def get_engine() -> Engine:
    settings = get_settings()
    return create_engine(
        settings.database_url.get_secret_value(),
        pool_pre_ping=True,  # detect dropped connections before using them
        pool_size=5,
        max_overflow=5,
        connect_args={"connect_timeout": 3},
    )