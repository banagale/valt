"""Run Valt maintenance from the server environment."""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy.exc import SQLAlchemyError

from valt.server.database import async_session_factory, engine
from valt.server.services.maintenance import prune_idempotency, purge_deleted


def _positive_days(value: str) -> timedelta:
    if re.fullmatch(r"[1-9][0-9]*d", value):
        try:
            return timedelta(days=int(value[:-1]))
        except (ValueError, OverflowError):
            pass
    raise argparse.ArgumentTypeError("expected a positive number of days such as 30d")


async def _run(command: str, cutoff: datetime, *, dry_run: bool) -> int:
    try:
        if command == "prune-idempotency":
            count = await prune_idempotency(async_session_factory, cutoff, dry_run=dry_run)
            if dry_run:
                print(f"Eligible idempotency records: {count}, pruned: 0")
            else:
                print(f"Pruned idempotency records: {count}")
            return 0

        result = await purge_deleted(async_session_factory, cutoff, dry_run=dry_run)
    except SQLAlchemyError:
        print("Maintenance database error.", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()

    for tenant_id in result.within_grace:
        print(f"Skipped tenant {tenant_id}: within grace period")
    for tenant_id, reason in result.issues:
        print(f"Skipped tenant {tenant_id}: {reason}", file=sys.stderr)
    print(
        f"Eligible: {result.eligible}, purged: {result.purged}, "
        f"within grace: {len(result.within_grace)}, issues: {len(result.issues)}"
    )
    return int(bool(result.issues))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    purge = commands.add_parser("purge-deleted", help="Permanently remove deactivated tenants past the grace period")
    prune = commands.add_parser("prune-idempotency", help="Remove expired sync push idempotency records")
    for command in (purge, prune):
        command.add_argument("--older-than", type=_positive_days, default="30d", metavar="DAYSd", help="default: 30d")
        command.add_argument("--dry-run", action="store_true", help="Report eligible records without changing data")
    args = parser.parse_args(argv)
    try:
        cutoff = datetime.now(UTC) - args.older_than
    except OverflowError:
        parser.error("--older-than is too large")
    return asyncio.run(_run(args.command, cutoff, dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
