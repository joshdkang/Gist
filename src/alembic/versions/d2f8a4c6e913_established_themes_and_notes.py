"""established themes, created_in_run_id, and notes apart from errors

Revision ID: d2f8a4c6e913
Revises: c5e9a2d7f314
Create Date: 2026-12-07

Names from the backend code review (docs/review_notes.md):

- The theme kind `discovered` becomes `established`. The kind is a theme's standing, not where it
  came from: a promoted candidate was never discovered, and a discovered theme that confirmation
  demotes is a candidate. `themes.kind` loses its default, so an insert that forgets the kind fails
  instead of making an established theme.
- `themes.discovered_in_run_id` becomes `created_in_run_id`: most themes are candidates created by
  classification, and `theme_items` already uses the name.
- `run_steps`, `analysis_runs` and `chat_messages` get `notes`, for remarks on work that succeeded,
  which were kept in `error`. A succeeded step's or run's `error` moves to `notes`. A chat answer's
  `error` mixed the failure with notes, so only a complete answer's moves.

New columns on existing tables, so row level security is unchanged.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d2f8a4c6e913"
down_revision: Union[str, Sequence[str], None] = "c5e9a2d7f314"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NOTED_ROWS = {  # table: the status whose `error` holds notes
    "run_steps": "succeeded",
    "analysis_runs": "succeeded",
    "chat_messages": "complete",
}


def upgrade() -> None:
    op.execute("UPDATE themes SET kind = 'established' WHERE kind = 'discovered'")
    op.alter_column("themes", "kind", server_default=None)
    op.alter_column("themes", "discovered_in_run_id", new_column_name="created_in_run_id")
    for table, status in NOTED_ROWS.items():
        op.add_column(table, sa.Column("notes", sa.Text(), nullable=True))
        op.execute(f"UPDATE {table} SET notes = error, error = NULL WHERE status = '{status}' AND error IS NOT NULL")


def downgrade() -> None:
    for table in NOTED_ROWS:
        op.execute(f"UPDATE {table} SET error = notes WHERE notes IS NOT NULL AND error IS NULL")
        op.drop_column(table, "notes")
    op.alter_column("themes", "created_in_run_id", new_column_name="discovered_in_run_id")
    op.alter_column("themes", "kind", server_default="discovered")
    op.execute("UPDATE themes SET kind = 'discovered' WHERE kind = 'established'")
