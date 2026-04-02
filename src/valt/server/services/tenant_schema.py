from __future__ import annotations

import logging
import re

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.models import Tenant

logger = logging.getLogger(__name__)

_SAFE_SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def validate_schema_name(schema_name: str) -> str:
    """Validate a schema name is safe for SQL identifier interpolation.

    Defense in depth: re-validates on readback, not just at creation time.
    """
    if not _SAFE_SCHEMA_RE.match(schema_name):
        raise ValueError(f"Unsafe schema name: {schema_name!r}")
    return schema_name


async def get_tenant_schema(db: AsyncSession, tenant_id: str) -> str:
    """Get the validated schema name for a tenant.

    Returns the validated schema name (e.g. 'tenant_acme').
    Raises HTTPException 404 if the tenant is not found.
    Raises HTTPException 500 if the schema name fails validation.
    """
    result = await db.execute(
        select(Tenant.schema_name).where(Tenant.id == tenant_id)
    )
    schema_name = result.scalar_one_or_none()

    if not schema_name:
        logger.warning("Tenant not found: tenant_id=%s", tenant_id)
        raise HTTPException(status_code=404, detail="Tenant not found")

    try:
        return validate_schema_name(schema_name)
    except ValueError:
        logger.error("Unsafe schema name in DB: tenant_id=%s schema=%s", tenant_id, schema_name)
        raise HTTPException(status_code=500, detail="Internal server error") from None
