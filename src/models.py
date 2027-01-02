import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    Integer,
    ForeignKey,
    Index,
    Numeric,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from database import Base


class ImportStatus(enum.StrEnum):
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class RunType(enum.StrEnum):
    ANALYZE = "analyze"          # a worker job: looks at the entity and does whatever it needs, step by step
    DISCOVER = "discover"        # the kinds below are runs a script made for a single step
    CLASSIFY = "classify"
    CONSOLIDATE = "consolidate"
    EMBED = "embed"
    ITEMS = "items"


class RunStatus(enum.StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"  # the owner cancelled it while it was queued; it never started


class StepKind(enum.StrEnum):
    EMBED = "embed"              # store an embedding for each review that has none (embeddings.py)
    DISCOVER = "discover"        # find the first themes from a sample
    CLASSIFY = "classify"        # tag the reviews that have no tags
    CONSOLIDATE = "consolidate"  # group overlapping candidates
    CONFIRM = "confirm"          # check the first themes against the classification and demote the ones too few reviews raise
    PROMOTE = "promote"          # describe candidates and make the ones enough reviews raise established themes
    ITEMS = "items"              # list the items each review names under each established theme (extract_items.py)
    GROUP_ITEMS = "group items"  # merge a theme's item names that mean one item


class StepStatus(enum.StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"          # not attempted, for example during the cooldown after a failure
    INTERRUPTED = "interrupted"  # its worker stopped; unlike a failure, no cooldown follows


class ThemeKind(enum.StrEnum):
    ESTABLISHED = "established"  # a theme of the entity's main list: saved by discovery, or a promoted candidate
    CANDIDATE = "candidate"      # an uncovered point the classifier found; may be merged or promoted
    GENERAL = "general"          # system theme: no discernible topic ("great", "would recommend")


class Sentiment(enum.StrEnum):
    POSITIVE = "positive"
    NEGATIVE = "negative"
    MIXED = "mixed"
    NEUTRAL = "neutral"


def string_enum(enum_class: type[enum.StrEnum]) -> Enum:
    """Store enums as plain strings (not native Postgres enums) so adding a value needs no ALTER TYPE."""
    return Enum(
        enum_class,
        native_enum=False,
        values_callable=lambda members: [member.value for member in members],
        length=32,
    )


def created_at_column() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class User(Base):
    """Mirrors a Supabase Auth user. The id is the Supabase user UUID, created on first sight of a valid JWT."""
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(unique=True)
    display_name: Mapped[str | None]
    created_at: Mapped[datetime] = created_at_column()


class Entity(Base):
    """The thing being reviewed (a restaurant, an app, a product). Public sample entities have no owner."""
    __tablename__ = "entities"

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sql_text("false"))
    name: Mapped[str]
    description: Mapped[str | None] = mapped_column(Text)
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, default=dict, server_default=sql_text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = created_at_column()


class Import(Base):
    """One row per file upload. Later imports add reviews to the same entity."""
    __tablename__ = "imports"

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_id: Mapped[int] = mapped_column(
        ForeignKey("entities.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str | None]
    source: Mapped[str]  # where the file came from: "csv" for an upload, or a loading script's label such as "yelp"
    # How to read `rating` for every review in this file, supplied by the uploader, e.g.
    # {"type": "numeric", "min": 1, "max": 5}, {"type": "binary"}, or
    # {"type": "labels", "labels": ["bad", "ok", "good"]}. Null when the file has no ratings.
    rating_scale: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[ImportStatus] = mapped_column(
        string_enum(ImportStatus), default=ImportStatus.PROCESSING
    )
    rows_received: Mapped[int] = mapped_column(default=0)
    rows_inserted: Mapped[int] = mapped_column(default=0)
    rows_skipped: Mapped[int] = mapped_column(default=0)
    # Inserted reviews the owner later discarded before they were analyzed (rows_inserted keeps
    # counting them, so received = inserted + skipped still holds).
    rows_discarded: Mapped[int] = mapped_column(default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()


class Review(Base):
    __tablename__ = "reviews"
    __table_args__ = (
        # Re-uploading the same file must not duplicate reviews. The index also serves entity_id lookups.
        UniqueConstraint("entity_id", "content_hash", name="uq_reviews_entity_content_hash"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_id: Mapped[int] = mapped_column(ForeignKey("entities.id", ondelete="CASCADE"))
    import_id: Mapped[int] = mapped_column(
        ForeignKey("imports.id", ondelete="CASCADE"), index=True
    )
    external_id: Mapped[str | None]
    content_hash: Mapped[str]  # hash of normalized text plus review date
    text: Mapped[str] = mapped_column(Text)
    title: Mapped[str | None]
    # Numeric value on the scale declared by the review's import (the label's index for ordered labels).
    rating: Mapped[Decimal | None] = mapped_column(Numeric)
    review_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, default=dict, server_default=sql_text("'{}'::jsonb")
    )


class Theme(Base):
    __tablename__ = "themes"
    __table_args__ = (
        # Exactly one `general` theme per entity, but any number of candidates.
        Index(
            "uq_themes_entity_general",
            "entity_id",
            unique=True,
            postgresql_where=sql_text("kind = 'general'"),
        ),
        # One theme name per entity, whatever the kind and case.
        Index("uq_themes_entity_name", "entity_id", sql_text("lower(name)"), unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_id: Mapped[int] = mapped_column(
        ForeignKey("entities.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str]
    description: Mapped[str] = mapped_column(Text)
    # Each entity has exactly one "general" theme, created by code. The classifier creates a
    # "candidate" for each uncovered point it finds. Consolidation merges overlapping candidates,
    # and promotion turns a candidate that recurs enough into an "established" theme. Themes are never
    # deleted or retired: they accumulate.
    # No default: every insert names its kind, so one that forgets fails instead of making an
    # established theme.
    kind: Mapped[ThemeKind] = mapped_column(string_enum(ThemeKind))
    # The run that created this theme (discovery, classification, or consolidation). Null for general.
    created_in_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_runs.id", ondelete="SET NULL")
    )
    # Set when consolidation folded this candidate into another theme. Tags stay on this row, and
    # counts follow merged_into_id. Always points at a root (a theme that isn't itself merged), and
    # clearing it undoes the merge. merged_in_run_id records the consolidation run.
    merged_into_id: Mapped[int | None] = mapped_column(ForeignKey("themes.id", ondelete="SET NULL"))
    merged_in_run_id: Mapped[int | None] = mapped_column(
        ForeignKey("analysis_runs.id", ondelete="SET NULL")
    )
    # True for themes saved by discovery until the first classification has finished: the model
    # judged them from a sample, so confirm_themes checks them against every review's tags and
    # demotes the ones too few reviews raise to candidates.
    provisional: Mapped[bool] = mapped_column(default=False, server_default=sql_text("false"))


class AnalysisRun(Base):
    """Doubles as the job queue (status = queued) and the cost log (token counts)."""
    __tablename__ = "analysis_runs"
    __table_args__ = (
        # Lets the worker find the oldest queued job quickly.
        Index("ix_analysis_runs_status_created_at", "status", "created_at"),
        # One entity has at most one run waiting and one running, whatever their type. An upload that
        # finds a waiting run reuses it, and this makes that safe when two uploads arrive together.
        Index(
            "uq_analysis_runs_entity_queued",
            "entity_id",
            unique=True,
            postgresql_where=sql_text("status = 'queued'"),
        ),
        Index(
            "uq_analysis_runs_entity_running",
            "entity_id",
            unique=True,
            postgresql_where=sql_text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_id: Mapped[int] = mapped_column(
        ForeignKey("entities.id", ondelete="CASCADE"), index=True
    )
    requested_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    type: Mapped[RunType] = mapped_column(string_enum(RunType))
    status: Mapped[RunStatus] = mapped_column(string_enum(RunStatus), default=RunStatus.QUEUED)
    model: Mapped[str | None]  # a script's single-step run; null for an analyze run, whose steps each record theirs
    reviews_processed: Mapped[int] = mapped_column(default=0)
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)  # why the run failed
    notes: Mapped[str | None] = mapped_column(Text)  # remarks, such as a step that was skipped or an automatic retry queued
    created_at: Mapped[datetime] = created_at_column()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The worker updates this while a job runs. A running run whose heartbeat is old belongs to a
    # worker that stopped, and is put back in the queue.
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How many times a worker has claimed the run. A run whose worker keeps stopping is failed
    # rather than queued again once it reaches worker.MAX_RUN_ATTEMPTS.
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    # An automatic retry (queueing.queue_retry) waits out the failure cooldown: no worker claims
    # the run before this time. Null: claimable at once.
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 0 for a run someone asked for (an upload, Analyze again); n for the nth automatic retry in a
    # row, up to queueing.MAX_AUTOMATIC_RETRIES.
    retry_number: Mapped[int] = mapped_column(default=0, server_default="0")


class RunStep(Base):
    """One piece of work inside a run, with its own model and token counts. An analyze run has one step
    for each thing it did; a run a script made has one. The cost log is the sum of these, by model."""
    __tablename__ = "run_steps"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_runs.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[StepKind] = mapped_column(string_enum(StepKind))
    status: Mapped[StepStatus] = mapped_column(string_enum(StepStatus), default=StepStatus.RUNNING)
    model: Mapped[str | None]
    # What the step did with its result: embed "saved"; discover "saved" or "report only" (a report is
    # written without saving the themes); classify "saved" or "dry run"; confirm "confirmed" or
    # "demoted"; consolidate "applied" or "proposed" (groups found, nothing merged); promote "promoted"
    # or "nothing promoted"; items "saved" or "dry run"; group items "applied", "proposed" or "undone".
    # Null while running, after a failure, and when skipped.
    outcome: Mapped[str | None]
    reviews_processed: Mapped[int] = mapped_column(default=0)
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    error: Mapped[str | None] = mapped_column(Text)  # why the step failed
    notes: Mapped[str | None] = mapped_column(Text)  # warnings from a step that succeeded
    created_at: Mapped[datetime] = created_at_column()
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReviewTheme(Base):
    """One row per (review, theme). A review that fits no established theme gets rows for candidate
    themes (one per uncovered point) or for the "general" theme, so a review is unprocessed
    exactly when it has no rows here."""
    __tablename__ = "review_themes"

    review_id: Mapped[int] = mapped_column(
        ForeignKey("reviews.id", ondelete="CASCADE"), primary_key=True
    )
    theme_id: Mapped[int] = mapped_column(
        ForeignKey("themes.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    # Null only for code fallbacks (a review the model failed to classify, assigned to "general").
    sentiment: Mapped[Sentiment | None] = mapped_column(string_enum(Sentiment))
    run_id: Mapped[int] = mapped_column(
        ForeignKey("analysis_runs.id", ondelete="CASCADE"), index=True
    )


class ThemeItem(Base):
    """An item within a theme (extract_items.py): a named thing or a part of the theme's topic that
    reviews single out ("lemon tart", "check-in"), the level below the theme. One row per name the
    extraction gave (names that normalize alike share a row). Grouping (group_items.py) merges names
    for one item by `merged_into_id`, one level deep and reversibly, as consolidation merges
    candidates; counts follow the root. `restates_theme` on a root marks the group of names that only
    name the theme itself ("alligator bites" under a theme about fried alligator), which item counts
    list on its own instead of ranking it among the items."""
    __tablename__ = "theme_items"
    __table_args__ = (Index("uq_theme_items_theme_name", "theme_id", sql_text("lower(name)"), unique=True),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # The theme the review raised when the item was extracted (a group root at the time). Should that
    # theme later be merged into another candidate, counts follow it there.
    theme_id: Mapped[int] = mapped_column(ForeignKey("themes.id", ondelete="CASCADE"), index=True)
    name: Mapped[str]
    merged_into_id: Mapped[int | None] = mapped_column(ForeignKey("theme_items.id", ondelete="SET NULL"))
    merged_in_run_id: Mapped[int | None] = mapped_column(ForeignKey("analysis_runs.id", ondelete="SET NULL"))
    restates_theme: Mapped[bool] = mapped_column(default=False, server_default=sql_text("false"))
    restates_in_run_id: Mapped[int | None] = mapped_column(ForeignKey("analysis_runs.id", ondelete="SET NULL"))
    # The grouping run that last saw this name as a root; null until one has, which is what makes a
    # theme due for grouping.
    grouped_in_run_id: Mapped[int | None] = mapped_column(ForeignKey("analysis_runs.id", ondelete="SET NULL"))
    created_in_run_id: Mapped[int | None] = mapped_column(ForeignKey("analysis_runs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = created_at_column()


class ReviewItem(Base):
    """A review names an item, with its sentiment about that item."""
    __tablename__ = "review_items"

    review_id: Mapped[int] = mapped_column(ForeignKey("reviews.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[int] = mapped_column(ForeignKey("theme_items.id", ondelete="CASCADE"), primary_key=True, index=True)
    sentiment: Mapped[Sentiment] = mapped_column(string_enum(Sentiment))
    run_id: Mapped[int] = mapped_column(ForeignKey("analysis_runs.id", ondelete="CASCADE"), index=True)


class ItemExtraction(Base):
    """A (review, theme) pair whose items have been extracted, whether or not it named any, as
    review_themes marks a review classified. `theme_id` is the theme's root at the time."""
    __tablename__ = "item_extractions"

    review_id: Mapped[int] = mapped_column(ForeignKey("reviews.id", ondelete="CASCADE"), primary_key=True)
    theme_id: Mapped[int] = mapped_column(ForeignKey("themes.id", ondelete="CASCADE"), primary_key=True, index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("analysis_runs.id", ondelete="CASCADE"), index=True)


# The length of every stored embedding. The column type fixes it, so a model with another length
# needs a migration (and every review embedded again).
EMBEDDING_DIMENSIONS = 1024


class ReviewEmbedding(Base):
    """A review's embedding (embeddings.py), for search by meaning and the features built on it.
    In a table of its own so the reviews table and its queries stay lean, and so a change of model
    is explicit: `model` says which model made the vector, and only vectors of the configured model
    are used. Searches are always within one entity, which `entity_id` filters on directly."""
    __tablename__ = "review_embeddings"

    review_id: Mapped[int] = mapped_column(
        ForeignKey("reviews.id", ondelete="CASCADE"), primary_key=True
    )
    entity_id: Mapped[int] = mapped_column(
        ForeignKey("entities.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str]
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    created_at: Mapped[datetime] = created_at_column()


class ThemeEmbedding(Base):
    """The embedding of a theme's name, for matching a new candidate title to an existing candidate
    by meaning (classify_reviews.ThemeResolver)."""
    __tablename__ = "theme_embeddings"

    theme_id: Mapped[int] = mapped_column(
        ForeignKey("themes.id", ondelete="CASCADE"), primary_key=True
    )
    entity_id: Mapped[int] = mapped_column(
        ForeignKey("entities.id", ondelete="CASCADE"), index=True
    )
    model: Mapped[str]
    embedding: Mapped[Any] = mapped_column(Vector(EMBEDDING_DIMENSIONS))
    created_at: Mapped[datetime] = created_at_column()


class ChatRole(enum.StrEnum):
    USER = "user"            # a question
    ASSISTANT = "assistant"  # an answer


class ChatStatus(enum.StrEnum):
    COMPLETE = "complete"        # a question, or an answer that finished
    FAILED = "failed"            # the answer stopped on an error or a refusal
    INTERRUPTED = "interrupted"  # the client went away while the answer was being written


class ChatFeedback(enum.StrEnum):
    UP = "up"
    DOWN = "down"


class ChatConversation(Base):
    """One user's conversation with the chat assistant about one entity (chat.py). Only that user
    sees it, also on a public entity. Deleting one sets `deleted_at` and removes its messages' text,
    but keeps the rows, because the chat limits are counted from them. Deleting the entity does the
    same, and the foreign key then sets `entity_id` to null rather than deleting the rows."""
    __tablename__ = "chat_conversations"

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_id: Mapped[int | None] = mapped_column(ForeignKey("entities.id", ondelete="SET NULL"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatMessage(Base):
    """A question or an answer. An answer keeps what it cost and which tools it called (names and
    inputs, not the results), the reviews it cites, and the user's thumbs up or down. Questions count
    toward the user's daily limit and answers' cost toward the global ceiling."""
    __tablename__ = "chat_messages"
    __table_args__ = (
        Index("ix_chat_messages_conversation_id_created_at", "conversation_id", "created_at"),
        Index("ix_chat_messages_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("chat_conversations.id", ondelete="CASCADE"))
    role: Mapped[ChatRole] = mapped_column(string_enum(ChatRole))
    content: Mapped[str] = mapped_column(Text)
    cited_review_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list)
    status: Mapped[ChatStatus] = mapped_column(string_enum(ChatStatus), default=ChatStatus.COMPLETE)
    error: Mapped[str | None] = mapped_column(Text)  # why the answer failed or stopped
    notes: Mapped[str | None] = mapped_column(Text)  # remarks on the answer, such as citations removed
    model: Mapped[str | None]
    input_tokens: Mapped[int] = mapped_column(default=0)        # uncached input
    output_tokens: Mapped[int] = mapped_column(default=0)
    cache_write_tokens: Mapped[int] = mapped_column(default=0)
    cache_read_tokens: Mapped[int] = mapped_column(default=0)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 6), default=0)
    tool_calls: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    # The answer check: the draft when the check had it corrected, and what the check found and cost.
    draft: Mapped[str | None] = mapped_column(Text)
    verification: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    feedback: Mapped[ChatFeedback | None] = mapped_column(string_enum(ChatFeedback))
    feedback_comment: Mapped[str | None] = mapped_column(Text)
    feedback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
