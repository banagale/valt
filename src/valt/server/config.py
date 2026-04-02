from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Valt server configuration via environment variables."""

    DATABASE_URL: str = "postgresql+asyncpg://valt:valt@localhost:5432/valt"
    API_SECRET_KEY: str = "dev-secret-change-me"
    ENABLE_REGISTRATION: bool = False
    ENABLE_DOCS: bool = False
    SELF_HOSTED: bool = False
    ALLOWED_ORIGINS: str = "http://localhost:3000"
    LOG_LEVEL: str = "info"
    LOG_FORMAT: str = "text"
    JWT_TOKEN_EXPIRE_HOURS: int = 24
    JWT_ALGORITHM: str = "HS256"
    SESSION_COOKIE_SECURE: bool = True
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    SENTRY_DSN: str = ""
    ERROR_MONITORING_ENABLED: bool = False

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
