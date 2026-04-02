from __future__ import annotations

import logging

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.models import Tenant

logger = logging.getLogger(__name__)


async def get_tenant_schema(db: AsyncSession, tenant_id: str) -> str:
    """Get the schema name for a tenant.

    Returns the validated schema name (e.g. 'tenant_acme').
    Raises HTTPException 404 if the tenant is not found.
    """
    result = await db.execute(
        select(Tenant.schema_name).where(Tenant.id == tenant_id)
    )
    schema_name = result.scalar_one_or_none()

    if not schema_name:
        logger.warning("Tenant not found: tenant_id=%s", tenant_id)
        raise HTTPException(status_code=404, detail="Tenant not found")

    return schema_name
