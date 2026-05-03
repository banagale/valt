"""Unit tests for plan limit enforcement, including the SELF_HOSTED bypass."""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from valt.server.config import get_settings
from valt.server.services.plan_limits import check_push_limits


def _set_self_hosted(value: bool) -> None:
    os.environ["SELF_HOSTED"] = "true" if value else "false"
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_self_hosted_bypasses_entry_limit() -> None:
    """When SELF_HOSTED=true, plan caps are not enforced.

    Regression: previously a self-hosted instance still rejected pushes
    that exceeded the free-tier 1,000-entry cap, even though the operator
    is running on their own hardware. SELF_HOSTED=true must short-circuit
    all plan checks.
    """
    _set_self_hosted(True)
    try:
        # The DB session should never be touched in self-hosted mode.
        db = MagicMock()
        db.execute = AsyncMock()

        # entry_count well above the free-tier cap (1,000).
        await check_push_limits(
            db=db,
            tenant_id="any-tenant",
            schema_name="tenant_test",
            entry_count=10_000,
            batch_producers={"bloon"},
        )

        # Bypass means we never queried the DB.
        db.execute.assert_not_called()
    finally:
        _set_self_hosted(False)


@pytest.mark.asyncio
async def test_hosted_mode_still_enforces() -> None:
    """When SELF_HOSTED=false (default), the entry-count limit is enforced.

    This guards against accidentally short-circuiting plan checks on the
    hosted SaaS tier.
    """
    _set_self_hosted(False)
    try:
        # Build a tenant that already has 999 entries on the free plan.
        tenant = MagicMock()
        tenant.entry_count = 999
        tenant.storage_bytes = 0
        tenant.plan = "free"

        scalar = MagicMock()
        scalar.scalar_one_or_none = MagicMock(return_value=tenant)

        db = MagicMock()
        db.execute = AsyncMock(return_value=scalar)

        # Pushing 100 more would put them at 1099, over the 1,000 cap.
        with pytest.raises(Exception) as exc_info:
            await check_push_limits(
                db=db,
                tenant_id="any-tenant",
                schema_name="tenant_test",
                entry_count=100,
                batch_producers={"bloon"},
            )

        # The HTTPException should carry the structured plan_limit_exceeded detail.
        detail = getattr(exc_info.value, "detail", None)
        assert isinstance(detail, dict)
        assert detail.get("error") == "plan_limit_exceeded"
        assert detail.get("limit") == "entries"
    finally:
        _set_self_hosted(False)
