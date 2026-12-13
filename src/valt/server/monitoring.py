"""Optional Sentry error monitoring."""

from __future__ import annotations

import logging

from valt.server.config import get_settings

logger = logging.getLogger(__name__)


def init_sentry() -> None:
    """Initialize Sentry if configured."""
    settings = get_settings()
    if not settings.ERROR_MONITORING_ENABLED or not settings.SENTRY_DSN:
        return

    try:
        import sentry_sdk

        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            traces_sample_rate=0.1,
            send_default_pii=False,
        )
        logger.info("Sentry initialized")
    except ImportError:
        logger.warning("sentry-sdk not installed, error monitoring disabled")
