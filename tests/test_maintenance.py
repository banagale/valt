from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from valt.server import maintenance
from valt.server.services.maintenance import PurgeResult, UnsafePurge, _purge_schema_name


@pytest.mark.parametrize("value", ["0d", "-1d", "30", "junk", "9999999d"])
def test_bad_duration_exits_before_maintenance(value, monkeypatch):
    run = AsyncMock()
    monkeypatch.setattr(maintenance, "_run", run)
    with pytest.raises(SystemExit, match="2"):
        maintenance.main(["purge-deleted", f"--older-than={value}"])
    run.assert_not_awaited()


def test_purge_default_and_dry_run(monkeypatch, capsys):
    purge = AsyncMock(return_value=PurgeResult(eligible=1))
    monkeypatch.setattr(maintenance, "purge_deleted", purge)
    before = datetime.now(UTC) - timedelta(days=30)

    assert maintenance.main(["purge-deleted", "--dry-run"]) == 0
    _, cutoff = purge.await_args.args
    assert before <= cutoff <= datetime.now(UTC) - timedelta(days=30)
    assert purge.await_args.kwargs == {"dry_run": True}
    assert "Eligible: 1, purged: 0" in capsys.readouterr().out


def test_purge_reports_unsafe_skips(monkeypatch, capsys):
    result = PurgeResult(purged=1, issues=[("tenant-1", "user or tenant is active")], within_grace=["tenant-2"])
    monkeypatch.setattr(maintenance, "purge_deleted", AsyncMock(return_value=result))

    assert maintenance.main(["purge-deleted"]) == 1
    captured = capsys.readouterr()
    assert "Skipped tenant tenant-1: user or tenant is active" in captured.err
    assert "Skipped tenant tenant-2: within grace period" in captured.out
    assert "purged: 1" in captured.out


@pytest.mark.parametrize(
    "name", ["public", "pg_catalog", "information_schema", "tenant_example\n", "t_example", "tenant_" + "a" * 57]
)
def test_unsafe_schema_names_are_refused(name):
    with pytest.raises(UnsafePurge, match="invalid tenant schema name"):
        _purge_schema_name(name)


@pytest.mark.parametrize("name", ["tenant_example", "t_" + "a" * 32])
def test_tenant_schema_names_are_accepted(name):
    assert _purge_schema_name(name) == name


def test_prune_accepts_non_default_retention(monkeypatch, capsys):
    prune = AsyncMock(return_value=2)
    monkeypatch.setattr(maintenance, "prune_idempotency", prune)
    before = datetime.now(UTC) - timedelta(days=14)

    assert maintenance.main(["prune-idempotency", "--older-than", "14d", "--dry-run"]) == 0
    _, cutoff = prune.await_args.args
    assert before <= cutoff <= datetime.now(UTC) - timedelta(days=14)
    assert prune.await_args.kwargs == {"dry_run": True}
    assert "Eligible idempotency records: 2, pruned: 0" in capsys.readouterr().out
