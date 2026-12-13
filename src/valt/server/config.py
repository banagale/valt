from __future__ import annotations

from functools import lru_cache

from pydantic import PositiveInt
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Valt server configuration via environment variables."""

    DATABASE_URL: str = "postgresql+asyncpg://valt:valt@localhost:5432/valt"
    # No usable default: validate_secret_key() rejects this at startup.
    API_SECRET_KEY: str = ""
    # Registration is open until the first account exists; true keeps it open.
    REGISTRATION_ENABLED: bool = False
    ENABLE_DOCS: bool = False
    ALLOWED_ORIGINS: str = "http://localhost:3000"
    LOG_LEVEL: str = "info"
    LOG_FORMAT: str = "text"
    JWT_TOKEN_EXPIRE_HOURS: int = 24
    SESSION_COOKIE_SECURE: bool = True
    SENTRY_DSN: str = ""
    ERROR_MONITORING_ENABLED: bool = False
    SYNC_MAX_REQUEST_BYTES: PositiveInt = 10_485_760
    SYNC_MAX_BATCH_SIZE: PositiveInt = 1_000
    SYNC_MAX_CONTENT_BYTES: PositiveInt = 1_048_576
    SYNC_MAX_METADATA_BYTES: PositiveInt = 65_536

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


MIN_SECRET_KEY_LENGTH = 32

# Values that have shipped in this repo (old default, .env.example). They are
# public, so a JWT signed with one can be forged by anyone.
PLACEHOLDER_SECRET_KEYS = frozenset({"dev-secret-change-me", "change-me-in-production"})


def validate_secret_key(secret: str) -> None:
    """Raise RuntimeError unless API_SECRET_KEY is safe to sign sessions with."""
    hint = "Set API_SECRET_KEY to a random value, e.g. `openssl rand -hex 32`."
    if not secret.strip():
        raise RuntimeError(f"API_SECRET_KEY is not set. {hint}")
    if secret.strip() in PLACEHOLDER_SECRET_KEYS:
        raise RuntimeError(f"API_SECRET_KEY is a known placeholder value. {hint}")
    if len(secret) < MIN_SECRET_KEY_LENGTH:
        raise RuntimeError(
            f"API_SECRET_KEY is too short ({len(secret)} characters, minimum {MIN_SECRET_KEY_LENGTH}). {hint}"
        )


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
