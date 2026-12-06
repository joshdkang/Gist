"""the answer check's record on chat messages

Revision ID: c5e9a2d7f314
Revises: b8e3f1a6d924
Create Date: 2026-12-06

A chat answer's draft is checked against its sources before it is shown (verify_answer.py,
answer_checks.py) and corrected when the check finds problems. `chat_messages.draft` keeps the draft
when it was corrected, and `chat_messages.verification` what the check found (the code checks' and
the model's problems), its model, tokens and cost, and whether it corrected the draft. New columns on
an existing table, so row level security is unchanged.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "c5e9a2d7f314"
down_revision: Union[str, Sequence[str], None] = "b8e3f1a6d924"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("chat_messages", sa.Column("draft", sa.Text(), nullable=True))
    op.add_column("chat_messages", sa.Column("verification", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_messages", "verification")
    op.drop_column("chat_messages", "draft")
