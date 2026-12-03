"""chat conversations are deleted softly

Revision ID: a9c4e7b2f150
Revises: f3b8d1e6c2a9
Create Date: 2026-12-02

Both chat limits are counted from chat_messages (a user's questions in the last 24 hours, and the
day's spend on answers), so deleting a conversation's rows gave its questions and its cost back.
A deleted conversation now keeps its messages with their text removed: `deleted_at` hides it from
every read, and the rows still count toward the limits.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a9c4e7b2f150"
down_revision: Union[str, Sequence[str], None] = "f3b8d1e6c2a9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("chat_conversations", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_conversations", "deleted_at")
