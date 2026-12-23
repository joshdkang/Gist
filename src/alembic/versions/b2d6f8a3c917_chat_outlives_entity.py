"""chat_conversations.entity_id: keep the conversation when its entity is deleted

Revision ID: b2d6f8a3c917
Revises: f3b7d1e5a829
Create Date: 2026-12-22

From the backend code review (docs/review_notes.md). The chat limits (questions per user per day,
the global daily spend) are counted from chat_messages, and deleting a conversation keeps its rows
for that reason. Deleting an entity cascaded to its conversations and their messages, though, so a
user could create an empty entity, ask their 10 questions, delete it and ask again, and the spend
deleted with it came off the global ceiling too. The entity's conversations now outlive it: the
entity delete removes their text as a conversation delete does, and the foreign key sets entity_id
to null instead of deleting the rows.

A changed column on an existing table, so row level security is unchanged.
"""
from typing import Sequence, Union

from alembic import op


revision: str = "b2d6f8a3c917"
down_revision: Union[str, Sequence[str], None] = "f3b7d1e5a829"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FOREIGN_KEY = "chat_conversations_entity_id_fkey"


def upgrade() -> None:
    op.alter_column("chat_conversations", "entity_id", nullable=True)
    op.drop_constraint(FOREIGN_KEY, "chat_conversations", type_="foreignkey")
    op.create_foreign_key(
        FOREIGN_KEY, "chat_conversations", "entities", ["entity_id"], ["id"], ondelete="SET NULL"
    )


def downgrade() -> None:
    # Conversations whose entity is gone can't point anywhere; they go, as the old cascade did.
    op.execute("DELETE FROM chat_conversations WHERE entity_id IS NULL")
    op.drop_constraint(FOREIGN_KEY, "chat_conversations", type_="foreignkey")
    op.create_foreign_key(
        FOREIGN_KEY, "chat_conversations", "entities", ["entity_id"], ["id"], ondelete="CASCADE"
    )
    op.alter_column("chat_conversations", "entity_id", nullable=False)
