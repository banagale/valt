"""Database operations for operator-run maintenance."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from valt.server.models import ApiKey, AuditLog, DeletedTenant, SyncIdempotency, Tenant, User
from valt.server.services.tenant_schema import validate_schema_name

_TENANT_SCHEMA = re.compile(r"t_[0-9a-f]{32}|tenant_[a-z0-9_]+")


class UnsafePurge(ValueError):
    """The deletion record cannot safely be acted on."""


@dataclass
class PurgeResult:
    eligible: int = 0
    purged: int = 0
    within_grace: list[str] = field(default_factory=list)
    issues: list[tuple[str, str]] = field(default_factory=list)


def _purge_schema_name(name: str) -> str:
    if _TENANT_SCHEMA.fullmatch(name) is None or len(name) > 63:
        raise UnsafePurge("invalid tenant schema name")
    return validate_schema_name(name)


async def _purge_tenant(db: AsyncSession, tenant_id: str, owner_id: str, cutoff: datetime, dry_run: bool) -> bool:
    # Take locks in the same order as account deactivation: user, tenant, deletion record.
    owner = await db.execute(select(User.is_active).where(User.id == owner_id).with_for_update())
    owner_active = owner.scalar_one_or_none()
    tenant_result = await db.execute(
        select(Tenant.owner_id, Tenant.is_active, Tenant.schema_name).where(Tenant.id == tenant_id).with_for_update()
    )
    tenant = tenant_result.one_or_none()
    pending = (DeletedTenant.original_tenant_id == tenant_id, DeletedTenant.purged_at.is_(None))
    request = await db.execute(
        select(DeletedTenant.owner_id, DeletedTenant.deletion_requested_at)
        .where(*pending)
        .order_by(DeletedTenant.deletion_requested_at.desc(), DeletedTenant.id)
        .limit(1)
        .with_for_update()
    )
    record = request.one_or_none()
    if record is None or record.deletion_requested_at > cutoff:
        return False
    if tenant is None:
        raise UnsafePurge("tenant row missing")
    if owner_active is None or tenant.owner_id != owner_id or record.owner_id != owner_id:
        raise UnsafePurge("deletion record does not match a tenant owner")
    if owner_active or tenant.is_active:
        raise UnsafePurge("user or tenant is active")

    schema = _purge_schema_name(tenant.schema_name)
    if dry_run:
        return True

    await db.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    await db.execute(delete(SyncIdempotency).where(SyncIdempotency.tenant_id == tenant_id))
    await db.execute(delete(AuditLog).where(AuditLog.tenant_id == tenant_id))
    await db.execute(delete(ApiKey).where(ApiKey.tenant_id == tenant_id))
    await db.execute(delete(Tenant).where(Tenant.id == tenant_id))
    has_tenants = select(Tenant.id).where(Tenant.owner_id == owner_id).exists()
    await db.execute(delete(User).where(User.id == owner_id, ~has_tenants))
    await db.execute(
        update(DeletedTenant)
        .where(*pending, DeletedTenant.owner_id == owner_id)
        .values(purged_at=datetime.now(UTC), slug="purged")
    )
    return True


async def purge_deleted(
    sessions: async_sessionmaker[AsyncSession], cutoff: datetime, *, dry_run: bool = False
) -> PurgeResult:
    """Purge eligible tenants independently so failures are safe to retry."""
    async with sessions() as db:
        # If multiple legacy records exist, use the newest request to decide eligibility.
        candidates = await db.execute(
            select(DeletedTenant.original_tenant_id, DeletedTenant.owner_id, DeletedTenant.deletion_requested_at)
            .where(DeletedTenant.purged_at.is_(None))
            .distinct(DeletedTenant.original_tenant_id)
            .order_by(DeletedTenant.original_tenant_id, DeletedTenant.deletion_requested_at.desc(), DeletedTenant.id)
        )

    result = PurgeResult()
    for tenant_id, owner_id, requested_at in candidates:
        if requested_at > cutoff:
            result.within_grace.append(tenant_id)
            continue
        try:
            async with sessions.begin() as db:
                eligible = await _purge_tenant(db, tenant_id, owner_id, cutoff, dry_run)
            if eligible:
                result.eligible += 1
                if not dry_run:
                    result.purged += 1
        except UnsafePurge as exc:
            result.issues.append((tenant_id, str(exc)))
        except SQLAlchemyError:
            # The database error can include private schema names or row values.
            result.issues.append((tenant_id, "database error; transaction rolled back"))
    return result


async def prune_idempotency(
    sessions: async_sessionmaker[AsyncSession], cutoff: datetime, *, dry_run: bool = False
) -> int:
    """Delete idempotency records strictly older than the cutoff, or count them."""
    expired = SyncIdempotency.created_at < cutoff
    async with sessions.begin() as db:
        if dry_run:
            result = await db.execute(select(func.count()).select_from(SyncIdempotency).where(expired))
            return result.scalar_one()

        connection = await db.connection()
        deleted = await connection.execute(delete(SyncIdempotency).where(expired))
        return deleted.rowcount
