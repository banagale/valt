from __future__ import annotations

import logging
import re
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.models import Tenant
from valt.server.services.tenant_schema import validate_schema_name

logger = logging.getLogger(__name__)

# Regex to validate tenant slug: only lowercase alphanumeric and hyphens
_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9\-]{0,98}[a-z0-9]$")


def _validate_slug(slug: str) -> str:
    """Validate a tenant slug. Raises ValueError if the slug is invalid."""
    if not _SLUG_PATTERN.match(slug):
        raise ValueError(
            f"Invalid tenant slug: {slug!r}. "
            "Must be 2-100 chars, lowercase alphanumeric and hyphens only, "
            "must start and end with alphanumeric."
        )
    return slug


def schema_name_for_tenant(tenant_id: str) -> str:
    """Return the PostgreSQL schema name for a NEW tenant: t_<uuid hex>.

    Derived from the tenant UUID rather than the slug so it is always 34
    characters. PostgreSQL silently truncates identifiers past 63 characters;
    slug-derived names (tenant_<email local part>_<8 hex>) could exceed that,
    which broke the account on readback and could map two tenants onto one
    physical schema. Existing tenants keep their stored schema_name.
    """
    schema_name = f"t_{UUID(tenant_id).hex}"
    # Enforce the identifier limit and SQL-safety at creation, with the same
    # rule that is applied on every readback.
    return validate_schema_name(schema_name)


async def create_tenant(
    db: AsyncSession,
    user_id: str,
    name: str,
    slug: str,
) -> Tenant:
    """Create a new tenant with a dedicated PostgreSQL schema.

    Creates:
    1. The tenant record in the public schema
    2. The PostgreSQL schema: t_<tenant uuid hex>
    3. The entries table in the tenant schema
    4. The change_seq sequence
    5. Indexes and the FTS trigger
    """
    _validate_slug(slug)
    tenant_id = str(uuid4())
    schema_name = schema_name_for_tenant(tenant_id)

    # Create tenant record
    tenant = Tenant(
        id=tenant_id,
        name=name,
        slug=slug,
        schema_name=schema_name,
        owner_id=user_id,
    )
    db.add(tenant)
    await db.flush()

    # Create the PostgreSQL schema
    # Using format string here is safe because we validated schema_name above
    # to contain only [a-z0-9_] characters.
    await db.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema_name}"))

    # Create the change_seq sequence
    await db.execute(text(f"CREATE SEQUENCE IF NOT EXISTS {schema_name}.change_seq"))

    # Create the entries table in the tenant schema
    await db.execute(
        text(f"""
        CREATE TABLE IF NOT EXISTS {schema_name}.entries (
            id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
            change_seq BIGINT NOT NULL DEFAULT nextval('{schema_name}.change_seq'),
            producer VARCHAR(100) NOT NULL,
            kind VARCHAR(100) NOT NULL,
            source_id VARCHAR(255) NOT NULL,
            schema_version INTEGER DEFAULT 1,
            content_hash VARCHAR(64) NOT NULL,
            content TEXT NOT NULL,
            metadata JSONB,
            device_id VARCHAR(255),
            version INTEGER DEFAULT 1,
            is_deleted BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT now(),
            updated_at TIMESTAMPTZ DEFAULT now(),
            deleted_at TIMESTAMPTZ,
            search_vector TSVECTOR
        )
    """)
    )

    # Create indexes. Index names are scoped to the tenant schema, so they do
    # not need the schema name in them (which would push them past 63 chars).
    await db.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_entries_producer_source_id "
            f"ON {schema_name}.entries (producer, source_id)"
        )
    )
    await db.execute(text(f"CREATE INDEX IF NOT EXISTS idx_entries_change_seq ON {schema_name}.entries (change_seq)"))
    await db.execute(
        text(f"CREATE INDEX IF NOT EXISTS idx_entries_producer_kind ON {schema_name}.entries (producer, kind)")
    )
    await db.execute(
        text(
            "CREATE INDEX IF NOT EXISTS idx_entries_deleted_change_seq "
            f"ON {schema_name}.entries (is_deleted, change_seq)"
        )
    )
    await db.execute(
        text(f"CREATE INDEX IF NOT EXISTS idx_entries_search_vector ON {schema_name}.entries USING GIN (search_vector)")
    )

    # Create FTS trigger to auto-update search_vector
    await db.execute(
        text(f"""
        CREATE OR REPLACE FUNCTION {schema_name}.entries_search_update() RETURNS trigger AS $$
        BEGIN
            NEW.search_vector := to_tsvector('english', coalesce(NEW.content, ''));
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """)
    )

    await db.execute(
        text(f"""
        DROP TRIGGER IF EXISTS trg_entries_search_update ON {schema_name}.entries
    """)
    )

    await db.execute(
        text(f"""
        CREATE TRIGGER trg_entries_search_update
            BEFORE INSERT OR UPDATE ON {schema_name}.entries
            FOR EACH ROW
            EXECUTE FUNCTION {schema_name}.entries_search_update()
    """)
    )

    logger.info(
        "Created tenant: id=%s slug=%s schema=%s owner=%s",
        tenant.id,
        slug,
        schema_name,
        user_id,
    )

    return tenant
