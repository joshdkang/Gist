"""items within themes

Revision ID: b8e3f1a6d924
Revises: a9c4e7b2f150
Create Date: 2026-12-05

The level below the theme (extract_items.py): `theme_items` holds each item name found under a theme,
grouped into items by `merged_into_id` (group_items.py) with the group that only restates the theme
marked; `review_items` says which reviews name which item, with a sentiment; `item_extractions` marks
each (review, theme) pair done, items or not. Counts are computed on request from these and the
reviews (dates, ratings, search), like theme counts.

Every table gets row level security like every other (see 415000255ba0).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b8e3f1a6d924"
down_revision: Union[str, Sequence[str], None] = "a9c4e7b2f150"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SUPABASE_ROLES_EXIST = "EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon')"
TABLES = ("theme_items", "review_items", "item_extractions")


def run_reference(name: str) -> sa.Column:
    return sa.Column(name, sa.Integer(), sa.ForeignKey("analysis_runs.id", ondelete="SET NULL"), nullable=True)


def upgrade() -> None:
    op.create_table(
        "theme_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("theme_id", sa.Integer(), sa.ForeignKey("themes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("merged_into_id", sa.Integer(), sa.ForeignKey("theme_items.id", ondelete="SET NULL"), nullable=True),
        run_reference("merged_in_run_id"),
        sa.Column("restates_theme", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        run_reference("restates_in_run_id"),
        run_reference("grouped_in_run_id"),
        run_reference("created_in_run_id"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_theme_items_theme_id", "theme_items", ["theme_id"])
    op.create_index("uq_theme_items_theme_name", "theme_items", ["theme_id", sa.text("lower(name)")], unique=True)

    op.create_table(
        "review_items",
        sa.Column("review_id", sa.Integer(), sa.ForeignKey("reviews.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("item_id", sa.Integer(), sa.ForeignKey("theme_items.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("sentiment", sa.String(length=32), nullable=False),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("analysis_runs.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_review_items_item_id", "review_items", ["item_id"])
    op.create_index("ix_review_items_run_id", "review_items", ["run_id"])

    op.create_table(
        "item_extractions",
        sa.Column("review_id", sa.Integer(), sa.ForeignKey("reviews.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("theme_id", sa.Integer(), sa.ForeignKey("themes.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("analysis_runs.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_item_extractions_theme_id", "item_extractions", ["theme_id"])
    op.create_index("ix_item_extractions_run_id", "item_extractions", ["run_id"])

    for name in TABLES:
        op.execute(f"ALTER TABLE public.{name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"""
            DO $$
            BEGIN
                IF {SUPABASE_ROLES_EXIST} THEN
                    REVOKE ALL ON public.{name} FROM anon, authenticated;
                END IF;
            END $$;
        """)


def downgrade() -> None:
    op.drop_table("item_extractions")
    op.drop_table("review_items")
    op.drop_table("theme_items")
