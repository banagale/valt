"""Plan limit enforcement for Valt sync operations."""

from __future__ import annotations

import logging

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.models import Tenant
from valt.server.services.billing_config import get_plan_limits

logger = logging.getLogger(__name__)


async def check_push_limits(
    db: AsyncSession,
    tenant_id: str,
    schema_name: str,
    entry_count: int,
) -> None:
    """Check if a push would exceed plan limits. Raises 402 if over limit."""
    result = await db.execute(select(Tenant).where(Tenant.id == tenant_id))
    tenant = result.scalar_one_or_none()

    if tenant is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Tenant not found",
        )

    limits = get_plan_limits(tenant.plan)

    # Check entry count limit
    current_entries = tenant.entry_count
    if current_entries + entry_count > limits.max_entries:
        logger.warning(
            "Plan limit exceeded: tenant=%s limit=entries current=%d max=%d",
            tenant_id,
            current_entries,
            limits.max_entries,
        )
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error": "plan_limit_exceeded",
                "limit": "entries",
                "current": current_entries,
                "max": limits.max_entries,
            },
        )

    # Check distinct producer count
    producer_result = await db.execute(
        text(
            f"SELECT COUNT(DISTINCT producer) FROM {schema_name}.entries "
            f"WHERE is_deleted = false"
        )
    )
    current_producers = producer_result.scalar() or 0

    if current_producers >= limits.max_producers:
        # Check if the push introduces new producers beyond the limit
        logger.warning(
            "Plan limit exceeded: tenant=%s limit=producers current=%d max=%d",
            tenant_id,
            current_producers,
            limits.max_producers,
        )
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error": "plan_limit_exceeded",
                "limit": "producers",
                "current": current_producers,
                "max": limits.max_producers,
            },
        )

    # Check storage bytes limit
    current_storage = tenant.storage_bytes
    if current_storage >= limits.max_storage_bytes:
        logger.warning(
            "Plan limit exceeded: tenant=%s limit=storage current=%d max=%d",
            tenant_id,
            current_storage,
            limits.max_storage_bytes,
        )
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error": "plan_limit_exceeded",
                "limit": "storage_bytes",
                "current": current_storage,
                "max": limits.max_storage_bytes,
            },
        )
