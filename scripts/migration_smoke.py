"""Seeded upgrade/downgrade proof for Alembic migrations 004+ on a real PostgreSQL.

Run against a disposable, empty database (CI's migration-smoke service, or a
throwaway local container):

    DATABASE_URL=postgresql+asyncpg://valt:valt@localhost:5432/valt \\
        uv run python scripts/migration_smoke.py

The script refuses to touch a database that already has tables. It:

1. Upgrades to 003 and seeds 003-era state: two registered tenant schemas
   (one inactive) built with the 003 tenant DDL, each holding an entry; one
   unregistered schema with the same table; rows in devices, sync_sessions
   and usage_events; and a deleted_tenants record with its purge_due_at.
2. Registers an unsafe schema name and checks that ``upgrade head`` fails and
   leaves the database at 003 with nothing changed.
3. Upgrades to head and checks that the retired tables and columns are gone,
   entries.device_id is dropped only in registered schemas, and entries survive.
4. Creates a tenant with the current code (no device_id), downgrades to 003
   and checks that structure (not data) is restored, including device_id on
   that new tenant.
5. Upgrades to 004 again, then checks the later revisions: the purge_due_at
   drop (including a downgrade to 004 and back), users.token_version
   (including a downgrade to 005 and back), and the email lowercasing, which
   must refuse to run while two accounts differ only by letter case.
6. Runs a full head -> 003 -> head round trip with a deletion record created
   at head. Downgrade restores purge_due_at as NOT NULL, backfilled with the
   legacy 30-day rule. 007 is irreversible in data, so emails stay lowercased
   through the downgrade (only the schema goes back) and the second upgrade
   leaves them unchanged.
7. Runs ``alembic check``.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import asyncpg

ROOT = Path(__file__).resolve().parent.parent

ACTIVE_SCHEMA = "t_00000000000000000000000000000001"
# Older tenants keep slug-derived schema names; cover one.
INACTIVE_SCHEMA = "tenant_example_0000abcd"
UNREGISTERED_SCHEMA = "unregistered_example"

RETIRED_TABLES = ("devices", "sync_sessions", "usage_events")
RETIRED_TENANT_COLUMNS = ("plan", "stripe_customer_id", "entry_count", "storage_bytes")
HEAD = "007"


def database_url() -> str:
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        sys.exit("DATABASE_URL is not set")
    return url


def asyncpg_dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://", 1)


def alembic(*args: str, expect_failure: str | None = None) -> None:
    """Run alembic. With expect_failure, require it to fail with that message."""
    print(f"$ alembic {' '.join(args)}", flush=True)
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    output = proc.stdout + proc.stderr
    if expect_failure:
        if proc.returncode == 0:
            sys.exit(f"alembic {' '.join(args)} succeeded but was expected to fail:\n{output}")
        if expect_failure not in output:
            sys.exit(f"alembic {' '.join(args)} failed for an unexpected reason:\n{output}")
        print(f"  failed as expected: {expect_failure}", flush=True)
        return
    if proc.returncode != 0:
        sys.exit(f"alembic {' '.join(args)} failed ({proc.returncode}):\n{output}")


def check(condition: bool, message: str) -> None:
    if not condition:
        sys.exit(f"FAIL: {message}")
    print(f"  ok: {message}", flush=True)


def entries_ddl_003(schema: str) -> list[str]:
    """Tenant DDL as services/tenant.py emitted it at revision 003 (with device_id)."""
    return [
        f"CREATE SCHEMA {schema}",
        f"CREATE SEQUENCE {schema}.change_seq",
        f"""
        CREATE TABLE {schema}.entries (
            id TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
            change_seq BIGINT NOT NULL DEFAULT nextval('{schema}.change_seq'),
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
        """,
        f"CREATE UNIQUE INDEX idx_entries_producer_source_id ON {schema}.entries (producer, source_id)",
    ]


async def table_exists(conn: asyncpg.Connection, qualified: str) -> bool:
    return await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", qualified)


async def column_exists(conn: asyncpg.Connection, schema: str, table: str, column: str) -> bool:
    return await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = $1 AND table_name = $2 AND column_name = $3)",
        schema,
        table,
        column,
    )


async def version(conn: asyncpg.Connection) -> str:
    return await conn.fetchval("SELECT version_num FROM alembic_version")


async def entry_rows(conn: asyncpg.Connection, schema: str) -> list[tuple]:
    rows = await conn.fetch(f"SELECT id, change_seq, producer, source_id, content FROM {schema}.entries ORDER BY id")
    return [tuple(r) for r in rows]


async def refuse_non_empty(conn: asyncpg.Connection) -> None:
    count = await conn.fetchval(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema')"
    )
    if count:
        sys.exit(f"Refusing to run: the database already has {count} tables. Use a disposable, empty database.")


async def seed_003(conn: asyncpg.Connection) -> None:
    await conn.execute(
        "INSERT INTO users (id, email, hashed_password) VALUES ('user-1', 'user@example.test', 'not-a-real-hash')"
    )
    await conn.execute(
        "INSERT INTO tenants (id, name, slug, schema_name, owner_id, plan, stripe_customer_id, "
        "entry_count, storage_bytes, is_active) VALUES "
        f"('tenant-1', 'Example', 'example', '{ACTIVE_SCHEMA}', 'user-1', 'pro', 'cus_example', 1, 5, true), "
        f"('tenant-2', 'Example 2', 'example-2', '{INACTIVE_SCHEMA}', 'user-1', 'free', NULL, 1, 5, false)"
    )
    for schema in (ACTIVE_SCHEMA, INACTIVE_SCHEMA, UNREGISTERED_SCHEMA):
        for statement in entries_ddl_003(schema):
            await conn.execute(statement)
        await conn.execute(
            f"INSERT INTO {schema}.entries (producer, kind, source_id, content_hash, content, device_id) "
            "VALUES ('example', 'task', 'pd-1', 'hash', 'hello', 'device-example')"
        )
    await conn.execute(
        "INSERT INTO devices (tenant_id, device_id, name) VALUES ('tenant-1', 'device-example', 'Example machine')"
    )
    await conn.execute("INSERT INTO sync_sessions (tenant_id, device_id) VALUES ('tenant-1', 'device-example')")
    await conn.execute("INSERT INTO usage_events (tenant_id, event_type) VALUES ('tenant-1', 'push')")
    await conn.execute(
        "INSERT INTO deleted_tenants (id, original_tenant_id, slug, owner_id, deletion_requested_at, purge_due_at) "
        "VALUES ('deleted-1', 'tenant-0', 'example-0', 'user-1', "
        "'2026-01-01T00:00:00Z', '2026-01-31T00:00:00Z')"
    )


async def assert_retired_state_absent(conn: asyncpg.Connection, registered: tuple[str, ...]) -> None:
    check(await version(conn) == "004", "alembic_version is 004")
    await assert_retired_tables_absent(conn, registered)


async def assert_retired_tables_absent(conn: asyncpg.Connection, registered: tuple[str, ...]) -> None:
    for table in RETIRED_TABLES:
        check(not await table_exists(conn, f"public.{table}"), f"table {table} dropped")
    check(not await table_exists(conn, "public.ix_devices_device_id"), "index ix_devices_device_id dropped")
    for column in RETIRED_TENANT_COLUMNS:
        check(not await column_exists(conn, "public", "tenants", column), f"tenants.{column} dropped")
    for schema in registered:
        check(not await column_exists(conn, schema, "entries", "device_id"), f"{schema}.entries.device_id dropped")
    check(
        await column_exists(conn, UNREGISTERED_SCHEMA, "entries", "device_id"),
        "unregistered schema left untouched",
    )


async def create_current_tenant() -> str:
    """Create a tenant through the current code, which emits no device_id."""
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from valt.server.services.tenant import create_tenant

    engine = create_async_engine(database_url())
    try:
        async with AsyncSession(engine) as session:
            tenant = await create_tenant(session, user_id="user-1", name="Example 3", slug="example-3")
            schema_name = tenant.schema_name
            await session.commit()
            return schema_name
    finally:
        await engine.dispose()


async def deleted_tenants(conn: asyncpg.Connection) -> list[tuple]:
    rows = await conn.fetch(
        "SELECT id, original_tenant_id, slug, owner_id, deletion_requested_at FROM deleted_tenants ORDER BY id"
    )
    return [tuple(r) for r in rows]


async def assert_purge_due_at_restored(conn: asyncpg.Connection) -> None:
    """purge_due_at is back as 001 defined it, backfilled with the legacy rule."""
    nullable = await conn.fetchval(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'deleted_tenants' AND column_name = 'purge_due_at'"
    )
    check(nullable == "NO", "deleted_tenants.purge_due_at restored NOT NULL")
    check(
        await conn.fetchval(
            "SELECT count(*) FROM deleted_tenants "
            "WHERE purge_due_at IS DISTINCT FROM deletion_requested_at + interval '30 days'"
        )
        == 0,
        "purge_due_at backfilled as deletion_requested_at + 30 days",
    )


async def check_purge_due_at(conn: asyncpg.Connection) -> None:
    print("== upgrade 005: deleted_tenants.purge_due_at", flush=True)
    records = await deleted_tenants(conn)
    alembic("upgrade", "005")
    check(not await column_exists(conn, "public", "deleted_tenants", "purge_due_at"), "purge_due_at dropped")
    check(await deleted_tenants(conn) == records, "deletion records intact")

    print("== downgrade 004 and upgrade 005", flush=True)
    alembic("downgrade", "004")
    await assert_purge_due_at_restored(conn)
    check(await deleted_tenants(conn) == records, "deletion records intact")
    alembic("upgrade", "005")
    check(not await column_exists(conn, "public", "deleted_tenants", "purge_due_at"), "purge_due_at dropped again")


async def check_token_version(conn: asyncpg.Connection) -> None:
    print("== upgrade 006: users.token_version", flush=True)
    alembic("upgrade", "006")
    check(await column_exists(conn, "public", "users", "token_version"), "users.token_version added")
    check(
        await conn.fetchval("SELECT token_version FROM users WHERE id = 'user-1'") == 0,
        "existing user starts at token_version 0",
    )
    await conn.execute("INSERT INTO users (id, email, hashed_password) VALUES ('user-2', 'two@example.test', 'x')")
    check(
        await conn.fetchval("SELECT token_version FROM users WHERE id = 'user-2'") == 0,
        "new user defaults to token_version 0",
    )
    await conn.execute("DELETE FROM users WHERE id = 'user-2'")

    print("== downgrade 005 and upgrade 006", flush=True)
    alembic("downgrade", "005")
    check(not await column_exists(conn, "public", "users", "token_version"), "users.token_version dropped")
    alembic("upgrade", "006")
    check(await column_exists(conn, "public", "users", "token_version"), "users.token_version restored")


async def emails(conn: asyncpg.Connection) -> dict[str, str]:
    return {r["id"]: r["email"] for r in await conn.fetch("SELECT id, email FROM users")}


async def check_lowercase_emails(conn: asyncpg.Connection) -> None:
    print("== 007: case-only email collision refuses the upgrade", flush=True)
    await conn.execute(
        "INSERT INTO users (id, email, hashed_password) VALUES "
        "('user-2', 'Mixed.Case@Example.test', 'x'), ('user-3', 'USER@example.test', 'x')"
    )
    before = await emails(conn)
    alembic("upgrade", "head", expect_failure="differing only by letter case")
    check(await version(conn) == "006", "still at 006")
    check(await emails(conn) == before, "emails unchanged")

    print("== 007: lowercase existing emails", flush=True)
    await conn.execute("DELETE FROM users WHERE id = 'user-3'")
    alembic("upgrade", "head")
    after = await emails(conn)
    check(after["user-2"] == "mixed.case@example.test", "mixed-case email lowercased")
    check(after["user-1"] == "user@example.test", "lowercase email untouched")


async def check_full_round_trip(conn: asyncpg.Connection, registered: tuple[str, ...]) -> None:
    print("== head -> 003 -> head", flush=True)
    check(await version(conn) == HEAD, f"alembic_version is {HEAD}")
    # A deletion request recorded by the current code, with no purge_due_at.
    await conn.execute(
        "INSERT INTO deleted_tenants (id, original_tenant_id, slug, owner_id, deletion_requested_at) "
        "VALUES ('deleted-2', 'tenant-9', 'example-9', 'user-2', '2026-06-15T12:00:00Z')"
    )
    records = await deleted_tenants(conn)
    users = await emails(conn)
    entries = {s: await entry_rows(conn, s) for s in registered}

    alembic("downgrade", "003")
    check(await version(conn) == "003", "alembic_version is 003")
    await assert_purge_due_at_restored(conn)
    check(await deleted_tenants(conn) == records, "deletion records intact")
    check(not await column_exists(conn, "public", "users", "token_version"), "users.token_version dropped")
    for table in RETIRED_TABLES:
        check(await table_exists(conn, f"public.{table}"), f"table {table} restored")
    for schema in registered:
        check(await column_exists(conn, schema, "entries", "device_id"), f"{schema}.entries.device_id restored")
    # 007 keeps no original letter case: its downgrade restores schema only.
    check(await emails(conn) == users, "emails stay lowercased after downgrade (007 is data-irreversible)")

    alembic("upgrade", "head")
    check(await version(conn) == HEAD, f"alembic_version is {HEAD} again")
    check(not await column_exists(conn, "public", "deleted_tenants", "purge_due_at"), "purge_due_at dropped")
    check(await deleted_tenants(conn) == records, "deletion records intact")
    check(await column_exists(conn, "public", "users", "token_version"), "users.token_version restored")
    await assert_retired_tables_absent(conn, registered)
    check(await emails(conn) == users, "emails unchanged by the second upgrade")
    for schema, rows in entries.items():
        check(await entry_rows(conn, schema) == rows, f"{schema} entries intact")


async def main() -> None:
    conn = await asyncpg.connect(asyncpg_dsn(database_url()))
    try:
        await refuse_non_empty(conn)

        print("== seed at 003", flush=True)
        alembic("upgrade", "003")
        await seed_003(conn)
        before = {s: await entry_rows(conn, s) for s in (ACTIVE_SCHEMA, INACTIVE_SCHEMA)}

        print("== unsafe registered schema name refuses the upgrade", flush=True)
        await conn.execute(
            "INSERT INTO tenants (id, name, slug, schema_name, owner_id) "
            "VALUES ('tenant-bad', 'Bad', 'bad', 'Bad-Name', 'user-1')"
        )
        alembic("upgrade", "004", expect_failure="unsafe tenant schema name")
        check(await version(conn) == "003", "still at 003")
        check(await table_exists(conn, "public.devices"), "devices untouched")
        check(await column_exists(conn, "public", "tenants", "plan"), "tenants.plan untouched")
        check(await column_exists(conn, ACTIVE_SCHEMA, "entries", "device_id"), "tenant device_id untouched")
        await conn.execute("DELETE FROM tenants WHERE id = 'tenant-bad'")

        print("== upgrade 004", flush=True)
        alembic("upgrade", "004")
        await assert_retired_state_absent(conn, (ACTIVE_SCHEMA, INACTIVE_SCHEMA))
        for schema, rows in before.items():
            check(await entry_rows(conn, schema) == rows, f"{schema} entries intact")

        print("== tenant created after 004", flush=True)
        new_schema = await create_current_tenant()
        check(not await column_exists(conn, new_schema, "entries", "device_id"), "new tenant DDL has no device_id")
        registered = (ACTIVE_SCHEMA, INACTIVE_SCHEMA, new_schema)

        print("== downgrade 003", flush=True)
        alembic("downgrade", "003")
        check(await version(conn) == "003", "alembic_version is 003")
        for table in RETIRED_TABLES:
            check(await table_exists(conn, f"public.{table}"), f"table {table} restored")
            check(await conn.fetchval(f"SELECT count(*) FROM {table}") == 0, f"table {table} restored empty")
        check(await table_exists(conn, "public.ix_devices_device_id"), "index ix_devices_device_id restored")
        for column in RETIRED_TENANT_COLUMNS:
            check(await column_exists(conn, "public", "tenants", column), f"tenants.{column} restored")
        tenant_row = await conn.fetchrow(
            "SELECT plan, stripe_customer_id, entry_count, storage_bytes FROM tenants WHERE id = 'tenant-1'"
        )
        check(
            tuple(tenant_row) == ("free", None, 0, 0),
            "tenant columns restored with defaults, not data",
        )
        for schema in registered:
            check(await column_exists(conn, schema, "entries", "device_id"), f"{schema}.entries.device_id restored")
            check(
                await conn.fetchval(f"SELECT count(*) FROM {schema}.entries WHERE device_id IS NOT NULL") == 0,
                f"{schema}.entries.device_id restored NULL",
            )
        for schema, rows in before.items():
            check(await entry_rows(conn, schema) == rows, f"{schema} entries intact")

        print("== upgrade 004 again", flush=True)
        alembic("upgrade", "004")
        await assert_retired_state_absent(conn, registered)
        for schema, rows in before.items():
            check(await entry_rows(conn, schema) == rows, f"{schema} entries intact")

        await check_purge_due_at(conn)
        await check_token_version(conn)
        await check_lowercase_emails(conn)
        await check_full_round_trip(conn, registered)
    finally:
        await conn.close()

    print("== alembic check", flush=True)
    alembic("check")
    print("migration smoke passed", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
