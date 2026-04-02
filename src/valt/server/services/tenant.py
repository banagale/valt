from __future__ import annotations

import logging
import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from valt.server.models import Tenant

logger = logging.getLogger(__name__)

# Regex to validate tenant slug: only lowercase alphanumeric and hyphens
_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9\-]{0,98}[a-z0-9]$")


def _validate_slug(slug: str) -> str:
    """Validate and sanitize a tenant slug for use as a PostgreSQL schema name.

    Returns the sanitized schema name (tenant_<slug>).
    Raises ValueError if the slug is invalid.
    """
    if not _SLUG_PATTERN.match(slug):
        raise ValueError(
            f"Invalid tenant slug: {slug!r}. "
            "Must be 2-100 chars, lowercase alphanumeric and hyphens only, "
            "must start and end with alphanumeric."
        )

    # Convert hyphens to underscores for PostgreSQL schema name
    schema_name = f"tenant_{slug.replace('-', '_')}"

    # Additional safety: ensure the schema name is a valid SQL identifier
    if not re.match(r"^[a-z_][a-z0-9_]*$", schema_name):
        raise ValueError(f"Generated schema name is not a valid SQL identifier: {schema_name!r}")

    return schema_name


async def create_tenant(
    db: AsyncSession,
    user_id: str,
    name: str,
    slug: str,
) -> Tenant:
    """Create a new tenant with a dedicated PostgreSQL schema.

    Creates:
    1. The tenant record in the public schema
    2. The PostgreSQL schema: tenant_<slug>
    3. The entries table in the tenant schema
    4. The change_seq sequence
    5. Indexes and the FTS trigger
    """
    schema_name = _validate_slug(slug)

    # Create tenant record
    tenant = Tenant(
        name=name,
        slug=slug,
        schema_name=schema_name,
        owner_id=user_id,
    )
    db.add(tenant)
    await db.flush()  # Get tenant.id assigned

    # Create the PostgreSQL schema
    # Using format string here is safe because we validated schema_name above
    # to contain only [a-z0-9_] characters.
    await db.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema_name}"))

    # Create the change_seq sequence
    await db.execute(text(f"CREATE SEQUENCE IF NOT EXISTS {schema_name}.change_seq"))

    # Create the entries table in the tenant schema
    await db.execute(text(f"""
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
    """))

    # Create indexes
    await db.execute(text(
        f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{schema_name}_entries_producer_source_id "
        f"ON {schema_name}.entries (producer, source_id)"
    ))
    await db.execute(text(
        f"CREATE INDEX IF NOT EXISTS idx_{schema_name}_entries_change_seq "
        f"ON {schema_name}.entries (change_seq)"
    ))
    await db.execute(text(
        f"CREATE INDEX IF NOT EXISTS idx_{schema_name}_entries_producer_kind "
        f"ON {schema_name}.entries (producer, kind)"
    ))
    await db.execute(text(
        f"CREATE INDEX IF NOT EXISTS idx_{schema_name}_entries_deleted_change_seq "
        f"ON {schema_name}.entries (is_deleted, change_seq)"
    ))
    await db.execute(text(
        f"CREATE INDEX IF NOT EXISTS idx_{schema_name}_entries_search_vector "
        f"ON {schema_name}.entries USING GIN (search_vector)"
    ))

    # Create FTS trigger to auto-update search_vector
    await db.execute(text(f"""
        CREATE OR REPLACE FUNCTION {schema_name}.entries_search_update() RETURNS trigger AS $$
        BEGIN
            NEW.search_vector := to_tsvector('english', coalesce(NEW.content, ''));
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
    """))

    await db.execute(text(f"""
        DROP TRIGGER IF EXISTS trg_entries_search_update ON {schema_name}.entries
    """))

    await db.execute(text(f"""
        CREATE TRIGGER trg_entries_search_update
            BEFORE INSERT OR UPDATE ON {schema_name}.entries
            FOR EACH ROW
            EXECUTE FUNCTION {schema_name}.entries_search_update()
    """))

    logger.info(
        "Created tenant: id=%s slug=%s schema=%s owner=%s",
        tenant.id,
        slug,
        schema_name,
        user_id,
    )

    return tenant
