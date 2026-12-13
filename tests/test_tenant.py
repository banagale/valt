"""Tenant provisioning: schema names must fit PostgreSQL's 63-char limit."""

from __future__ import annotations

import re
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from valt.server.services.tenant import create_tenant, schema_name_for_tenant
from valt.server.services.tenant_schema import validate_schema_name

SCHEMA_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


def _mock_db() -> MagicMock:
    db = MagicMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.execute = AsyncMock()
    return db


def test_schema_name_for_tenant_is_short_and_valid() -> None:
    name = schema_name_for_tenant(str(uuid4()))
    assert len(name) == 34
    assert SCHEMA_RE.match(name)
    assert validate_schema_name(name) == name


def test_schema_name_for_tenant_rejects_non_uuid() -> None:
    with pytest.raises(ValueError):
        schema_name_for_tenant("x; DROP SCHEMA public")


@pytest.mark.asyncio
async def test_create_tenant_long_slug_gets_schema_name_within_limit() -> None:
    """A 64-char email local part used to yield an 80-char schema name."""
    slug = f"{'a' * 64}-deadbeef"
    db = _mock_db()

    tenant = await create_tenant(db, user_id="user-1", name="a" * 64, slug=slug)

    assert len(tenant.schema_name) <= 63
    assert SCHEMA_RE.match(tenant.schema_name)
    assert tenant.schema_name == f"t_{tenant.id.replace('-', '')}"
    assert tenant.slug == slug

    # Every identifier in the emitted DDL must survive without truncation.
    ddl = " ".join(str(call.args[0]) for call in db.execute.await_args_list)
    assert f"CREATE SCHEMA IF NOT EXISTS {tenant.schema_name}" in ddl
    for identifier in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", ddl):
        assert len(identifier) <= 63, identifier


@pytest.mark.asyncio
async def test_two_tenants_with_same_long_prefix_get_distinct_schemas() -> None:
    first = await create_tenant(_mock_db(), "u1", "n", f"{'a' * 64}-00000001")
    second = await create_tenant(_mock_db(), "u2", "n", f"{'a' * 64}-00000002")
    assert first.schema_name[:63] != second.schema_name[:63]


@pytest.mark.asyncio
async def test_new_tenant_entries_table_has_no_device_id() -> None:
    db = _mock_db()

    await create_tenant(db, user_id="user-1", name="example", slug="example")

    ddl = " ".join(str(call.args[0]) for call in db.execute.await_args_list)
    assert ".entries (" in ddl
    assert "device_id" not in ddl
