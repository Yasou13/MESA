"""Add purge tombstone audit columns and durable original-blob unlink queue (D130)."""

import sqlalchemy as sa
from alembic import op

revision = "e4b5c6d7e8f9"
down_revision = "d3a4b5c6d7e8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "documents",
        sa.Column("purged_at", sa.Text(), nullable=True),
    )
    op.add_column(
        "documents",
        sa.Column("purged_by_principal_id", sa.Text(), nullable=True),
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_original_deletes (
            sha256 TEXT PRIMARY KEY,
            requested_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            last_error_class TEXT,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_dispatch_queue_tenant_claim "
        "ON dispatch_queue(state, tenant_id)"
    )


def downgrade() -> None:
    raise NotImplementedError("Logical erasure schema migration is forward-only.")
