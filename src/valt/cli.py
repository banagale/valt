"""Valt CLI entry point."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import click
import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from valt import __version__

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

CONFIG_PATH = Path.home() / ".config" / "valt" / "config.json"

console = Console()
err_console = Console(stderr=True)


def load_config() -> dict[str, Any]:
    """Load config from ~/.config/valt/config.json."""
    if not CONFIG_PATH.exists():
        err_console.print(
            "[bold red]Error:[/bold red] Not configured. Run [bold]valt init[/bold] to get started."
        )
        sys.exit(1)
    with CONFIG_PATH.open() as f:
        return json.load(f)  # type: ignore[no-any-return]


def save_config(config: dict[str, Any]) -> None:
    """Save config to ~/.config/valt/config.json."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with CONFIG_PATH.open("w") as f:
        json.dump(config, f, indent=2)


def auth_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def handle_http_error(exc: Exception) -> None:
    """Print a friendly error message for httpx exceptions."""
    if isinstance(exc, httpx.ConnectError):
        err_console.print("[bold red]Error:[/bold red] Could not connect to server. Is the URL correct?")
    elif isinstance(exc, httpx.TimeoutException):
        err_console.print("[bold red]Error:[/bold red] Request timed out.")
    elif isinstance(exc, httpx.HTTPStatusError):
        err_console.print(
            f"[bold red]Error:[/bold red] Server returned {exc.response.status_code}: {exc.response.text}"
        )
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
def init() -> None:
    """Interactive setup: configure server URL and API key."""
    console.print(Panel("[bold]Valt Setup[/bold]", expand=False))

    server_url = click.prompt("Server URL", default="https://valt.example.com").rstrip("/")
    api_key = click.prompt("API key", hide_input=False)

    console.print(f"\nValidating connection to [bold]{server_url}[/bold]...")
    try:
        with httpx.Client(timeout=30) as client:
            resp = client.get(f"{server_url}/api/v1/health")
            resp.raise_for_status()
    except Exception as exc:
        handle_http_error(exc)

    config: dict[str, Any] = {
        "server_url": server_url,
        "api_key": api_key,
    }
    save_config(config)

    health = resp.json()
    console.print(f"\n[green]Connected.[/green] Server version: {health.get('version', 'unknown')}")
    console.print(f"Config saved to [bold]{CONFIG_PATH}[/bold]")


# ---------------------------------------------------------------------------
# valt push
# ---------------------------------------------------------------------------


@cli.command()
@click.option("--file", "file_path", required=True, type=click.Path(exists=True), help="JSON or JSONL file of entries.")
def push(file_path: str) -> None:
    """Push entries from a JSON or JSONL file to the server."""
    config = load_config()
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

    payload = {"entries": entries}

    console.print(f"Pushing [bold]{len(entries)}[/bold] entries to {config['server_url']}...")
    try:
        with httpx.Client(timeout=30) as client:
            resp = client.post(
                f"{config['server_url']}/api/v1/sync/push",
                json=payload,
                headers=auth_headers(config["api_key"]),
            )
            resp.raise_for_status()
    except Exception as exc:
        handle_http_error(exc)

    result = resp.json()
    console.print(
        f"[green]Done.[/green] "
        f"Created: {result.get('created', 0)}, "
        f"Updated: {result.get('updated', 0)}, "
        f"Skipped: {result.get('skipped', 0)}, "
        f"Deleted: {result.get('deleted', 0)}"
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
    config = load_config()

    params: dict[str, Any] = {"cursor": cursor, "limit": limit}
    if producer:
        params["producer"] = producer
    if kind:
        params["kind"] = kind

    try:
        with httpx.Client(timeout=30) as client:
            resp = client.get(
                f"{config['server_url']}/api/v1/sync/pull",
                params=params,
                headers=auth_headers(config["api_key"]),
            )
            resp.raise_for_status()
    except Exception as exc:
        handle_http_error(exc)

    data = resp.json()
    entries = data.get("entries", [])
    next_cursor = data.get("next_cursor", 0)
    has_more = data.get("has_more", False)

    output = json.dumps(entries, indent=2, default=str)

    if out_path:
        Path(out_path).write_text(output)
        console.print(f"Wrote [bold]{len(entries)}[/bold] entries to [bold]{out_path}[/bold]")
    else:
        click.echo(output)

    err_console.print(
        f"[dim]next_cursor: {next_cursor} | has_more: {has_more}[/dim]",
    )


# ---------------------------------------------------------------------------
# valt status
# ---------------------------------------------------------------------------


@cli.command()
def status() -> None:
    """Show sync status."""
    config = load_config()

    try:
        with httpx.Client(timeout=30) as client:
            resp = client.get(
                f"{config['server_url']}/api/v1/sync/status",
                headers=auth_headers(config["api_key"]),
            )
            resp.raise_for_status()
    except Exception as exc:
        handle_http_error(exc)

    data = resp.json()

    console.print(Panel("[bold]Valt Sync Status[/bold]", expand=False))
    console.print(f"  Total entries:       [bold]{data.get('total_entries', 0)}[/bold]")
    console.print(f"  Highest change seq:  [bold]{data.get('highest_change_seq', 0)}[/bold]")

    # Entries by producer
    by_producer: dict[str, int] = data.get("entries_by_producer", {})
    if by_producer:
        t = Table(title="By Producer", show_header=True, header_style="bold magenta")
        t.add_column("Producer")
        t.add_column("Count", justify="right")
        for prod, count in sorted(by_producer.items()):
            t.add_row(prod, str(count))
        console.print(t)

    # Entries by kind
    by_kind: dict[str, int] = data.get("entries_by_kind", {})
    if by_kind:
        t = Table(title="By Kind", show_header=True, header_style="bold cyan")
        t.add_column("Kind")
        t.add_column("Count", justify="right")
        for kind, count in sorted(by_kind.items()):
            t.add_row(kind, str(count))
        console.print(t)

    # Devices
    devices: list[dict[str, Any]] = data.get("devices", [])
    if devices:
        t = Table(title="Devices", show_header=True, header_style="bold green")
        t.add_column("Device ID")
        t.add_column("Name")
        t.add_column("Last Seen")
        for device in devices:
            t.add_row(
                device.get("device_id", ""),
                device.get("name", ""),
                str(device.get("last_seen_at") or "never"),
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
def search(query: str, producer: str | None, kind: str | None, limit: int) -> None:
    """Search entries."""
    config = load_config()

    params: dict[str, Any] = {"q": query, "limit": limit}
    if producer:
        params["producer"] = producer
    if kind:
        params["kind"] = kind

    try:
        with httpx.Client(timeout=30) as client:
            resp = client.get(
                f"{config['server_url']}/api/v1/search",
                params=params,
                headers=auth_headers(config["api_key"]),
            )
            resp.raise_for_status()
    except Exception as exc:
        handle_http_error(exc)

    data = resp.json()
    results: list[dict[str, Any]] = data.get("results", [])
    total: int = data.get("total", 0)

    if not results:
        console.print("[dim]No results found.[/dim]")
        return

    console.print(f"Found [bold]{total}[/bold] result(s) for [bold]{query!r}[/bold]\n")

    for result in results:
        headline = result.get("headline") or result.get("content", "")[:200]
        console.print(
            Panel(
                f"[bold]{result.get('producer', '')}[/bold] / "
                f"[cyan]{result.get('kind', '')}[/cyan] / "
                f"[dim]{result.get('source_id', '')}[/dim]\n\n"
                f"{headline}",
                expand=False,
            )
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    cli()
