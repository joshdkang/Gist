"""analysis_runs.attempts: how many times a worker has claimed the run

Revision ID: f3b7d1e5a829
Revises: d2f8a4c6e913
Create Date: 2026-12-09

From the backend code review (docs/review_notes.md). A run whose worker stops is queued again, and
its interrupted step is redone without the failure cooldown. A job that kills its worker every time
(out of memory, say) would then be claimed, interrupted and queued again without end, paying for
model work each round. Each claim now counts, and recovery marks the run failed instead of queuing
it again once it has used its attempts (worker.MAX_RUN_ATTEMPTS).

A new column on an existing table, so row level security is unchanged.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f3b7d1e5a829"
down_revision: Union[str, Sequence[str], None] = "d2f8a4c6e913"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "analysis_runs",
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    # A run that has started was claimed at least once.
    op.execute("UPDATE analysis_runs SET attempts = 1 WHERE started_at IS NOT NULL")


def downgrade() -> None:
    op.drop_column("analysis_runs", "attempts")
