"""Use the maintenance command's grace period for account purge eligibility."""

import sqlalchemy as sa

from alembic import op

revision = "005_vl124"
down_revision = "004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("deleted_tenants", "purge_due_at")


def downgrade() -> None:
    op.add_column("deleted_tenants", sa.Column("purge_due_at", sa.DateTime(timezone=True), nullable=True))
