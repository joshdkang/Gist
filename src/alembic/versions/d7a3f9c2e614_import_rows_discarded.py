"""imports.rows_discarded: reviews the owner discarded before they were analyzed

Revision ID: d7a3f9c2e614
Revises: b2d6f8a3c917
Create Date: 2027-01-01

From the backend code review (docs/review_notes.md). Reviews that a failed or cancelled run left
without tags count toward the cap on reviews waiting for analysis, so the owner can discard an
upload's unanalyzed reviews (DELETE /entities/{id}/imports/{import_id}/unanalyzed). The import
row stays, and counts what was discarded, so its row counts still add up.

A new column on an existing table, so row level security is unchanged.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d7a3f9c2e614"
down_revision: Union[str, Sequence[str], None] = "b2d6f8a3c917"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "imports",
        sa.Column("rows_discarded", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("imports", "rows_discarded")
