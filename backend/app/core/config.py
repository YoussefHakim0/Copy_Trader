"""Application settings, loaded from environment variables or backend/.env.

The app refuses to start if a required secret is missing or invalid.
Secrets use SecretStr, so they never show up in logs, repr() or error messages.
"""

import base64
import binascii
from functools import lru_cache
from typing import Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PLACEHOLDERS = ("change-me", "changeme")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,  # never echo secret values in validation errors
    )

    # General
    # Required: forgetting it on the real server must not silently mean "dev"
    app_env: Literal["dev", "test", "prod"]
    app_name: str = "Trade Copier"

    # Infrastructure
    database_url: SecretStr
    redis_url: SecretStr

    # Security
    session_secret: SecretStr  # keys the fingerprints of session tokens in Redis
    master_key: SecretStr  # base64, 32 bytes; encrypts broker secrets (step 6)
    session_idle_minutes: int = Field(default=30, ge=5, le=240)
    login_max_attempts: int = Field(default=5, ge=3, le=20)
    login_lockout_minutes: int = Field(default=15, ge=1, le=1440)
    login_ip_max_attempts: int = Field(default=10, ge=3, le=100)  # per IP address
    login_ip_window_minutes: int = Field(default=15, ge=1, le=1440)
    cookie_secure: bool = True  # send the session cookie over HTTPS only

    # Copier: older orders are never sent (again), because the market has moved on
    order_max_age_seconds: int = Field(default=30, ge=5, le=300)

    # Off: orders are only possible on demo accounts. On means REAL MONEY
    allow_live_trading: bool = False

    # Alerts (optional, step 42)
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    @field_validator("database_url", "redis_url", "session_secret", "master_key")
    @classmethod
    def no_placeholders(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value().strip().lower()
        if not raw:
            raise ValueError("must not be empty")
        if any(p in raw for p in PLACEHOLDERS):
            raise ValueError("still contains a placeholder; set a real value")
        return v

    @field_validator("database_url")
    @classmethod
    def database_url_scheme(cls, v: SecretStr) -> SecretStr:
        if not v.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("must start with postgresql+psycopg://")
        return v

    @field_validator("session_secret")
    @classmethod
    def session_secret_length(cls, v: SecretStr) -> SecretStr:
        if len(v.get_secret_value()) < 32:
            raise ValueError("must be at least 32 characters")
        return v

    @field_validator("master_key")
    @classmethod
    def master_key_is_256_bit(cls, v: SecretStr) -> SecretStr:
        try:
            key = base64.b64decode(v.get_secret_value(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("must be valid base64") from exc
        if len(key) != 32:
            raise ValueError("must decode to exactly 32 bytes (256 bits)")
        return v

    @model_validator(mode="after")
    def prod_needs_secure_cookie(self) -> Self:
        if self.app_env == "prod" and not self.cookie_secure:
            raise ValueError("COOKIE_SECURE must be true in prod")
        return self

    def master_key_bytes(self) -> bytes:
        return base64.b64decode(self.master_key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]