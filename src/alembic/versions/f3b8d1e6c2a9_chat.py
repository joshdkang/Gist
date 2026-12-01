"""chat conversations and messages

Revision ID: f3b8d1e6c2a9
Revises: e4a7c2d9b815
Create Date: 2026-11-30

The chat assistant (chat.py) saves each user's conversations about an entity: every question and
answer, with an answer's tokens, cost, tool calls and cited reviews, and the user's thumbs up or
down. Questions count toward the user's daily limit and answers' cost toward the global daily
ceiling, so both are indexed by time.

Both tables get row level security like every other (see 415000255ba0).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "f3b8d1e6c2a9"
down_revision: Union[str, Sequence[str], None] = "e4a7c2d9b815"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SUPABASE_ROLES_EXIST = "EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon')"


def secure(name: str) -> None:
    op.execute(f"ALTER TABLE public.{name} ENABLE ROW LEVEL SECURITY")
    op.execute(f"""
        DO $$
        BEGIN
            IF {SUPABASE_ROLES_EXIST} THEN
                REVOKE ALL ON public.{name} FROM anon, authenticated;
            END IF;
        END $$;
    """)


def upgrade() -> None:
    op.create_table(
        "chat_conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("entity_id", sa.Integer(), sa.ForeignKey("entities.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_chat_conversations_entity_id", "chat_conversations", ["entity_id"])
    op.create_index("ix_chat_conversations_user_id", "chat_conversations", ["user_id"])
    secure("chat_conversations")

    op.create_table(
        "chat_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "conversation_id", sa.Integer(), sa.ForeignKey("chat_conversations.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("cited_review_ids", postgresql.ARRAY(sa.Integer()), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("model", sa.String()),
        sa.Column("input_tokens", sa.Integer(), nullable=False),
        sa.Column("output_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_write_tokens", sa.Integer(), nullable=False),
        sa.Column("cache_read_tokens", sa.Integer(), nullable=False),
        sa.Column("cost_usd", sa.Numeric(10, 6), nullable=False),
        sa.Column("tool_calls", postgresql.JSONB(), nullable=False),
        sa.Column("feedback", sa.String(32)),
        sa.Column("feedback_comment", sa.Text()),
        sa.Column("feedback_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index(
        "ix_chat_messages_conversation_id_created_at", "chat_messages", ["conversation_id", "created_at"]
    )
    op.create_index("ix_chat_messages_created_at", "chat_messages", ["created_at"])
    secure("chat_messages")


def downgrade() -> None:
    op.drop_table("chat_messages")
    op.drop_table("chat_conversations")
