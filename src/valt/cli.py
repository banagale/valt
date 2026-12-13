"""Valt CLI entry point."""

from __future__ import annotations

import ipaddress
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from valt import __version__
from valt.client import Valt, ValtError
from valt.client.config import default_config_path, save_config

console = Console()
err_console = Console(stderr=True)


def _handle_error(exc: ValtError) -> None:
    """Print a user-friendly error and exit."""
    if exc.request_id:
        err_console.print(f"[bold red]Error:[/bold red] {exc} (request_id: {exc.request_id})")
    else:
        err_console.print(f"[bold red]Error:[/bold red] {exc}")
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
@click.option("--server", "server_opt", default=None, help="Your Valt server URL (required; prompted if omitted).")
@click.option("--key", "key_opt", default=None, help="API key. Prompted for (hidden input) when omitted.")
def init(server_opt: str | None, key_opt: str | None) -> None:
    """Interactive setup: configure server URL and API key.

    Pass --server and --key (or VALT_API_KEY) to run without prompts.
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
        raise click.UsageError("No input to prompt from: pass both --server and --key.") from None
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

    An entry whose producer + source_id already exists is updated when its
    content, metadata or schema_version differs and skipped when all match.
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
    "--limit", default=100, show_default=True, type=click.IntRange(min=1), help="Maximum number of entries to return."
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
    out_path: str | None,
    json_output: bool,
) -> None:
    """Pull entries from the server.

    Prints a JSON array of entries (tombstones included, with is_deleted
    true). The next cursor and has_more go to stderr; use --json-output to
    get them in the JSON instead. Pass the next cursor as --cursor to fetch
    only what changed since.
    """
    producers = [producer] if producer else None
    kinds = [kind] if kind else None

    try:
        with Valt.from_config() as client:
            data = client.sync.pull(cursor=cursor, limit=limit, producers=producers, kinds=kinds)
    except ValtError as exc:
        _handle_error(exc)
        return

    entries_dicts = [e.model_dump(mode="json") for e in data.entries]
    payload: Any = entries_dicts
    if json_output:
        payload = {"entries": entries_dicts, "next_cursor": data.next_cursor, "has_more": data.has_more}
    output = json.dumps(payload, indent=2, default=str)

    if out_path:
        try:
            Path(out_path).write_text(output)
        except OSError as exc:
            err_console.print(f"[bold red]Error:[/bold red] Could not write {out_path}: {exc.strerror}")
            sys.exit(1)
        err_console.print(f"Wrote [bold]{len(data.entries)}[/bold] entries to [bold]{out_path}[/bold]")
    else:
        click.echo(output)

    if not json_output:
        err_console.print(
            f"[dim]next_cursor: {data.next_cursor} | has_more: {data.has_more}[/dim]",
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

    if data.devices:
        t = Table(title="Devices", show_header=True, header_style="bold green")
        t.add_column("Device ID")
        t.add_column("Name")
        t.add_column("Last Seen")
        for device in data.devices:
            t.add_row(
                device.device_id,
                device.name,
                str(device.last_seen_at or "never"),
            )
        console.print(t)


# ---------------------------------------------------------------------------
# valt search
# ---------------------------------------------------------------------------


@cli.command()
@click.argument("query")
@click.option("--producer", default=None, help="Filter by producer name.")
@click.option("--kind", default=None, help="Filter by kind.")
@click.option("--limit", default=20, show_default=True, type=click.IntRange(min=1), help="Maximum number of results.")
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
