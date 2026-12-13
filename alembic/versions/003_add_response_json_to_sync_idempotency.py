"""Add response_json to sync_idempotency

Revision ID: 003
Revises: 002
Create Date: 2026-04-02 00:00:02.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "003"
down_revision: str | None = "002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "sync_idempotency",
        sa.Column("response_json", sa.JSON(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("sync_idempotency", "response_json")
