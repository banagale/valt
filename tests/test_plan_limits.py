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
        scalar.one_or_none = MagicMock(return_value=tenant)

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


# ---------------------------------------------------------------------------
# Net accounting: the batch itself counts toward storage, and entries that
# already exist do not count as new.
# ---------------------------------------------------------------------------


def _hosted_db(
    *,
    entry_count: int,
    storage_bytes: int,
    existing_n: int = 0,
    existing_bytes: int = 0,
    producers: tuple[str, ...] = ("bloon",),
) -> MagicMock:
    """Mock session answering check_push_limits' queries in order."""
    tenant = MagicMock()
    tenant.plan = "free"
    tenant.entry_count = entry_count
    tenant.storage_bytes = storage_bytes
    tenant_result = MagicMock()
    tenant_result.one_or_none = MagicMock(return_value=tenant)

    existing_result = MagicMock()
    existing_result.mappings.return_value.one.return_value = {
        "n": existing_n,
        "bytes": existing_bytes,
    }

    producer_result = MagicMock()
    producer_result.all.return_value = [(p,) for p in producers]

    db = MagicMock()
    db.execute = AsyncMock(side_effect=[tenant_result, existing_result, producer_result])
    return db


FREE_STORAGE = 50 * 1024 * 1024


@pytest.mark.asyncio
async def test_storage_check_counts_incoming_batch() -> None:
    """Under the cap now, but this batch would cross it: reject."""
    _set_self_hosted(False)
    db = _hosted_db(entry_count=10, storage_bytes=FREE_STORAGE - 100)
    with pytest.raises(Exception) as exc_info:
        await check_push_limits(
            db,
            "t",
            "tenant_test",
            1,
            {"bloon"},
            incoming_bytes=500,
            live_pairs=[("bloon", "new-1")],
        )
    assert exc_info.value.detail["limit"] == "storage_bytes"


@pytest.mark.asyncio
async def test_storage_check_nets_off_replaced_content() -> None:
    """Rewriting an existing entry with same-size content adds no storage."""
    _set_self_hosted(False)
    db = _hosted_db(entry_count=10, storage_bytes=FREE_STORAGE - 100, existing_n=1, existing_bytes=500)
    await check_push_limits(
        db,
        "t",
        "tenant_test",
        1,
        {"bloon"},
        incoming_bytes=500,
        live_pairs=[("bloon", "existing-1")],
    )


@pytest.mark.asyncio
async def test_entry_check_ignores_entries_that_already_exist() -> None:
    """At the 1,000-entry cap, re-pushing 100 existing entries is allowed."""
    _set_self_hosted(False)
    pairs = [("bloon", f"e-{i}") for i in range(100)]
    db = _hosted_db(entry_count=1000, storage_bytes=0, existing_n=100, existing_bytes=1000)
    await check_push_limits(db, "t", "tenant_test", 100, {"bloon"}, incoming_bytes=1000, live_pairs=pairs)


@pytest.mark.asyncio
async def test_entry_check_counts_only_new_entries() -> None:
    """At 999 entries, 99 existing + 2 new crosses the cap: reject."""
    _set_self_hosted(False)
    pairs = [("bloon", f"e-{i}") for i in range(101)]
    db = _hosted_db(entry_count=999, storage_bytes=0, existing_n=99)
    with pytest.raises(Exception) as exc_info:
        await check_push_limits(db, "t", "tenant_test", 101, {"bloon"}, incoming_bytes=10, live_pairs=pairs)
    assert exc_info.value.detail["limit"] == "entries"


@pytest.mark.asyncio
async def test_tombstone_only_push_allowed_when_over_storage() -> None:
    """A tenant at the storage cap must still be able to delete."""
    _set_self_hosted(False)
    db = _hosted_db(entry_count=10, storage_bytes=FREE_STORAGE)
    await check_push_limits(db, "t", "tenant_test", 0, {"bloon"}, incoming_bytes=0, live_pairs=[])
