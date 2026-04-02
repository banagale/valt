"""Valt CLI entry point."""

import click

from valt import __version__


@click.group()
@click.version_option(version=__version__)
def cli() -> None:
    """Valt: cloud sync for CLI AI tools."""


@cli.command()
def status() -> None:
    """Show sync status."""
    click.echo("valt: not configured. Run 'valt init' to get started.")


if __name__ == "__main__":
    cli()
