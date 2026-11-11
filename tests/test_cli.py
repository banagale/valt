"""CLI tests - verifies CLI commands using mocked SDK."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from valt.cli import cli

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_runner() -> CliRunner:
    return CliRunner()


def _mock_valt_from_config(mock_client: MagicMock) -> MagicMock:
    """Patch Valt.from_config to return a mock Valt instance."""
    mock_valt = MagicMock()
    mock_valt.sync = mock_client
    mock_valt.search = mock_client
    return mock_valt


# ---------------------------------------------------------------------------
# Top-level
# ---------------------------------------------------------------------------


def test_version() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["--version"])
    assert result.exit_code == 0
    assert "0.1.0" in result.output


def test_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "valt" in result.output.lower()


# ---------------------------------------------------------------------------
# Subcommand --help
# ---------------------------------------------------------------------------


def test_init_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["init", "--help"])
    assert result.exit_code == 0
    assert "init" in result.output.lower() or "setup" in result.output.lower()


def test_push_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["push", "--help"])
    assert result.exit_code == 0
    assert "--file" in result.output


def test_pull_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["pull", "--help"])
    assert result.exit_code == 0
    assert "--producer" in result.output
    assert "--cursor" in result.output
    assert "--limit" in result.output


def test_status_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["status", "--help"])
    assert result.exit_code == 0


def test_search_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["search", "--help"])
    assert result.exit_code == 0
    assert "query" in result.output.lower()


# ---------------------------------------------------------------------------
# status: no config
# ---------------------------------------------------------------------------


def test_status_no_config(tmp_path: Path) -> None:
    """status exits with error when config is missing."""
    runner = make_runner()
    fake_config = tmp_path / "config.json"
    with patch("valt.client.config.default_config_path", return_value=fake_config):
        result = runner.invoke(cli, ["status"])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# init: mocked SDK
# ---------------------------------------------------------------------------


def test_init_success(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"

    mock_health = MagicMock()
    mock_health.version = "0.1.0"

    mock_status = MagicMock()

    runner = make_runner()
    with (
        patch("valt.cli.save_config") as mock_save,
        patch("valt.cli.default_config_path", return_value=fake_config),
        patch("valt.cli.Valt") as mock_valt_cls,
    ):
        mock_instance = MagicMock()
        mock_instance.health.return_value = mock_health
        mock_instance.sync.status.return_value = mock_status
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.return_value = mock_instance

        result = runner.invoke(cli, ["init"], input="https://valt.example.com\nvlt_test_key\n")

    assert result.exit_code == 0, result.output
    mock_save.assert_called_once()
    saved = mock_save.call_args[0][0]
    assert saved["server_url"] == "https://valt.example.com"
    assert saved["api_key"] == "vlt_test_key"


# ---------------------------------------------------------------------------
# push: mocked SDK
# ---------------------------------------------------------------------------


def test_push_json_array(tmp_path: Path) -> None:
    entries = [
        {"producer": "test", "kind": "note", "source_id": "1", "content": "hello"},
        {"producer": "test", "kind": "note", "source_id": "2", "content": "world"},
    ]
    entry_file = tmp_path / "entries.json"
    entry_file.write_text(json.dumps(entries))

    mock_push_resp = MagicMock()
    mock_push_resp.created = 2
    mock_push_resp.updated = 0
    mock_push_resp.skipped = 0
    mock_push_resp.deleted = 0

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.sync.push.return_value = mock_push_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["push", "--file", str(entry_file)])

    assert result.exit_code == 0, result.output
    assert "Created: 2" in result.output


def test_push_jsonl(tmp_path: Path) -> None:
    lines = [
        json.dumps({"producer": "test", "kind": "note", "source_id": "1", "content": "hello"}),
        json.dumps({"producer": "test", "kind": "note", "source_id": "2", "content": "world"}),
    ]
    entry_file = tmp_path / "entries.jsonl"
    entry_file.write_text("\n".join(lines))

    mock_push_resp = MagicMock()
    mock_push_resp.created = 2
    mock_push_resp.updated = 0
    mock_push_resp.skipped = 0
    mock_push_resp.deleted = 0

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.sync.push.return_value = mock_push_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["push", "--file", str(entry_file)])

    assert result.exit_code == 0, result.output
    assert "Created: 2" in result.output


def test_push_missing_fields(tmp_path: Path) -> None:
    entry_file = tmp_path / "bad.json"
    entry_file.write_text(json.dumps([{"producer": "test"}]))

    runner = make_runner()
    result = runner.invoke(cli, ["push", "--file", str(entry_file)])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# pull: mocked SDK
# ---------------------------------------------------------------------------


def test_pull_stdout(tmp_path: Path) -> None:
    mock_entry = MagicMock()
    mock_entry.model_dump.return_value = {"id": "abc", "producer": "test", "kind": "note"}

    mock_pull_resp = MagicMock()
    mock_pull_resp.entries = [mock_entry]
    mock_pull_resp.next_cursor = 42
    mock_pull_resp.has_more = False

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.sync.pull.return_value = mock_pull_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["pull"])

    assert result.exit_code == 0, result.output
    stdout_only = result.output.split("next_cursor")[0].rstrip()
    parsed = json.loads(stdout_only)
    assert isinstance(parsed, list)


def test_pull_to_file(tmp_path: Path) -> None:
    out_file = tmp_path / "out.json"

    mock_entry = MagicMock()
    mock_entry.model_dump.return_value = {"id": "abc", "producer": "test"}

    mock_pull_resp = MagicMock()
    mock_pull_resp.entries = [mock_entry]
    mock_pull_resp.next_cursor = 10
    mock_pull_resp.has_more = False

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.sync.pull.return_value = mock_pull_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["pull", "--out", str(out_file)])

    assert result.exit_code == 0, result.output
    assert out_file.exists()
    data = json.loads(out_file.read_text())
    assert len(data) == 1


# ---------------------------------------------------------------------------
# status: mocked SDK
# ---------------------------------------------------------------------------


def test_status_with_config(tmp_path: Path) -> None:
    mock_status_resp = MagicMock()
    mock_status_resp.total_entries = 5
    mock_status_resp.entries_by_producer = {"claude": 3, "cursor": 2}
    mock_status_resp.entries_by_kind = {"note": 4, "cmd": 1}
    mock_status_resp.highest_change_seq = 7
    mock_status_resp.devices = []

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.sync.status.return_value = mock_status_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["status"])

    assert result.exit_code == 0, result.output
    assert "5" in result.output


# ---------------------------------------------------------------------------
# search: mocked SDK
# ---------------------------------------------------------------------------


def test_search_no_results(tmp_path: Path) -> None:
    mock_search_resp = MagicMock()
    mock_search_resp.results = []
    mock_search_resp.total = 0

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.search.query.return_value = mock_search_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["search", "hello"])

    assert result.exit_code == 0, result.output
    assert "No results" in result.output


def test_search_with_results(tmp_path: Path) -> None:
    mock_hit = MagicMock()
    mock_hit.producer = "claude"
    mock_hit.kind = "note"
    mock_hit.source_id = "n1"
    mock_hit.headline = "...hello world..."
    mock_hit.content = "hello world"

    mock_search_resp = MagicMock()
    mock_search_resp.results = [mock_hit]
    mock_search_resp.total = 1

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.search.query.return_value = mock_search_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["search", "hello"])

    assert result.exit_code == 0, result.output
    assert "claude" in result.output


def test_init_non_interactive_flags(tmp_path: Path) -> None:
    """--server and --key skip both prompts and are what gets saved."""
    mock_health = MagicMock()
    mock_health.version = "0.1.0"
    runner = make_runner()
    with (
        patch("valt.cli.save_config") as mock_save,
        patch("valt.cli.default_config_path", return_value=tmp_path / "config.json"),
        patch("valt.cli.Valt") as mock_valt_cls,
    ):
        mock_instance = MagicMock()
        mock_instance.health.return_value = mock_health
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.return_value = mock_instance
        result = runner.invoke(cli, ["init", "--server", "https://valt.example.com/", "--key", "vlt_test_key"])

    assert result.exit_code == 0, result.output
    mock_valt_cls.assert_called_once_with(api_key="vlt_test_key", base_url="https://valt.example.com")
    mock_save.assert_called_once_with({"server_url": "https://valt.example.com", "api_key": "vlt_test_key"})
