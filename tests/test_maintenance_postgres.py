"""Opt-in maintenance proofs. Set VALT_TEST_DATABASE_URL to a disposable local PostgreSQL."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import bcrypt
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from valt.server.database import get_api_key_session_factory, get_db
from valt.server.middleware.jwt_auth import create_access_token
from valt.server.models import ApiKey, AuditLog, DeletedTenant, SyncIdempotency, Tenant, User
from valt.server.services.maintenance import prune_idempotency, purge_deleted
from valt.server.services.tenant import create_tenant

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = "example-password"
KEY_SECRET = "example-secret"
NOW = datetime.now(UTC)
CUTOFF = NOW - timedelta(days=30)


@pytest.fixture
async def postgres():
    test_url = os.environ.get("VALT_TEST_DATABASE_URL")
    if not test_url:
        pytest.skip("VALT_TEST_DATABASE_URL is unset")
    url = make_url(test_url)
    if url.drivername != "postgresql+asyncpg" or url.host not in {"127.0.0.1", "::1", "localhost"} or url.query:
        pytest.fail("VALT_TEST_DATABASE_URL must use asyncpg and an explicit loopback host without query options")

    database = f"valt_test_{uuid4().hex}"
    admin = create_async_engine(url, isolation_level="AUTOCOMMIT")
    isolated_url = url.set(database=database)
    engine = create_async_engine(isolated_url)
    env = {**os.environ, "DATABASE_URL": isolated_url.render_as_string(hide_password=False)}
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{database}"'))
        try:
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=ROOT, env=env, check=True)
            yield async_sessionmaker(engine, expire_on_commit=False), env
        finally:
            await engine.dispose()
            async with admin.connect() as conn:
                await conn.execute(text(f'DROP DATABASE "{database}"'))
    finally:
        await admin.dispose()


def _hash(value):
    return bcrypt.hashpw(value.encode(), bcrypt.gensalt(rounds=4)).decode()


async def _provision(db, name, *, user_active=True, tenant_active=True, owner=None):
    if owner is None:
        owner = User(email=f"{name}@example.com", hashed_password=_hash(PASSWORD), is_active=user_active)
        db.add(owner)
        await db.flush()
    tenant = await create_tenant(db, owner.id, "Example", name)
    tenant.is_active = tenant_active
    db.add(ApiKey(tenant_id=tenant.id, key_id=name, key_hash=_hash(KEY_SECRET), name="Example key"))
    db.add(AuditLog(tenant_id=tenant.id, user_id=owner.id, action="example"))
    db.add(SyncIdempotency(tenant_id=tenant.id, key_id=name, idempotency_key="example", request_hash="example"))
    return owner, tenant


def _record(tenant, requested_at):
    return DeletedTenant(
        original_tenant_id=tenant.id,
        owner_id=tenant.owner_id,
        slug=tenant.slug,
        deletion_requested_at=requested_at,
    )


async def _schema_exists(db, schema):
    return await db.scalar(select(func.to_regnamespace(schema))) is not None


async def test_delete_and_purge_lifecycle(postgres, app, client):
    sessions, env = postgres
    async with sessions.begin() as db:
        user, tenant = await _provision(db, "example")
        _, second = await _provision(db, "second", owner=user)
        _, other = await _provision(db, "other")
        db.add(_record(tenant, CUTOFF))  # A legacy request must not shorten the new grace period.

    async def get_session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_api_key_session_factory] = lambda: sessions
    headers = {
        "Authorization": f"Bearer {create_access_token(user.id, tenant.id, user.token_version)}",
        "Origin": "http://testserver",
    }
    api_headers = {"Authorization": f"Bearer vlt_example_{KEY_SECRET}"}

    assert (await client.get("/api/v1/sync/status", headers=api_headers)).status_code == 200
    first, repeat = await asyncio.gather(
        client.delete("/api/v1/account", headers=headers), client.delete("/api/v1/account", headers=headers)
    )
    assert sorted((first.status_code, repeat.status_code)) == [200, 401]
    assert (await client.get("/api/v1/account", headers=headers)).status_code == 401
    assert (await client.get("/api/v1/sync/status", headers=api_headers)).status_code == 401
    login = await client.post("/api/v1/auth/login", json={"email": user.email, "password": PASSWORD})
    assert login.status_code == 403, login.text

    async with sessions.begin() as db:
        ids = [tenant.id, second.id]
        assert await db.scalar(select(User.is_active).where(User.id == user.id)) is False
        assert list(await db.scalars(select(Tenant.is_active).where(Tenant.id.in_(ids)))) == [False, False]
        assert list(await db.scalars(select(ApiKey.is_active).where(ApiKey.tenant_id.in_(ids)))) == [False, False]
        requests = list(await db.scalars(select(DeletedTenant).where(DeletedTenant.original_tenant_id.in_(ids))))
        assert len(requests) == 2
        assert all(request.deletion_requested_at > CUTOFF for request in requests)
        # Model a key created after its request authenticated but after deactivation committed.
        db.add(ApiKey(tenant_id=tenant.id, key_id="late", key_hash=_hash(KEY_SECRET), name="Example key"))
        await db.execute(
            update(DeletedTenant)
            .where(DeletedTenant.original_tenant_id == tenant.id)
            .values(deletion_requested_at=CUTOFF)
        )

    late_headers = {"Authorization": f"Bearer vlt_late_{KEY_SECRET}"}
    assert (await client.get("/api/v1/sync/status", headers=late_headers)).status_code == 401

    dry_run = await purge_deleted(sessions, CUTOFF, dry_run=True)
    assert (dry_run.eligible, dry_run.purged, dry_run.issues, dry_run.within_grace) == (1, 0, [], [second.id])
    async with sessions() as db:
        assert await _schema_exists(db, tenant.schema_name)
    assert (await purge_deleted(sessions, CUTOFF)).purged == 1
    async with sessions.begin() as db:
        assert await db.get(User, user.id) is not None
        assert await db.get(Tenant, second.id) is not None
        assert not await _schema_exists(db, tenant.schema_name)
        assert await db.get(Tenant, tenant.id) is None
        for model in (ApiKey, AuditLog, SyncIdempotency):
            assert await db.scalar(select(func.count()).select_from(model).where(model.tenant_id == tenant.id)) == 0
            assert await db.scalar(select(func.count()).select_from(model).where(model.tenant_id == other.id)) == 1
        await db.execute(
            update(DeletedTenant)
            .where(DeletedTenant.original_tenant_id == second.id)
            .values(deletion_requested_at=CUTOFF)
        )

    args = [sys.executable, "-m", "valt.server.maintenance", "purge-deleted", "--older-than", "30d"]
    run = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    assert "purged: 1" in run.stdout
    rerun = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    assert "purged: 0" in rerun.stdout
    async with sessions() as db:
        assert await db.get(User, user.id) is None
        assert await db.get(Tenant, second.id) is None
        assert not await _schema_exists(db, second.schema_name)
        assert await _schema_exists(db, other.schema_name)
        records = list(await db.scalars(select(DeletedTenant)))
        assert {record.original_tenant_id for record in records} == {tenant.id, second.id}
        assert all(record.purged_at and record.slug == "purged" for record in records)


async def test_purge_skips_and_rolls_back_individual_tenants(postgres):
    sessions, _ = postgres
    async with sessions.begin() as db:
        _, active_owner = await _provision(db, "activeowner", tenant_active=False)
        _, active_tenant = await _provision(db, "activetenant", user_active=False)
        _, unsafe = await _provision(db, "unsafe", user_active=False, tenant_active=False)
        _, good = await _provision(db, "good", user_active=False, tenant_active=False)
        _, blocked = await _provision(db, "blocked", user_active=False, tenant_active=False)
        unsafe.schema_name = "public"
        legacy_schema = "tenant_example"
        await db.execute(text(f'ALTER SCHEMA "{good.schema_name}" RENAME TO "{legacy_schema}"'))
        good.schema_name = legacy_schema
        db.add_all([_record(tenant, CUTOFF) for tenant in (active_owner, active_tenant, unsafe, good, blocked)])
        db.add(
            DeletedTenant(
                original_tenant_id="missing-tenant",
                owner_id=good.owner_id,
                slug="example",
                deletion_requested_at=CUTOFF,
            )
        )
        # A failure after DROP must restore both the schema and the public rows.
        await db.execute(text("CREATE TABLE example_block (tenant_id text REFERENCES tenants(id))"))
        await db.execute(text("INSERT INTO example_block VALUES (:id)"), {"id": blocked.id})

    result = await purge_deleted(sessions, CUTOFF)
    assert result.purged == 1
    assert dict(result.issues) == {
        active_owner.id: "user or tenant is active",
        active_tenant.id: "user or tenant is active",
        unsafe.id: "invalid tenant schema name",
        "missing-tenant": "tenant row missing",
        blocked.id: "database error; transaction rolled back",
    }
    async with sessions.begin() as db:
        for tenant in (active_owner, active_tenant, unsafe, blocked):
            assert await _schema_exists(db, tenant.schema_name)
            assert await db.get(Tenant, tenant.id) is not None
            assert await db.scalar(select(ApiKey.id).where(ApiKey.tenant_id == tenant.id)) is not None
            assert (
                await db.scalar(select(DeletedTenant.purged_at).where(DeletedTenant.original_tenant_id == tenant.id))
                is None
            )
        assert not await _schema_exists(db, good.schema_name)
        await db.execute(text("DROP TABLE example_block"))

    retry = await purge_deleted(sessions, CUTOFF)
    assert retry.purged == 1
    assert blocked.id not in dict(retry.issues)
    assert (await purge_deleted(sessions, CUTOFF)).purged == 0


async def test_prune_idempotency_retention(postgres):
    sessions, _ = postgres
    cutoff = NOW - timedelta(days=14)
    async with sessions.begin() as db:
        for key, created_at in (
            ("old", cutoff - timedelta(microseconds=1)),
            ("boundary", cutoff),
            ("recent", cutoff + timedelta(microseconds=1)),
        ):
            db.add(
                SyncIdempotency(
                    tenant_id="tenant-1",
                    key_id="example",
                    idempotency_key=key,
                    request_hash="example",
                    created_at=created_at,
                )
            )

    assert await prune_idempotency(sessions, cutoff, dry_run=True) == 1
    async with sessions() as db:
        assert set(await db.scalars(select(SyncIdempotency.idempotency_key))) == {"old", "boundary", "recent"}
    assert await prune_idempotency(sessions, cutoff) == 1
    async with sessions() as db:
        assert set(await db.scalars(select(SyncIdempotency.idempotency_key))) == {"boundary", "recent"}
    assert await prune_idempotency(sessions, cutoff) == 0
