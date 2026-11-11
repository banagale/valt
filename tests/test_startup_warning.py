"""Tests for the lifespan startup warning that detects HTTP+Secure mismatch.

The warning catches the silent-cookie footgun before users see it: if
SESSION_COOKIE_SECURE=true and ALLOWED_ORIGINS contains an http:// origin,
log a WARNING. A regression here would re-enable the silent failure mode.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI

from valt.server.config import get_settings


@asynccontextmanager
async def _run_lifespan(app: FastAPI):
    """Drive a FastAPI app through its lifespan (startup → yield → shutdown).

    FastAPI doesn't expose lifespan execution directly without a real
    ASGI runner; we wrap the registered lifespan function to drive it
    in-process.
    """
    # The lifespan generator is in app.router.lifespan_context.
    cm = app.router.lifespan_context(app)
    await cm.__aenter__()
    try:
        yield
    finally:
        await cm.__aexit__(None, None, None)


@pytest.mark.asyncio
async def test_startup_warns_when_secure_cookie_with_http_origin(caplog: pytest.LogCaptureFixture) -> None:
    """SESSION_COOKIE_SECURE=true + http:// origin → WARNING is emitted."""
    os.environ["SESSION_COOKIE_SECURE"] = "true"
    os.environ["ALLOWED_ORIGINS"] = "http://valt.example.lan:8443,https://example.com"
    get_settings.cache_clear()

    from valt.server.main import create_app

    app = create_app()
    with caplog.at_level(logging.WARNING, logger="valt.server.main"):
        async with _run_lifespan(app):
            pass

    matching = [r for r in caplog.records
                if "SESSION_COOKIE_SECURE=true" in r.getMessage()
                and "http://valt.example.lan:8443" in r.getMessage()]
    assert matching, (
        f"expected WARNING about HTTP origin + Secure cookie; got log records: "
        f"{[r.getMessage() for r in caplog.records]}"
    )


@pytest.mark.asyncio
async def test_startup_silent_when_secure_cookie_with_only_https_origins(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """SESSION_COOKIE_SECURE=true + only https:// origins → no warning."""
    os.environ["SESSION_COOKIE_SECURE"] = "true"
    os.environ["ALLOWED_ORIGINS"] = "https://valt.example.com,https://app.example.com"
    get_settings.cache_clear()

    from valt.server.main import create_app

    app = create_app()
    with caplog.at_level(logging.WARNING, logger="valt.server.main"):
        async with _run_lifespan(app):
            pass

    matching = [r for r in caplog.records
                if "SESSION_COOKIE_SECURE=true" in r.getMessage()]
    assert not matching, (
        f"expected NO mismatch warning for HTTPS-only origins; got: "
        f"{[r.getMessage() for r in matching]}"
    )


@pytest.mark.asyncio
async def test_startup_silent_when_secure_cookie_disabled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """SESSION_COOKIE_SECURE=false → no warning even with http origin."""
    os.environ["SESSION_COOKIE_SECURE"] = "false"
    os.environ["ALLOWED_ORIGINS"] = "http://valt.example.lan:8443"
    get_settings.cache_clear()

    from valt.server.main import create_app

    app = create_app()
    with caplog.at_level(logging.WARNING, logger="valt.server.main"):
        async with _run_lifespan(app):
            pass

    matching = [r for r in caplog.records
                if "SESSION_COOKIE_SECURE=true" in r.getMessage()]
    assert not matching


# ---------------------------------------------------------------------------
# API_SECRET_KEY fail-fast: the app must refuse to start with a JWT signing
# key that is missing, short, or publicly known.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("secret", "fragment"),
    [
        ("", "not set"),
        ("   ", "not set"),
        ("dev-secret-change-me", "placeholder"),
        ("change-me-in-production", "placeholder"),
        ("a" * 31, "too short"),
    ],
)
def test_create_app_refuses_unsafe_secret(
    monkeypatch: pytest.MonkeyPatch, secret: str, fragment: str
) -> None:
    monkeypatch.setenv("API_SECRET_KEY", secret)
    get_settings.cache_clear()

    from valt.server.main import create_app

    with pytest.raises(RuntimeError, match="API_SECRET_KEY") as excinfo:
        create_app()
    assert fragment in str(excinfo.value)
    get_settings.cache_clear()


def test_create_app_refuses_when_secret_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no env var at all there is no usable built-in default."""
    from valt.server.config import Settings
    from valt.server.main import create_app

    monkeypatch.delenv("API_SECRET_KEY", raising=False)
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    get_settings.cache_clear()

    with pytest.raises(RuntimeError, match="API_SECRET_KEY is not set"):
        create_app()
    get_settings.cache_clear()


def test_create_app_accepts_strong_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_SECRET_KEY", "f" * 32)
    get_settings.cache_clear()

    from valt.server.main import create_app

    assert create_app() is not None
    get_settings.cache_clear()
