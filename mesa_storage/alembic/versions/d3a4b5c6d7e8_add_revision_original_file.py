"""Add content-addressed original file columns to document_revisions (D127)."""

import sqlalchemy as sa
from alembic import op

revision = "d3a4b5c6d7e8"
down_revision = "c2f3a4b5c6d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_revisions",
        sa.Column("original_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "document_revisions",
        sa.Column("original_filename", sa.Text(), nullable=True),
    )
    op.add_column(
        "document_revisions",
        sa.Column("original_content_type", sa.Text(), nullable=True),
    )
    op.add_column(
        "document_revisions",
        sa.Column("original_size_bytes", sa.Integer(), nullable=True),
    )
    op.create_index(
        "ix_document_revisions_original_sha256",
        "document_revisions",
        ["original_sha256"],
    )


def downgrade() -> None:
    raise NotImplementedError("Original file metadata migration is forward-only.")
