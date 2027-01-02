"""analysis_runs.not_before and retry_number: automatic retries of unfinished work

Revision ID: a1f6c3d8b240
Revises: d7a3f9c2e614
Create Date: 2027-01-01

From the backend code review (docs/review_notes.md). A job that ends with work left (a step that
failed or was skipped, or reviews still without tags) queues a follow-up run, which no worker claims
before `not_before` (the end of the failure cooldown). `retry_number` counts the automatic retries
in a row, so a chain stops after queueing.MAX_AUTOMATIC_RETRIES.

New columns on an existing table, so row level security is unchanged.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1f6c3d8b240"
down_revision: Union[str, Sequence[str], None] = "d7a3f9c2e614"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("analysis_runs", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "analysis_runs",
        sa.Column("retry_number", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("analysis_runs", "retry_number")
    op.drop_column("analysis_runs", "not_before")
