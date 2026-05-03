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
