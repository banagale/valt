"""Lowercase users.email

Accounts are now stored and matched with the whole address lowercased. This
revision lowercases existing rows so the unique index on users.email keeps
enforcing one account per address.

It first checks for accounts whose emails differ only by letter case. If any
exist it raises before changing anything, with a message that names no
address; the operator resolves the duplicates by hand (rename or remove one
of each pair) and reruns the upgrade.

Downgrade is a no-op: the original letter case is not kept.

Revision ID: 006_vl123
Revises: 005_vl123
Create Date: 2026-12-12 00:00:02.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "006_vl123"
down_revision: str | None = "005_vl123"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
DO $$
DECLARE
    collisions integer;
BEGIN
    SELECT count(*) INTO collisions
    FROM (SELECT 1 FROM users GROUP BY lower(email) HAVING count(*) > 1) AS dup;
    IF collisions > 0 THEN
        RAISE EXCEPTION 'cannot lowercase users.email: % address(es) are used by more than one account '
            'differing only by letter case. Rename or remove the duplicates, then rerun the upgrade.',
            collisions;
    END IF;
END
$$
"""
    )
    op.execute("UPDATE users SET email = lower(email) WHERE email <> lower(email)")


def downgrade() -> None:
    pass
