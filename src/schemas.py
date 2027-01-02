"""Request and response models for the API."""
import enum
import json
import re
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from models import (
    ChatFeedback,
    ChatRole,
    ChatStatus,
    Entity,
    ImportStatus,
    RunStatus,
    RunType,
    Sentiment,
    StepKind,
    StepStatus,
    ThemeKind,
)

MAX_METADATA_BYTES = 10 * 1024


def one_line(value: str | None) -> str | None:
    """Collapse whitespace so a value is safe to put in a prompt. Empty becomes None."""
    if value is None:
        return None
    return re.sub(r"\s+", " ", value).strip() or None


class EntityFields(BaseModel):
    """The fields an entity's owner can set, with the cleanup both create and update share."""
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=1000)
    metadata: dict[str, Any] | None = None

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str | None) -> str | None:
        cleaned = one_line(value)
        if value is not None and cleaned is None:
            raise ValueError("name can't be blank.")
        return cleaned

    @field_validator("description")
    @classmethod
    def clean_description(cls, value: str | None) -> str | None:
        return one_line(value)

    @field_validator("metadata")
    @classmethod
    def metadata_not_huge(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and len(json.dumps(value).encode()) > MAX_METADATA_BYTES:
            raise ValueError(f"metadata must be under {MAX_METADATA_BYTES // 1024} KB.")
        return value


class EntityCreate(EntityFields):
    name: str = Field(min_length=1, max_length=200)


class EntityUpdate(EntityFields):
    """Every field is optional. A field that is left out is unchanged; a description of null clears it."""


class UserOut(BaseModel):
    """The signed-in user, from `/me`."""
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    display_name: str | None
    created_at: datetime


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    type: RunType
    status: RunStatus
    reviews_processed: int
    input_tokens: int
    output_tokens: int
    error: str | None  # why the run failed
    notes: str | None  # remarks, such as a skipped step or an automatic retry queued
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    not_before: datetime | None  # an automatic retry isn't started before this time
    retry_number: int  # 0 for a run someone asked for; n for the nth automatic retry in a row


class StepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kind: StepKind
    status: StepStatus
    model: str | None
    outcome: str | None
    reviews_processed: int  # for a classify step that is running, how many are done so far
    input_tokens: int
    output_tokens: int
    error: str | None  # why the step failed
    notes: str | None  # warnings from a step that succeeded
    started_at: datetime | None
    completed_at: datetime | None


class RunDetail(RunOut):
    """A run with the steps it has taken so far, in order."""
    steps: list[StepOut]


class EntityOut(BaseModel):
    id: int
    name: str
    description: str | None
    metadata: dict[str, Any]
    is_public: bool
    is_owner: bool
    review_count: int = Field(description="Every review of the entity, analyzed or not")
    analyzed_count: int = Field(
        description="Reviews that have been analyzed (have tags); the results count only these, and the rest are pending"
    )
    theme_count: int = Field(description="Established themes; 0 means not analyzed yet")
    created_at: datetime

    @classmethod
    def build(
        cls, entity: Entity, user_id: uuid.UUID, review_count: int, theme_count: int, analyzed_count: int = 0
    ) -> "EntityOut":
        return cls(
            id=entity.id,
            name=entity.name,
            description=entity.description,
            metadata=entity.metadata_,
            is_public=entity.is_public,
            is_owner=entity.owner_id == user_id,
            review_count=review_count,
            analyzed_count=analyzed_count,
            theme_count=theme_count,
            created_at=entity.created_at,
        )


class EntityListItem(EntityOut):
    """An entity in the list, with what a table of entities shows beside the counts."""
    latest_run_status: RunStatus | None = Field(description="The latest analysis run's status, if any")
    last_analyzed_at: datetime | None = Field(description="When the latest successful analysis finished")
    latest_review_at: datetime | None = Field(description="The newest review's date")


class EntityDetail(EntityOut):
    import_count: int
    latest_run: RunDetail | None


class ImportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str | None
    source: str
    rating_scale: dict[str, Any] | None
    status: ImportStatus
    rows_received: int
    rows_inserted: int
    rows_skipped: int
    rows_discarded: int  # inserted, then discarded by the owner before they were analyzed
    rows_unanalyzed: int = 0  # its reviews still waiting for analysis (no tags yet)
    error: str | None
    created_at: datetime


class AnalysisQueued(BaseModel):
    """What an upload did about analysis. `run` is null when nothing needed to be queued."""
    run: RunOut | None
    reused: bool
    message: str | None


class UploadResult(BaseModel):
    # `import` is a keyword, so the attribute is `import_` and the JSON key is `import`.
    model_config = ConfigDict(populate_by_name=True)

    import_: ImportOut = Field(serialization_alias="import")
    analysis: AnalysisQueued


class SentimentCounts(BaseModel):
    """Reviews by combined sentiment. A review with no sentiment (a code fallback) is in `total` only."""
    positive: int = 0
    negative: int = 0
    mixed: int = 0
    neutral: int = 0
    total: int = 0


class ThemeSummary(BaseModel):
    id: int
    kind: ThemeKind
    name: str
    description: str
    review_count: int
    share: float = Field(description="review_count as a fraction of the entity's classified reviews")
    sentiment: SentimentCounts
    recent_count: int = Field(description="Reviews in the recent window that raise the theme")
    quiet: bool = Field(description="No reviews in the recent window; a UI can collapse it")


class GeneralSummary(BaseModel):
    review_count: int
    share: float


class ThemeList(BaseModel):
    total_reviews: int
    classified_reviews: int
    as_of: datetime | None = Field(description="The latest review date; the recent window ends here")
    recent_days: int
    first_review_date: datetime | None = Field(
        default=None, description="The earliest review date among the reviews the filters select (all reviews without filters)"
    )
    last_review_date: datetime | None = Field(
        default=None, description="The latest review date among the reviews the filters select (all reviews without filters)"
    )
    general: GeneralSummary
    themes: list[ThemeSummary]
    candidates: list[ThemeSummary] | None = Field(
        default=None, description="The listed candidates, when asked for with include_candidates"
    )


class ThemeReviewOut(BaseModel):
    id: int
    title: str | None
    text: str
    rating: float | None
    review_date: datetime | None
    sentiment: Sentiment | None = Field(description="The review's combined sentiment for the theme")
    items: list["ReviewItemOut"] = Field(
        default_factory=list, description="The items the review names under the theme, each with its sentiment"
    )


class ReviewTag(BaseModel):
    id: int
    name: str
    kind: ThemeKind
    sentiment: Sentiment | None = Field(description="The review's combined sentiment for the theme")


class ReviewListItem(BaseModel):
    id: int
    title: str | None
    text: str
    rating: float | None
    review_date: datetime | None
    themes: list[ReviewTag] = Field(description="Themes first, then emerging topics, then General")


class ThemeFacet(BaseModel):
    id: int
    name: str
    kind: ThemeKind
    count: int = Field(description="Reviews that raise the theme under the filters (see the facets endpoint)")
    sentiments: SentimentCounts | None = Field(
        None, description="A chosen theme's mentions by sentiment under the other filters"
    )


class OverallSentimentCounts(BaseModel):
    """Reviews by their overall sentiment across all their themes, each counted once."""
    only_positive: int
    only_negative: int
    positive_and_negative: int = Field(description="Positive and negative tags, or a mixed one")
    neutral_only: int = Field(description="Only neutral or unknown sentiments")


class ReviewFacets(BaseModel):
    total: int = Field(description="Reviews the filters select")
    themes: list[ThemeFacet]
    ratings: "RatingSummary"
    period_interval: str
    periods: list["PeriodCount"] = Field(
        description="Reviews per period (on period_interval) under every filter but the period, oldest first"
    )
    overall_sentiment: OverallSentimentCounts = Field(
        description="The selected reviews by their overall sentiment across all their themes"
    )


class RatingBucket(BaseModel):
    label: str = Field(description="The level ('5'), range ('80–100'), or label ('good')")
    count: int


class RatingScaleSummary(BaseModel):
    scale: dict[str, Any] = Field(description="The rating scale, as the imports declared it")
    count: int = Field(description="Reviews with a rating on this scale")
    average: float = Field(
        description="The mean stored rating: the number itself on a numeric scale, the share positive "
        "on a binary one, and the mean label index (lowest label 0) on labels"
    )
    buckets: list[RatingBucket] = Field(description="The distribution, highest rating first")


class RatingSummary(BaseModel):
    total_reviews: int
    rated_reviews: int
    scales: list[RatingScaleSummary] = Field(
        description="One summary per rating scale, most ratings first; empty when no review has a rating"
    )


class TrendPoint(BaseModel):
    period_start: datetime
    sentiment: SentimentCounts = Field(description="The theme's reviews in the period, by sentiment")
    period_reviews: int = Field(
        description="The entity's classified reviews in the period: the denominator for the theme's share"
    )


class ThemeRatingImpact(BaseModel):
    id: int
    kind: ThemeKind
    name: str
    rated_reviews: int = Field(description="Rated reviews (on the scale) that raise the theme")
    average_with: float = Field(description="Their average rating")
    average_without: float | None = Field(
        description="The average rating of the other rated reviews; null when every rated review raises it"
    )
    effect: float = Field(
        description="How far the theme's reviews move the overall average from what it would be if they "
        "were rated like the rest: (rated_reviews / all rated reviews) x (average_with - average_without)"
    )
    p_value: float | None = Field(
        description="Welch's t-test p-value for average_with against average_without; null when either "
        "side has fewer than 2 reviews or neither varies"
    )
    significant: bool = Field(
        description="The difference is significant once corrected for testing every theme "
        "(Benjamini-Hochberg, 5% false discovery rate)"
    )


class ThemeRatings(BaseModel):
    scale: dict[str, Any] | None = Field(
        description="The rating scale compared on; null when no review has a rating"
    )
    rated_reviews: int = Field(description="Classified reviews with a rating on the scale")
    average: float | None = Field(description="Their average rating")
    themes: list[ThemeRatingImpact] = Field(
        description="Discovered themes and listed candidates with rated reviews, most negative effect first"
    )


class PeriodCount(BaseModel):
    period_start: datetime
    reviews: int = Field(description="The entity's classified reviews in the period")


class ReviewPeriods(BaseModel):
    interval: str
    periods: list[PeriodCount] = Field(description="Every period with classified reviews, oldest first")


class ThemeChange(BaseModel):
    id: int
    kind: ThemeKind
    name: str
    description: str
    previous: SentimentCounts
    current: SentimentCounts
    previous_share: float = Field(description="previous.total over the previous period's reviews")
    current_share: float = Field(description="current.total over the current period's reviews")
    share_change_p: float | None = Field(
        description="Fisher's exact test p-value for the change in share; null when the previous period "
        "has no reviews"
    )
    share_change_clear: bool = Field(
        description="The change in share is significant once corrected for testing every theme "
        "(Benjamini-Hochberg, 5% false discovery rate)"
    )
    negative_change_p: float | None = Field(
        description="Fisher's exact test p-value for the change in the negative share of the theme's "
        "reviews; null when either period has none of them"
    )
    negative_change_clear: bool = Field(
        description="The change in the negative share is significant, corrected the same way; false "
        "when either period has none of the theme's reviews"
    )


class ThemeChanges(BaseModel):
    interval: str
    period_start: datetime | None = Field(description="The period compared; null when no review is dated")
    previous_start: datetime | None = Field(
        description="The period it is compared with: the one asked for, or by default the one before it"
    )
    current_reviews: int
    previous_reviews: int
    periods: list[PeriodCount] = Field(description="Every period with reviews, oldest first, to choose from")
    themes: list[ThemeChange] = Field(
        description="Discovered themes and listed candidates raised in either period, biggest change in "
        "share first"
    )


class ThemeTrend(BaseModel):
    theme_id: int
    interval: str
    points: list[TrendPoint]


class ItemName(BaseModel):
    name: str
    review_count: int


class ItemSummary(BaseModel):
    """An item within a theme (a group of names merged by grouping, counted under the name kept)."""
    id: int
    name: str
    review_count: int = Field(description="Reviews that name the item (any of its names), each once")
    share: float = Field(description="review_count as a fraction of the theme's reviews (theme_reviews)")
    sentiment: SentimentCounts = Field(description="Those reviews by their combined sentiment about the item")


class ThemeItemsOut(BaseModel):
    theme_id: int
    theme_reviews: int = Field(description="Reviews that raise the theme, under the filters: the denominator for shares")
    extracted_reviews: int = Field(
        description="Of those, the reviews whose items have been extracted; fewer than theme_reviews while extraction "
        "is catching up, so counts cover only these"
    )
    reviews_with_items: int = Field(description="Reviews that name at least one item, the theme itself included")
    items: list[ItemSummary] = Field(description="Most reviews first, then by name; the theme itself is not among them")
    theme_itself: ItemSummary | None = Field(
        description="Names that only name the theme itself (grouping's mark), counted on their own rather than ranked "
        "among the items; the mark can be wrong for a theme with two subjects, so it is listed, not dropped"
    )
    theme_itself_names: list[ItemName] = Field(
        description="The names in theme_itself, with the reviews giving each, most first"
    )


class ItemTrend(BaseModel):
    theme_id: int
    item_id: int
    name: str
    interval: str
    points: list[TrendPoint] = Field(
        description="The item's reviews per period by sentiment; period_reviews is the theme's reviews in the period"
    )


class ReviewItemOut(BaseModel):
    id: int
    name: str
    sentiment: Sentiment
    theme_itself: bool = Field(description="The name only names the theme itself")


# ReviewFacets names RatingSummary, and ThemeReviewOut ReviewItemOut, which are defined after them.
ReviewFacets.model_rebuild()
ThemeReviewOut.model_rebuild()


# --- chat ---------------------------------------------------------------------------------------

MAX_QUESTION_CHARS = 2000
MAX_FEEDBACK_COMMENT_CHARS = 1000


class ChatView(enum.StrEnum):
    ENTITY = "entity"
    THEME = "theme"
    REVIEWS = "reviews"
    CHANGES = "changes"
    SUMMARY = "summary"


class ChatPageTheme(BaseModel):
    id: int
    sentiments: list[Sentiment] = Field(default=[], max_length=4)


class ChatPageItem(BaseModel):
    """An item chosen on a theme's page, with the sentiments about it its reviews are limited to."""
    id: int
    sentiments: list[Sentiment] = Field(default=[], max_length=4)


class ChatPage(BaseModel):
    """What the user has on screen when they ask, so a question can refer to it ("why is this so
    negative?"): the page and the filters set on it, in the API's own terms."""

    view: ChatView
    themes: list[ChatPageTheme] = Field(default=[], max_length=50, description="The theme's page, or the themes ticked")
    items: list[ChatPageItem] = Field(
        default=[], max_length=10, description="On a theme's page: the items chosen, its reviews being those naming one"
    )
    match: Literal["any", "all"] = "any"
    rating: list[Annotated[str, Field(max_length=100)]] = Field(default=[], max_length=20)
    rating_scale: dict[str, Any] | None = None
    interval: Literal["week", "month", "quarter", "year"] | None = None
    period: list[datetime] = Field(default=[], max_length=400)
    compare_to: datetime | None = Field(default=None, description="On the period comparison: the period compared with")
    q: str | None = Field(default=None, max_length=500)
    search_mode: Literal["words", "meaning"] = "words"


class ChatQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    page: ChatPage | None = Field(default=None, description="What the user has on screen")
    conversation_id: int | None = Field(
        default=None, description="Continue this conversation; leave out to start a new one"
    )

    @field_validator("question")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Ask a question.")
        return value.strip()


class ChatCitation(BaseModel):
    id: int
    title: str | None
    snippet: str
    rating: float | None
    review_date: datetime | None


class ChatMessageOut(BaseModel):
    id: int
    role: ChatRole
    content: str = Field(description="An answer cites reviews as [r:ID]; each ID is in `citations`")
    status: ChatStatus
    citations: list[ChatCitation] = []
    feedback: ChatFeedback | None = None
    feedback_comment: str | None = None
    created_at: datetime


class ChatConversationOut(BaseModel):
    id: int
    entity_id: int
    created_at: datetime
    updated_at: datetime
    messages: list[ChatMessageOut]


class ChatFeedbackIn(BaseModel):
    rating: ChatFeedback | None = Field(description="up, down, or null to clear")
    comment: str | None = Field(default=None, max_length=MAX_FEEDBACK_COMMENT_CHARS)

    @field_validator("comment")
    @classmethod
    def blank_is_none(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None


class ChatFeedbackOut(BaseModel):
    message_id: int
    feedback: ChatFeedback | None
    feedback_comment: str | None
