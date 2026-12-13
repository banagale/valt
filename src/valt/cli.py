"""Valt CLI entry point."""

from __future__ import annotations

import ipaddress
import json
import re
import shlex
import sys
from pathlib import Path
from time import sleep
from typing import Any
from urllib.parse import urlsplit

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from valt import __version__
from valt.client import PullResponse, SyncEntry, Valt, ValtError, ValtRateLimitError, ValtStaleCursorError
from valt.client.config import default_config_path, save_config
from valt.client.services.sync import SyncService

console = Console()
err_console = Console(stderr=True)

# Match the server's query limits without importing server dependencies.
MAX_PULL_LIMIT = 1000
MAX_SEARCH_LIMIT = 200
MAX_PULL_RETRIES = 5
MAX_PULL_RETRY_WAIT = 30


def _handle_error(exc: ValtError, message_override: str | None = None, *, recovery_command: str | None = None) -> None:
    """Print a user-friendly error and exit."""
    message = Text()
    message.append("Error: ", style="bold red")
    message.append(message_override if message_override is not None else str(exc))
    if exc.request_id:
        message.append(f" (request_id: {exc.request_id})")
    err_console.print(message)
    if recovery_command is not None:
        click.echo(recovery_command, err=True)
    sys.exit(1)


# ---------------------------------------------------------------------------
# CLI root
# ---------------------------------------------------------------------------


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=__version__)
def cli() -> None:
    """Valt: cloud sync for CLI AI tools.

    Run `valt init` once to save a server URL and API key, then push, pull,
    status and search use that config (~/.config/valt/config.json).
    """


# ---------------------------------------------------------------------------
# valt init
# ---------------------------------------------------------------------------


def _is_plaintext_remote(server_url: str) -> bool:
    """Return whether the URL uses plain HTTP to a remote host."""
    parts = urlsplit(server_url)
    if parts.scheme.lower() != "http":
        return False
    host = (parts.hostname or "").lower()
    if host in {"localhost", "localhost.localdomain"}:
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


@cli.command()
@click.option(
    "--server", "server_opt", envvar="VALT_BASE_URL", show_envvar=True, help="Valt server URL. Prompts if unset."
)
@click.option(
    "--key", "key_opt", envvar="VALT_API_KEY", show_envvar=True, help="API key. Prompts with hidden input if unset."
)
def init(server_opt: str | None, key_opt: str | None) -> None:
    """Interactive setup: configure server URL and API key.

    Flags take precedence over environment variables. Setup prompts for
    any missing value.
    """
    console.print(Panel("[bold]Valt Setup[/bold]", expand=False))

    if server_opt is not None and not server_opt.strip():
        raise click.BadParameter("must not be empty", param_hint="--server")
    if key_opt is not None and not key_opt.strip():
        raise click.BadParameter("must not be empty", param_hint="--key")
    try:
        server_url = (server_opt or click.prompt("Server URL (e.g. https://valt.example.com)")).strip().rstrip("/")
        api_key = (key_opt or click.prompt("API key", hide_input=True)).strip()
    except click.Abort:
        raise click.UsageError(
            "No input to prompt from: pass --server and --key or set VALT_BASE_URL and VALT_API_KEY."
        ) from None
    if not server_url.startswith(("http://", "https://")):
        raise click.BadParameter(f"{server_url!r} must start with http:// or https://", param_hint="--server")
    if _is_plaintext_remote(server_url):
        err_console.print(
            "[yellow]Warning: this server URL uses plain http, so the API key and synced "
            "data travel unencrypted. Use https for any server not on this machine.[/yellow]"
        )

    console.print(f"\nValidating connection to [bold]{server_url}[/bold]...")

    try:
        with Valt(api_key=api_key, base_url=server_url) as client:
            health = client.health()
            console.print("Validating API key...")
            client.sync.status()
    except ValtError as exc:
        _handle_error(exc)
        return

    config: dict[str, str] = {
        "server_url": server_url,
        "api_key": api_key,
    }
    save_config(config)

    console.print(f"\n[green]Connected.[/green] Server version: {health.version}")
    console.print(f"Config saved to [bold]{default_config_path()}[/bold]")


# ---------------------------------------------------------------------------
# valt push
# ---------------------------------------------------------------------------


@cli.command()
@click.option(
    "--file",
    "file_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="JSON array or JSONL file of entries.",
)
@click.option("--json-output", "--json", "json_output", is_flag=True, default=False, help="Output as JSON.")
def push(file_path: str, json_output: bool) -> None:
    """Push entries from a JSON or JSONL file to the server.

    The file is a JSON array of entry objects, or one object per line (JSONL).
    Each entry needs producer, kind, source_id and content (a string).
    Optional: metadata (object), schema_version (int, default 1) and
    is_deleted (true sends a tombstone; content is still required).

    \b
    Example line:
      {"producer": "example", "kind": "note", "source_id": "pd-1", "content": "hello"}

    An existing live entry with the same (producer, source_id) is updated
    when its content, metadata, kind or schema_version changes and skipped
    when all four match.
    """
    path = Path(file_path)
    raw = path.read_text()
    entries: list[dict[str, Any]] = []

    # Try JSON array first, then JSONL
    stripped = raw.strip()
    if stripped.startswith("["):
        try:
            entries = json.loads(stripped)
        except json.JSONDecodeError as exc:
            err_console.print(f"[bold red]Error:[/bold red] Failed to parse JSON: {exc}")
            sys.exit(1)
    else:
        for lineno, line in enumerate(stripped.splitlines(), start=1):
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError as exc:
                err_console.print(f"[bold red]Error:[/bold red] Invalid JSON on line {lineno}: {exc}")
                sys.exit(1)

    if not entries:
        err_console.print("[bold red]Error:[/bold red] No entries found in file.")
        sys.exit(1)

    if not isinstance(entries, list):
        err_console.print("[bold red]Error:[/bold red] Expected a JSON array of entry objects.")
        sys.exit(1)

    # Validate shape and required fields
    required = {"producer", "kind", "source_id", "content"}
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            err_console.print(f"[bold red]Error:[/bold red] Entry {i} is not a JSON object.")
            sys.exit(1)
        if "content" in entry and not isinstance(entry["content"], str):
            err_console.print(
                f"[bold red]Error:[/bold red] Entry {i}: content must be a string "
                "(serialize structured data with json.dumps)."
            )
            sys.exit(1)
        missing = required - set(entry.keys())
        if missing:
            err_console.print(
                f"[bold red]Error:[/bold red] Entry {i} is missing required fields: {', '.join(sorted(missing))}"
            )
            sys.exit(1)

    err_console.print(f"Pushing [bold]{len(entries)}[/bold] entries...")
    try:
        with Valt.from_config() as client:
            result = client.sync.push(entries=entries)
    except ValtError as exc:
        _handle_error(exc)
        return

    if json_output:
        click.echo(json.dumps(result.model_dump(), default=str))
    else:
        console.print(
            f"[green]Done.[/green] "
            f"Created: {result.created}, "
            f"Updated: {result.updated}, "
            f"Skipped: {result.skipped}, "
            f"Deleted: {result.deleted}"
        )


# ---------------------------------------------------------------------------
# valt pull
# ---------------------------------------------------------------------------


def _pull_page_with_retry(
    sync: SyncService, cursor: int, limit: int, producers: list[str] | None, kinds: list[str] | None
) -> PullResponse:
    for _ in range(MAX_PULL_RETRIES):
        try:
            return sync.pull(cursor=cursor, limit=limit, producers=producers, kinds=kinds)
        except ValtRateLimitError as exc:
            if exc.retry_after is None or exc.retry_after > MAX_PULL_RETRY_WAIT or exc.retry_after < 1:
                raise
            sleep(exc.retry_after)
    return sync.pull(cursor=cursor, limit=limit, producers=producers, kinds=kinds)


@cli.command()
@click.option("--producer", default=None, help="Filter by producer name.")
@click.option("--kind", default=None, help="Filter by kind.")
@click.option(
    "--cursor",
    default=0,
    show_default=True,
    type=click.IntRange(min=0),
    help="Return entries with change_seq greater than this.",
)
@click.option(
    "--limit",
    default=100,
    show_default=True,
    type=click.IntRange(min=1, max=MAX_PULL_LIMIT),
    help="Maximum number of entries to return (with --all, entries per request).",
)
@click.option(
    "--all",
    "pull_all",
    is_flag=True,
    default=False,
    help="Follow has_more and fetch every page, in order, into one result.",
)
@click.option("--out", "out_path", default=None, type=click.Path(), help="Write output to this file instead of stdout.")
@click.option(
    "--json-output",
    "--json",
    "json_output",
    is_flag=True,
    default=False,
    help="Print one JSON object with entries, next_cursor and has_more instead of a bare array.",
)
def pull(
    producer: str | None,
    kind: str | None,
    cursor: int,
    limit: int,
    pull_all: bool,
    out_path: str | None,
    json_output: bool,
) -> None:
    """Pull entries from the server.

    Prints a JSON array of entries (tombstones included, with is_deleted
    true). The next cursor and has_more go to stderr; use --json-output to
    get them in the JSON instead. Pass the next cursor as --cursor to fetch
    only what changed since.

    Without --all, one request returns at most --limit entries. With --all,
    pages are fetched until has_more is false and their entries are written
    in pull order, so a later entry for the same (producer, source_id)
    supersedes an earlier one. Nothing is written if any page fails.
    """
    producers = [producer] if producer else None
    kinds = [kind] if kind else None

    entries: list[SyncEntry] = []
    try:
        with Valt.from_config() as client:
            if pull_all:
                next_cursor, has_more = cursor, True
                while has_more:
                    page = _pull_page_with_retry(client.sync, next_cursor, limit, producers, kinds)
                    if page.has_more and page.next_cursor <= next_cursor:
                        raise ValtError(f"Cursor did not advance: {page.next_cursor} <= {next_cursor}")
                    entries.extend(page.entries)
                    next_cursor, has_more = page.next_cursor, page.has_more
            else:
                data = client.sync.pull(cursor=cursor, limit=limit, producers=producers, kinds=kinds)
                entries = list(data.entries)
                next_cursor, has_more = data.next_cursor, data.has_more
    except ValtStaleCursorError as exc:
        recovery = ["valt", "pull", "--all", "--cursor", "0"]
        if producer:
            recovery.extend(["--producer", producer])
        if kind:
            recovery.extend(["--kind", kind])
        _handle_error(
            exc,
            "cursor is ahead of the server (restored from backup?). Resync with the command below.",
            recovery_command=shlex.join(recovery),
        )
        return
    except ValtError as exc:
        _handle_error(exc)
        return

    entries_dicts = [e.model_dump(mode="json") for e in entries]
    payload: Any = entries_dicts
    if json_output:
        payload = {"entries": entries_dicts, "next_cursor": next_cursor, "has_more": has_more}
    output = json.dumps(payload, indent=2, default=str)

    if out_path:
        try:
            Path(out_path).write_text(output)
        except OSError as exc:
            err_console.print(f"[bold red]Error:[/bold red] Could not write {out_path}: {exc.strerror}")
            sys.exit(1)
        err_console.print(f"Wrote [bold]{len(entries)}[/bold] entries to [bold]{out_path}[/bold]")
    else:
        click.echo(output)

    if not json_output:
        err_console.print(
            f"[dim]next_cursor: {next_cursor} | has_more: {has_more}[/dim]",
        )


# ---------------------------------------------------------------------------
# valt status
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json-output", "--json", "json_output", is_flag=True, default=False, help="Output as JSON.")
def status(json_output: bool) -> None:
    """Show sync status."""
    try:
        with Valt.from_config() as client:
            data = client.sync.status()
    except ValtError as exc:
        _handle_error(exc)
        return

    if json_output:
        click.echo(json.dumps(data.model_dump(mode="json"), indent=2, default=str))
        return

    console.print(Panel("[bold]Valt Sync Status[/bold]", expand=False))
    console.print(f"  Total entries:       [bold]{data.total_entries}[/bold]")
    console.print(f"  Highest change seq:  [bold]{data.highest_change_seq}[/bold]")

    if data.entries_by_producer:
        t = Table(title="By Producer", show_header=True, header_style="bold magenta")
        t.add_column("Producer")
        t.add_column("Count", justify="right")
        for prod, count in sorted(data.entries_by_producer.items()):
            t.add_row(prod, str(count))
        console.print(t)

    if data.entries_by_kind:
        t = Table(title="By Kind", show_header=True, header_style="bold cyan")
        t.add_column("Kind")
        t.add_column("Count", justify="right")
        for kind_name, count in sorted(data.entries_by_kind.items()):
            t.add_row(kind_name, str(count))
        console.print(t)


# ---------------------------------------------------------------------------
# valt search
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("query")
@click.option("--producer", default=None, help="Filter by producer name.")
@click.option("--kind", default=None, help="Filter by kind.")
@click.option(
    "--limit",
    default=20,
    show_default=True,
    type=click.IntRange(min=1, max=MAX_SEARCH_LIMIT),
    help="Maximum number of results.",
)
@click.option("--json-output", "--json", "json_output", is_flag=True, default=False, help="Output as JSON.")
def search(query: str, producer: str | None, kind: str | None, limit: int, json_output: bool) -> None:
    """Search entries (PostgreSQL full-text search, ranked by relevance).

    All words must match (stemmed, so "tomatoes" matches "tomato"). Quotes,
    OR and -term are not special, and common stopwords are ignored.
    """
    if not query.strip():
        raise click.BadParameter("must not be empty", param_hint="QUERY")
    producers = [producer] if producer else None
    kinds = [kind] if kind else None

    try:
        with Valt.from_config() as client:
            data = client.search.query(q=query, producers=producers, kinds=kinds, limit=limit)
    except ValtError as exc:
        _handle_error(exc)
        return

    if json_output:
        click.echo(json.dumps(data.model_dump(mode="json"), indent=2, default=str))
        return

    if not data.results:
        console.print("[dim]No results found.[/dim]")
        return

    shown = len(data.results)
    count = f"{data.total}" if shown == data.total else f"{shown} of {data.total}"
    console.print(Text.assemble("Showing ", (count, "bold"), " result(s) for ", (repr(query), "bold"), "\n"))

    for result in data.results:
        body = Text.assemble(
            (result.producer, "bold"), " / ", (result.kind, "cyan"), " / ", (result.source_id, "dim"), "\n\n"
        )
        body.append_text(_highlight(result.headline or result.content[:200]))
        console.print(Panel(body, expand=False))


def _highlight(headline: str) -> Text:
    """Render the server's <b>...</b> search highlights as bold, everything else literally."""
    text = Text()
    bold = False
    for part in re.split(r"(</?b>)", headline):
        if part == "<b>":
            bold = True
        elif part == "</b>":
            bold = False
        elif part:
            text.append(part, style="bold yellow" if bold else None)
    return text


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cli()
