"""Add users.token_version for session revocation

Every session token carries the user's token_version; a password change
increments it, which refuses every token issued before. Existing rows start
at 0. Tokens issued before this revision carry no token_version claim and
are refused once, so every user signs in again after the upgrade.

Revision ID: 005_vl123
Revises: 004
Create Date: 2026-12-12 00:00:01.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "005_vl123"
down_revision: str | None = "004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("token_version", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "token_version")
