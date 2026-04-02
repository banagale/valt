"""CLI tests."""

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
    with patch("valt.cli.CONFIG_PATH", fake_config):
        result = runner.invoke(cli, ["status"])
    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# init: mocked HTTP
# ---------------------------------------------------------------------------


def test_init_success(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"status": "ok", "version": "0.1.0"}
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.get.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["init"], input="https://valt.example.com\nvlt_test_key\n")

    assert result.exit_code == 0, result.output
    assert fake_config.exists()
    cfg = json.loads(fake_config.read_text())
    assert cfg["server_url"] == "https://valt.example.com"
    assert cfg["api_key"] == "vlt_test_key"


# ---------------------------------------------------------------------------
# push: mocked HTTP
# ---------------------------------------------------------------------------


def test_push_json_array(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    entries = [
        {"producer": "test", "kind": "note", "source_id": "1", "content": "hello"},
        {"producer": "test", "kind": "note", "source_id": "2", "content": "world"},
    ]
    entry_file = tmp_path / "entries.json"
    entry_file.write_text(json.dumps(entries))

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"created": 2, "updated": 0, "skipped": 0, "deleted": 0}
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.post.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["push", "--file", str(entry_file)])

    assert result.exit_code == 0, result.output
    assert "Created: 2" in result.output


def test_push_jsonl(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    lines = [
        json.dumps({"producer": "test", "kind": "note", "source_id": "1", "content": "hello"}),
        json.dumps({"producer": "test", "kind": "note", "source_id": "2", "content": "world"}),
    ]
    entry_file = tmp_path / "entries.jsonl"
    entry_file.write_text("\n".join(lines))

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"created": 2, "updated": 0, "skipped": 0, "deleted": 0}
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.post.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["push", "--file", str(entry_file)])

    assert result.exit_code == 0, result.output
    assert "Created: 2" in result.output


def test_push_missing_fields(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    entry_file = tmp_path / "bad.json"
    entry_file.write_text(json.dumps([{"producer": "test"}]))  # missing kind, source_id, content

    runner = make_runner()
    with patch("valt.cli.CONFIG_PATH", fake_config):
        result = runner.invoke(cli, ["push", "--file", str(entry_file)])

    assert result.exit_code != 0


# ---------------------------------------------------------------------------
# pull: mocked HTTP
# ---------------------------------------------------------------------------


def test_pull_stdout(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "entries": [{"id": "abc", "producer": "test", "kind": "note"}],
        "next_cursor": 42,
        "has_more": False,
    }
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.get.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["pull"])

    assert result.exit_code == 0, result.output
    # Use only the stdout portion (runner mixes stderr in result.output by default,
    # but the JSON block is always the first complete [...] structure)
    stdout_only = result.output.split("next_cursor")[0].rstrip()
    parsed = json.loads(stdout_only)
    assert isinstance(parsed, list)


def test_pull_to_file(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    out_file = tmp_path / "out.json"

    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "entries": [{"id": "abc", "producer": "test"}],
        "next_cursor": 10,
        "has_more": False,
    }
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.get.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["pull", "--out", str(out_file)])

    assert result.exit_code == 0, result.output
    assert out_file.exists()
    data = json.loads(out_file.read_text())
    assert len(data) == 1


# ---------------------------------------------------------------------------
# status: mocked HTTP
# ---------------------------------------------------------------------------


def test_status_with_config(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "total_entries": 5,
        "entries_by_producer": {"claude": 3, "cursor": 2},
        "entries_by_kind": {"note": 4, "cmd": 1},
        "highest_change_seq": 7,
        "devices": [],
    }
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.get.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["status"])

    assert result.exit_code == 0, result.output
    assert "5" in result.output


# ---------------------------------------------------------------------------
# search: mocked HTTP
# ---------------------------------------------------------------------------


def test_search_no_results(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    mock_resp = MagicMock()
    mock_resp.json.return_value = {"results": [], "total": 0}
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.get.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["search", "hello"])

    assert result.exit_code == 0, result.output
    assert "No results" in result.output


def test_search_with_results(tmp_path: Path) -> None:
    fake_config = tmp_path / "config.json"
    fake_config.write_text(json.dumps({"server_url": "https://valt.example.com", "api_key": "vlt_key"}))

    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "results": [
            {
                "id": "abc",
                "producer": "claude",
                "kind": "note",
                "source_id": "n1",
                "content": "hello world",
                "headline": "...hello world...",
                "metadata": None,
            }
        ],
        "total": 1,
    }
    mock_resp.raise_for_status.return_value = None

    runner = make_runner()
    with (
        patch("valt.cli.CONFIG_PATH", fake_config),
        patch("httpx.Client") as mock_client_cls,
    ):
        mock_client = MagicMock()
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        mock_client.get.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        result = runner.invoke(cli, ["search", "hello"])

    assert result.exit_code == 0, result.output
    assert "claude" in result.output
