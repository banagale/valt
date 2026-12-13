"""CLI tests - verifies CLI commands using mocked SDK."""

from __future__ import annotations

import asyncio
import json
import shlex
import uuid
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import httpx
import pytest
from click.testing import CliRunner, Result
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from valt.cli import cli, err_console
from valt.client import Valt
from valt.server.middleware.rate_limit import RateLimitMiddleware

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
    result = runner.invoke(cli, ["init", "--help"], env={"VALT_API_KEY": "vlt_test_key"})
    assert result.exit_code == 0
    assert "VALT_API_KEY" in result.output
    assert "VALT_BASE_URL" in result.output
    assert "vlt_test_key" not in result.output


def test_push_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["push", "--help"])
    assert result.exit_code == 0
    assert "--file" in result.output
    help_text = " ".join(result.output.split())
    assert "same (producer, source_id) is updated" in help_text
    assert "when its content, metadata, kind or schema_version changes" in help_text


def test_pull_help() -> None:
    runner = make_runner()
    result = runner.invoke(cli, ["pull", "--help"])
    assert result.exit_code == 0
    assert "--producer" in result.output
    assert "--cursor" in result.output
    assert "--limit" in result.output
    assert "--all" in result.output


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

        result = runner.invoke(
            cli,
            ["init"],
            input="https://valt.example.com\nvlt_test_key\n",
            env={"VALT_BASE_URL": None, "VALT_API_KEY": None},
        )

    assert result.exit_code == 0, result.output
    assert "vlt_test_key" not in result.output
    mock_save.assert_called_once()
    saved = mock_save.call_args[0][0]
    assert saved["server_url"] == "https://valt.example.com"
    assert saved["api_key"] == "vlt_test_key"


@pytest.mark.parametrize(
    ("server_url", "warns"),
    [
        ("http://valt.example.com:8443", True),
        ("http://192.0.2.1:8443", True),
        ("http://127.0.0.1:8443", False),
        ("http://localhost:8443", False),
        ("http://localhost.localdomain:8443", False),
        ("http://[::1]:8443", False),
        ("https://valt.example.com", False),
    ],
)
def test_init_plain_http_warning(server_url: str, warns: bool) -> None:
    api_key = "vlt_test_key"
    warning = (
        "Warning: this server URL uses plain http, so the API key and synced "
        "data travel unencrypted. Use https for any server not on this machine."
    )
    events = MagicMock()
    with (
        patch("valt.cli.save_config") as mock_save,
        patch("valt.cli.Valt") as mock_valt,
        patch.object(err_console, "print", wraps=err_console.print) as mock_stderr,
    ):
        events.attach_mock(mock_stderr, "stderr")
        events.attach_mock(mock_valt, "client")
        client = mock_valt.return_value.__enter__.return_value
        client.health.return_value.version = "0.1.0"

        result = make_runner().invoke(cli, ["init", "--server", server_url, "--key", api_key])

    assert result.exit_code == 0, result.output
    assert api_key not in result.output
    assert warning not in " ".join(result.stdout.split())
    if warns:
        assert " ".join(result.stderr.split()) == warning
        assert events.mock_calls[:2] == [
            call.stderr(f"[yellow]{warning}[/yellow]"),
            call.client(api_key=api_key, base_url=server_url),
        ]
    else:
        assert result.stderr == ""
    client.health.assert_called_once_with()
    client.sync.status.assert_called_once_with()
    mock_save.assert_called_once_with({"server_url": server_url, "api_key": api_key})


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


def _paged_pull_transport(total: int, requests: list[httpx.Request]) -> httpx.MockTransport:
    """Serve ``total`` entries over the pull endpoint, honouring cursor and limit."""

    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req)
        assert req.url.path == "/api/v1/sync/pull"
        cursor = int(req.url.params["cursor"])
        limit = int(req.url.params["limit"])
        seqs = list(range(cursor + 1, min(cursor + limit, total) + 1))
        entries = [
            {
                "id": str(uuid.UUID(int=seq)),
                "change_seq": seq,
                "producer": "example",
                "kind": "note",
                "source_id": f"pd-{seq}",
                "content": f"entry {seq}",
                "metadata": None,
                "schema_version": 1,
                "version": 1,
                "is_deleted": seq == total,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            }
            for seq in seqs
        ]
        next_cursor = seqs[-1] if seqs else cursor
        return httpx.Response(
            200, json={"entries": entries, "next_cursor": next_cursor, "has_more": next_cursor < total}
        )

    return httpx.MockTransport(handler)


def _invoke_pull(args: list[str], total: int) -> tuple[Result, list[httpx.Request]]:
    requests: list[httpx.Request] = []
    http = httpx.Client(base_url="https://valt.example.com", transport=_paged_pull_transport(total, requests))
    with patch("valt.cli.Valt.from_config", return_value=Valt(api_key="vlt_test", http_client=http)):
        result = make_runner().invoke(cli, ["pull", *args])
    return result, requests


def test_pull_all_writes_every_page_in_order(tmp_path: Path) -> None:
    out_file = tmp_path / "entries.json"

    result, requests = _invoke_pull(["--all", "--cursor", "0", "--out", str(out_file)], total=250)

    assert result.exit_code == 0, result.output
    assert [int(r.url.params["cursor"]) for r in requests] == [0, 100, 200]
    assert {r.url.params["limit"] for r in requests} == {"100"}
    data = json.loads(out_file.read_text())
    assert isinstance(data, list)
    assert [e["change_seq"] for e in data] == list(range(1, 251))
    assert data[-1]["is_deleted"] is True
    assert "Wrote 250 entries" in result.output
    assert "next_cursor: 250 | has_more: False" in result.output


def test_pull_all_json_output_reports_final_cursor() -> None:
    result, requests = _invoke_pull(["--all", "--limit", "60", "--cursor", "20", "--json"], total=150)

    assert result.exit_code == 0, result.output
    assert [int(r.url.params["cursor"]) for r in requests] == [20, 80, 140]
    payload = json.loads(result.output)
    assert [e["change_seq"] for e in payload["entries"]] == list(range(21, 151))
    assert payload["next_cursor"] == 150
    assert payload["has_more"] is False


def test_pull_without_all_fetches_one_page() -> None:
    result, requests = _invoke_pull(["--json"], total=150)

    assert result.exit_code == 0, result.output
    assert len(requests) == 1
    payload = json.loads(result.output)
    assert len(payload["entries"]) == 100
    assert payload["has_more"] is True


def test_pull_all_writes_nothing_when_a_page_fails(tmp_path: Path) -> None:
    out_file = tmp_path / "entries.json"
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(200, json={"entries": [], "next_cursor": 100, "has_more": True})
        return httpx.Response(500, json={"detail": "boom"})

    http = httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler))
    with patch("valt.cli.Valt.from_config", return_value=Valt(api_key="vlt_test", http_client=http)):
        result = make_runner().invoke(cli, ["pull", "--all", "--out", str(out_file)])

    assert result.exit_code == 1
    assert not out_file.exists()


def test_pull_all_retries_current_page_at_server_rate_limit() -> None:
    pages: list[httpx.Request] = []
    paged = _paged_pull_transport(125, pages)
    app = FastAPI()
    app.add_middleware(RateLimitMiddleware)
    attempts: list[tuple[int, int, str | None]] = []
    now = 100.0

    def advance(seconds: int) -> None:
        nonlocal now
        now += seconds

    @app.get("/api/v1/sync/pull")
    async def pull_page(cursor: int, limit: int, producers: str, kinds: str) -> JSONResponse:
        req = httpx.Request(
            "GET",
            "https://valt.example.com/api/v1/sync/pull",
            params={"cursor": cursor, "limit": limit, "producers": producers, "kinds": kinds},
        )
        assert (producers, kinds) == ("example", "note")
        return JSONResponse(paged.handle_request(req).json())

    def handler(req: httpx.Request) -> httpx.Response:
        async def fetch() -> httpx.Response:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as ac:
                return await ac.get(req.url)

        response = asyncio.run(fetch())
        attempts.append((int(req.url.params["cursor"]), response.status_code, response.headers.get("retry-after")))
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    with (
        httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler)) as http,
        patch("valt.cli.Valt.from_config", return_value=Valt(api_key="vlt_test", http_client=http)),
        patch("valt.server.middleware.rate_limit.time") as clock,
        patch("valt.cli.sleep", side_effect=advance) as sleep,
    ):
        clock.monotonic.side_effect = lambda: now
        result = make_runner().invoke(
            cli, ["pull", "--all", "--limit", "1", "--producer", "example", "--kind", "note", "--json"]
        )

    assert result.exit_code == 0, result.output
    assert attempts[:120] == [(cursor, 200, None) for cursor in range(120)]
    assert attempts[120:] == [
        (120, 429, "1"),
        (120, 200, None),
        (121, 200, None),
        (122, 429, "1"),
        (122, 200, None),
        (123, 200, None),
        (124, 429, "1"),
        (124, 200, None),
    ]
    assert sleep.call_args_list == [call(1)] * 3
    assert [entry["change_seq"] for entry in json.loads(result.stdout)["entries"]] == list(range(1, 126))


@pytest.mark.parametrize(
    ("args", "retry_after", "waits"),
    [(["--all"], "30", [call(30)] * 5), (["--all"], "31", []), (["--all"], "invalid", []), ([], "1", [])],
)
def test_pull_rate_limit_retry_is_bounded(args: list[str], retry_after: str, waits: list) -> None:
    requests = []

    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(req.url.params["cursor"])
        return httpx.Response(429, json={"detail": "Rate limit exceeded"}, headers={"Retry-After": retry_after})

    with (
        httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler)) as http,
        patch("valt.cli.Valt.from_config", return_value=Valt(api_key="vlt_test", http_client=http)),
        patch("valt.cli.sleep") as sleep,
    ):
        result = make_runner().invoke(cli, ["pull", "--cursor", "42", *args])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert requests == ["42"] * (len(waits) + 1)
    assert sleep.call_args_list == waits


@pytest.mark.parametrize("mode", [[], ["--all"]])
@pytest.mark.parametrize(
    "filters",
    [
        [],
        ["--producer", "example producer"],
        ["--kind", "example's kind"],
        ["--producer", "example $(command)", "--kind", "example;kind"],
    ],
)
def test_pull_stale_cursor_prints_resync_command(mode: list[str], filters: list[str]) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"error": "stale_cursor", "detail": "Cursor is ahead of the server"},
            headers={"X-Request-ID": "example-request"},
        )

    with (
        httpx.Client(base_url="https://valt.example.com", transport=httpx.MockTransport(handler)) as http,
        patch("valt.cli.Valt.from_config", return_value=Valt(api_key="vlt_test", http_client=http)),
    ):
        result = make_runner().invoke(cli, ["pull", *mode, "--cursor", "42", *filters])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "cursor is ahead of the server (restored from backup?)." in result.stderr
    assert result.stderr.splitlines()[-1] == shlex.join(["valt", "pull", "--all", "--cursor", "0", *filters])
    assert "request_id: example-request" in result.stderr


# ---------------------------------------------------------------------------
# status: mocked SDK
# ---------------------------------------------------------------------------


def test_status_prints_sdk_error_as_text() -> None:
    from valt.client import ValtResponseError

    error = ValtResponseError("200: [example] invalid response", status_code=200, request_id="example-request")
    with patch("valt.cli.Valt.from_config", side_effect=error):
        result = make_runner().invoke(cli, ["status"])

    assert result.exit_code == 1
    assert result.stderr == "Error: 200: [example] invalid response (request_id: example-request)\n"


def test_status_with_config(tmp_path: Path) -> None:
    mock_status_resp = MagicMock()
    mock_status_resp.total_entries = 5
    mock_status_resp.entries_by_producer = {"claude": 3, "cursor": 2}
    mock_status_resp.entries_by_kind = {"note": 4, "cmd": 1}
    mock_status_resp.highest_change_seq = 7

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
    assert "Device" not in result.output


def test_status_json_has_no_devices(tmp_path: Path) -> None:
    from valt.client import SyncStatus

    status_resp = SyncStatus(
        total_entries=3,
        entries_by_producer={"example": 3},
        entries_by_kind={"task": 3},
        highest_change_seq=9,
    )

    runner = make_runner()
    with patch("valt.cli.Valt") as mock_valt_cls:
        mock_instance = MagicMock()
        mock_instance.sync.status.return_value = status_resp
        mock_instance.__enter__ = MagicMock(return_value=mock_instance)
        mock_instance.__exit__ = MagicMock(return_value=False)
        mock_valt_cls.from_config.return_value = mock_instance

        result = runner.invoke(cli, ["status", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "total_entries": 3,
        "entries_by_producer": {"example": 3},
        "entries_by_kind": {"task": 3},
        "highest_change_seq": 9,
    }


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


@pytest.mark.parametrize(
    "flags",
    [
        [],
        ["--server", "https://valt.example.com/", "--key", "vlt_test_flag_key"],
    ],
)
def test_init_non_interactive(tmp_path: Path, flags: list[str]) -> None:
    """Use environment defaults without prompts and give flags precedence."""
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
        result = runner.invoke(
            cli,
            ["init", *flags],
            env={"VALT_BASE_URL": "https://env.example.com/", "VALT_API_KEY": "vlt_test_env_key"},
        )

    assert result.exit_code == 0, result.output
    assert "vlt_test_env_key" not in result.output
    assert "vlt_test_flag_key" not in result.output
    server_url, api_key = (
        ("https://valt.example.com", "vlt_test_flag_key") if flags else ("https://env.example.com", "vlt_test_env_key")
    )
    mock_valt_cls.assert_called_once_with(api_key=api_key, base_url=server_url)
    mock_save.assert_called_once_with({"server_url": server_url, "api_key": api_key})


def test_short_help_flag() -> None:
    result = make_runner().invoke(cli, ["push", "-h"])
    assert result.exit_code == 0
    assert "source_id" in result.output


def test_pull_rejects_bad_limit_and_cursor_locally() -> None:
    runner = make_runner()
    assert runner.invoke(cli, ["pull", "--limit", "0"]).exit_code == 2
    assert runner.invoke(cli, ["pull", "--cursor", "-1"]).exit_code == 2


@pytest.mark.parametrize(
    ("args", "path", "service", "method"),
    [
        (["pull"], "/api/v1/sync/pull", "sync", "pull"),
        (["search", "hello"], "/api/v1/search", "search", "query"),
    ],
)
def test_limit_matches_server(app: FastAPI, args: list[str], path: str, service: str, method: str) -> None:
    parameters = app.openapi()["paths"][path]["get"]["parameters"]
    limit_schema = next(parameter["schema"] for parameter in parameters if parameter["name"] == "limit")
    cap = limit_schema["maximum"]

    runner = make_runner()
    with patch("valt.cli.Valt.from_config") as from_config:
        for invalid in (limit_schema["minimum"] - 1, cap + 1):
            result = runner.invoke(cli, [*args, "--limit", str(invalid)])
            assert result.exit_code == 2, result.output
            assert "Invalid value for '--limit'" in result.output
        from_config.assert_not_called()

        client = from_config.return_value.__enter__.return_value
        request = getattr(getattr(client, service), method)
        request.return_value.model_dump.return_value = {}
        result = runner.invoke(cli, [*args, "--limit", str(cap), "--json"])

    assert result.exit_code == 0, result.output
    assert request.call_args.kwargs["limit"] == cap


def test_search_rejects_empty_query() -> None:
    result = make_runner().invoke(cli, ["search", "  "])
    assert result.exit_code == 2
    assert "must not be empty" in result.output


def test_highlight_renders_bold_without_markup() -> None:
    from valt.cli import _highlight

    text = _highlight("slow <b>tomato</b> [red]soup[/red]")
    assert text.plain == "slow tomato [red]soup[/red]"
    assert any(span.style == "bold yellow" for span in text.spans)


def test_init_rejects_empty_key_and_bad_scheme() -> None:
    runner = make_runner()
    empty = runner.invoke(cli, ["init", "--server", "https://valt.example.com", "--key", ""])
    assert empty.exit_code == 2
    assert "must not be empty" in empty.output
    no_scheme = runner.invoke(cli, ["init", "--server", "localhost:8443", "--key", "vlt_test_key"])
    assert no_scheme.exit_code == 2
    assert "http://" in no_scheme.output


def test_init_without_input_points_at_flags() -> None:
    result = make_runner().invoke(cli, ["init"], input="", env={"VALT_BASE_URL": None, "VALT_API_KEY": None})
    assert result.exit_code == 2
    assert "--server and --key" in result.output


def test_push_rejects_non_object_and_non_string_content(tmp_path: Path) -> None:
    runner = make_runner()
    bad = tmp_path / "bad.json"
    bad.write_text("[1, 2]")
    result = runner.invoke(cli, ["push", "--file", str(bad)])
    assert result.exit_code == 1
    assert "not a JSON object" in result.output
    bad.write_text('[{"producer": "p", "kind": "k", "source_id": "s", "content": {"a": 1}}]')
    result = runner.invoke(cli, ["push", "--file", str(bad)])
    assert result.exit_code == 1
    assert "content must be a string" in result.output


def test_commands_without_server_url_explain_how_to_set_one(tmp_path: Path) -> None:
    """A config with no server_url fails with a pointer to valt init --server."""
    config = tmp_path / "config.json"
    config.write_text('{"api_key": "vlt_test_key"}')
    with patch("valt.client.config.default_config_path", return_value=config):
        result = make_runner().invoke(cli, ["status"])
    assert result.exit_code == 1
    assert "valt init --server" in " ".join(result.output.split())
