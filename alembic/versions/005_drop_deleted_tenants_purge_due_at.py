"""Use the maintenance command's grace period for account purge eligibility.

Drops deleted_tenants.purge_due_at: the purge-deleted maintenance command
decides eligibility from deletion_requested_at and its --older-than option.

Downgrade restores the column as 001 defined it (NOT NULL) and backfills it
with the rule the account router used before this revision: the deletion
request time plus a 30-day grace period.

Revision ID: 005
Revises: 004
"""

import sqlalchemy as sa

from alembic import op

revision = "005"
down_revision = "004"
branch_labels = None
depends_on = None

# Grace period the account router applied when it set purge_due_at.
LEGACY_GRACE_PERIOD = "30 days"


def upgrade() -> None:
    op.drop_column("deleted_tenants", "purge_due_at")


def downgrade() -> None:
    op.add_column("deleted_tenants", sa.Column("purge_due_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(f"UPDATE deleted_tenants SET purge_due_at = deletion_requested_at + interval '{LEGACY_GRACE_PERIOD}'")
    op.alter_column("deleted_tenants", "purge_due_at", nullable=False)
