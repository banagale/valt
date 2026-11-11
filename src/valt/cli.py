"""Valt CLI entry point."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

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


@click.group()
@click.version_option(version=__version__)
def cli() -> None:
    """Valt: cloud sync for CLI AI tools."""


# ---------------------------------------------------------------------------
# valt init
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--server", "server_opt", default=None, help="Server URL. Prompted for when omitted.")
@click.option("--key", "key_opt", default=None, help="API key. Prompted for (hidden input) when omitted.")
def init(server_opt: str | None, key_opt: str | None) -> None:
    """Interactive setup: configure server URL and API key.

    Pass --server and --key (or VALT_API_KEY) to run without prompts.
    """
    console.print(Panel("[bold]Valt Setup[/bold]", expand=False))

    server_url = (server_opt or click.prompt("Server URL", default="https://valt.example.com")).rstrip("/")
    api_key = key_opt or click.prompt("API key", hide_input=True)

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
@click.option("--file", "file_path", required=True, type=click.Path(exists=True), help="JSON or JSONL file of entries.")
@click.option("--json-output", "json_output", is_flag=True, default=False, help="Output as JSON.")
def push(file_path: str, json_output: bool) -> None:
    """Push entries from a JSON or JSONL file to the server."""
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

    # Validate required fields
    required = {"producer", "kind", "source_id", "content"}
    for i, entry in enumerate(entries):
        missing = required - set(entry.keys())
        if missing:
            err_console.print(
                f"[bold red]Error:[/bold red] Entry {i} is missing required fields: {', '.join(sorted(missing))}"
            )
            sys.exit(1)

    console.print(f"Pushing [bold]{len(entries)}[/bold] entries...")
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
@click.option("--cursor", default=0, show_default=True, type=int, help="Change sequence cursor to start from.")
@click.option("--limit", default=100, show_default=True, type=int, help="Maximum number of entries to return.")
@click.option("--out", "out_path", default=None, type=click.Path(), help="Write output to this file instead of stdout.")
def pull(
    producer: str | None,
    kind: str | None,
    cursor: int,
    limit: int,
    out_path: str | None,
) -> None:
    """Pull entries from the server."""
    producers = [producer] if producer else None
    kinds = [kind] if kind else None

    try:
        with Valt.from_config() as client:
            data = client.sync.pull(cursor=cursor, limit=limit, producers=producers, kinds=kinds)
    except ValtError as exc:
        _handle_error(exc)
        return

    entries_dicts = [e.model_dump(mode="json") for e in data.entries]
    output = json.dumps(entries_dicts, indent=2, default=str)

    if out_path:
        Path(out_path).write_text(output)
        console.print(f"Wrote [bold]{len(data.entries)}[/bold] entries to [bold]{out_path}[/bold]")
    else:
        click.echo(output)

    err_console.print(
        f"[dim]next_cursor: {data.next_cursor} | has_more: {data.has_more}[/dim]",
    )


# ---------------------------------------------------------------------------
# valt status
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--json-output", "json_output", is_flag=True, default=False, help="Output as JSON.")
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
@click.option("--limit", default=20, show_default=True, type=int, help="Maximum number of results.")
@click.option("--json-output", "json_output", is_flag=True, default=False, help="Output as JSON.")
def search(query: str, producer: str | None, kind: str | None, limit: int, json_output: bool) -> None:
    """Search entries."""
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

    console.print(f"Found [bold]{data.total}[/bold] result(s) for [bold]{query!r}[/bold]\n")

    for result in data.results:
        headline = result.headline or result.content[:200]
        console.print(
            Panel(
                f"[bold]{result.producer}[/bold] / "
                f"[cyan]{result.kind}[/cyan] / "
                f"[dim]{result.source_id}[/dim]\n\n"
                f"{headline}",
                expand=False,
            )
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cli()
