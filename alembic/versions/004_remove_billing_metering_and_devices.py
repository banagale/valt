"""Remove billing, metering and device tracking

Drops the tenants columns plan, stripe_customer_id, entry_count and
storage_bytes; the tables devices (with ix_devices_device_id), sync_sessions
and usage_events; and entries.device_id in every tenant schema registered in
tenants.schema_name (inactive tenants included).

Tenant schemas are not managed by the ORM, so the per-tenant step runs in a
PostgreSQL DO block. It reads only the registered names, never scans other
schemas, quotes each with format('%I'), and raises before changing anything
when a registered name fails the runtime rule ^[a-z][a-z0-9_]{0,62}$ or the
schema has no entries table. The migration imports no application code, so
offline SQL generation (--sql) keeps working.

Downgrade restores structure only, using the definitions from 001 and 002:
the columns come back with their defaults, the tables come back empty, and
entries.device_id comes back NULL in every registered tenant schema,
including tenants created after this revision. Subscription, customer,
usage, device and counter data are NOT restored; restore a backup taken
before the upgrade to recover them.

Revision ID: 004
Revises: 003
Create Date: 2026-12-12 00:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "004"
down_revision: str | None = "003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _for_each_tenant_entries(statement: str) -> str:
    """Return a DO block that validates every registered tenant schema, then runs
    ``statement`` (a format() template whose %I is the schema) against each one.
    """
    return f"""
DO $$
DECLARE
    s text;
BEGIN
    FOR s IN SELECT schema_name FROM tenants ORDER BY schema_name LOOP
        IF s IS NULL OR s !~ '^[a-z][a-z0-9_]{{0,62}}$' THEN
            RAISE EXCEPTION 'unsafe tenant schema name registered in tenants.schema_name: %', s;
        END IF;
        IF to_regclass(format('%I.entries', s)) IS NULL THEN
            RAISE EXCEPTION 'registered tenant schema % has no entries table', s;
        END IF;
    END LOOP;
    FOR s IN SELECT schema_name FROM tenants ORDER BY schema_name LOOP
        EXECUTE format('{statement}', s);
    END LOOP;
END
$$
"""


def upgrade() -> None:
    # Per-tenant first: it validates every registered schema before any change.
    op.execute(_for_each_tenant_entries("ALTER TABLE %I.entries DROP COLUMN IF EXISTS device_id"))

    op.drop_table("usage_events")
    op.drop_table("sync_sessions")
    op.drop_index("ix_devices_device_id", table_name="devices")
    op.drop_table("devices")

    op.drop_column("tenants", "storage_bytes")
    op.drop_column("tenants", "entry_count")
    op.drop_column("tenants", "stripe_customer_id")
    op.drop_column("tenants", "plan")


def downgrade() -> None:
    op.execute(_for_each_tenant_entries("ALTER TABLE %I.entries ADD COLUMN IF NOT EXISTS device_id VARCHAR(255)"))

    op.add_column(
        "tenants",
        sa.Column("plan", sa.String(50), server_default=sa.text("'free'"), nullable=False),
    )
    op.add_column(
        "tenants",
        sa.Column("stripe_customer_id", sa.String(255), nullable=True),
    )
    op.add_column(
        "tenants",
        sa.Column("entry_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        "tenants",
        sa.Column("storage_bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
    )

    op.create_table(
        "devices",
        sa.Column("id", sa.Text(), server_default=sa.text("gen_random_uuid()::text"), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("device_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_devices_device_id", "devices", ["device_id"], unique=False)

    op.create_table(
        "sync_sessions",
        sa.Column("id", sa.Text(), server_default=sa.text("gen_random_uuid()::text"), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("device_id", sa.String(255), nullable=False),
        sa.Column("entries_pushed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("entries_pulled", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "usage_events",
        sa.Column("id", sa.Text(), server_default=sa.text("gen_random_uuid()::text"), nullable=False),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("count", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
