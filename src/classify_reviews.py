"""Classification: tag an entity's reviews with its themes, and a sentiment for each tag.

Every classified review gets at least one review_themes row, so "unprocessed" means "has no rows".
The model sees the entity's established themes, then the emerging candidate themes
that enough reviews have raised, then the `general` theme. For each review it returns assignments
that name a listed theme by ID, or give a short title for a specific point no listed theme covers.
Code turns each new title into a candidate theme (reusing a candidate with the same normalized
title, or, when embeddings are configured, the candidate closest in meaning above a calibrated
cutoff), so a review can carry several uncovered points. Reviews the model fails on after a retry,
and reviews with almost no text, are assigned to `general` by code.

Candidates are later merged by consolidation and promoted by consolidate_themes.py.

The functions take their session and API client as arguments so the job worker can reuse them.

Usage (from src/):
    python classify_reviews.py <entity_id> [--limit 100] [--seed A] [--model M] [--dry-run]
    python classify_reviews.py <entity_id> --review-ids evals/cochon_dev_ids.txt

--limit takes a reproducible pseudo-random sample (change --seed for a different one), which is
how to compare prompts or models on identical reviews. --dry-run records the run but saves no
tags and creates no candidates. --review-ids classifies exactly the reviews listed in a file (one
ID per line), tagged or not, always as a dry run: it is how a prompt is scored against the
hand-labelled sets in evals/.
"""
import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from anthropic import AsyncAnthropic, transform_schema
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import String, cast, func, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

import discover_themes as discover
from config import settings
from database import async_session_maker, engine
from embeddings import Embedder, EmbeddingError, configured_embedder, store_theme_vectors, theme_input
from models import (
    AnalysisRun,
    Entity,
    Review,
    ReviewTheme,
    Sentiment,
    StepKind,
    Theme,
    ThemeEmbedding,
    ThemeKind,
)
from theme_stats import combine_sentiments
from tracking import begin_step

# A new title reuses the candidate whose name is closest in meaning when the cosine similarity of
# the two names is at least this. Chosen for precision (evals/title_match.py, "Matching candidate
# titles" in docs/decisions.md): a wrong match folds a distinct point into another for good, while
# a missed one is left to consolidation, as before. Below about 0.97, sibling items come together
# ("Fried redfish" and "Fried red snapper" at 0.95); above it, mostly one item spelled two ways.
TITLE_MATCH_CUTOFF = 0.97

MODEL = "claude-haiku-5-5"  # the cheapest model; compare against Sonnet with --model
PROMPT_VERSION = 9  # see docs/decisions.md
CHUNK_SIZE = 20  # reviews per request
# Requests in flight at once. Each chunk takes about 24 seconds and writes about 6,600 tokens (the
# model's thinking included), so 5 at a time came to about 80,000 output tokens a minute, which
# hit a 429 at the organization's limit of 80,000. 3 keeps it near 50,000.
CONCURRENCY = 3
# Classification tags every topic a review raises, so it sees the whole review. The cap only bounds a
# pathological upload (a chunk of 20 such reviews is about 50,000 input tokens); every review loaded so
# far is 5,000 characters or less, Yelp's own limit.
MAX_REVIEW_CHARS = 10000
# Includes the model's adaptive thinking. A chunk of 20 used 7,600 of an earlier 8,000, and three
# chunks in a real run were cut off mid-answer, so the whole chunk fell back to `general`.
MAX_OUTPUT_TOKENS = 16000
MAX_ATTEMPTS = 2
MIN_LETTERS = 4  # reviews with fewer letters skip the model and go straight to `general`
MAX_TITLE_CHARS = 80
# A candidate is shown to the classifier only once at least this many reviews have raised it, so
# the prompt lists the recurring ones and not hundreds of one-off titles.
CANDIDATE_MIN_REVIEWS = 10
OUTPUT_DIR = Path(__file__).parent / "classifications"
# A new candidate starts with this description until describe_themes.py writes a real one.
PLACEHOLDER_DESCRIPTION = 'Candidate theme from an uncovered point titled "{title}".'
PLACEHOLDER_PREFIX = "Candidate theme from"

SYSTEM_PROMPT_TEMPLATE = """You classify customer reviews of {subject}.
For each review, decide which of the themes below it discusses, and how the reviewer feels
about each one.

Established themes:
{established_list}
{candidate_section}
Rules:
- Assign a review to every established theme whose topic it reasonably discusses, whatever its
  sentiment. Most reviews discuss one to three themes. Do not stretch a theme to cover unrelated
  feedback.
- Sentiment is the reviewer's feeling about that theme's topic only:
  - positive or negative: the reviewer likes or dislikes it.
  - mixed: the review says something good and something bad about that same topic, even when
    one side is a single remark ("the battery lasts all day but takes hours to charge", "the new
    layout looks cleaner but is harder to navigate"). A complaint about one topic doesn't make
    another topic mixed.
  - neutral: the topic is mentioned without any judgement of it ("we booked through the
    website", "I mostly use it for podcasts", "I bought it as a gift"), or with a lukewarm word
    that is neither praise nor complaint ("decent", "okay", "average").
- A judgement that covers several topics at once applies to each topic it covers, even when the
  review names a topic without judging it on its own. That includes a list ("the pool, the gym
  and the spa were all excellent"), a range ("everything from setup to customer support was
  painless"), or a judgement of the whole or of everything of one kind ("best hotel we've stayed
  in", "every feature I've tried works well") after the review has named topics it covers. What
  the review says about a topic itself overrides it: "great phone, though the camera is weak"
  makes the camera negative. A judgement of one area doesn't reach another: praise of the staff
  doesn't cover the rooms, and praise of the support team doesn't cover the product itself.
  Criticism works the same way: "worst stay I've ever had" makes each part of the stay the
  review names negative.
- If a review makes a specific point that no established theme covers, add one more assignment
  for that point. If it matches an emerging theme from the list (when there is one), use that
  theme's id. Otherwise set theme_id to null and give new_theme_title: a short, opinion-free
  title for the point (for example "Short ribs" or "Parking", not "Great short ribs"). Use the
  reviewer's own words for the item or topic they name, and do not add words the review doesn't
  use, such as "entree", "dish", "special", or "item". Use the same wording each time the same
  point comes up. Add one assignment per distinct point.
- A title must name a specific topic or item that a reader could act on. Never use a verdict on
  the whole product or visit as a title, such as "Overall satisfaction", "Overall quality",
  "Overall experience", "Everything", or "Recommendation". A review that gives only such a
  verdict has no discernible topic.
- Praise or criticism of the company, brand or product as a whole ("a fine company", "love this
  brand", "nothing beats it") is such a verdict, not a topic. So is general praise or criticism
  of what it offers, whatever it is called ("great food", "great content", "good products"), even
  when the rest of the review is about something else ("great content, but the app crashes").
  Don't give it a title of its own, and don't assign it to a theme whose topic is narrower, such
  as trust, reputation or value, unless the review says something about that topic itself ("I've
  trusted them for years", "worth every penny"). A remark on one particular part of what is
  offered, such as one dish, one program, or a subject that is covered or missing, is a topic.
- Use "General" (id {general_id}) only when a review has no discernible topic, such as "Great!",
  "Love it", or "meh". Never combine it with another theme.
- Every review gets at least one assignment."""

CANDIDATE_SECTION_TEMPLATE = """
Emerging themes (specific points that other reviews raised and no established theme covers; use
one only when the review clearly raises that point):
{candidate_list}
"""


class ThemeAssignment(BaseModel):
    theme_id: int | None = Field(
        description="The id of a listed theme, or null for a point no listed theme covers."
    )
    new_theme_title: str | None = Field(
        description="Only when theme_id is null: a short, opinion-free title for the point. "
        "Otherwise null."
    )
    sentiment: Sentiment


class ReviewClassification(BaseModel):
    review_number: int = Field(description="The number shown in brackets before the review")
    assignments: list[ThemeAssignment] = Field(min_length=1)


class ChunkClassification(BaseModel):
    reviews: list[ReviewClassification]


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class ThemeSet:
    """The themes the classifier is shown."""
    established: list[Theme]
    candidates: list[Theme]  # unmerged candidates raised by enough reviews, most common first
    general: Theme

    @property
    def all_themes(self) -> list[Theme]:
        return [*self.established, *self.candidates, self.general]


@dataclass(frozen=True)
class Assignment:
    """A tag: an existing theme, or (theme_id None) a new candidate to create from new_title."""
    theme_id: int | None
    sentiment: Sentiment | None
    new_title: str | None = None


@dataclass
class ClassifiedReview:
    review_id: int
    text: str
    assignments: list[Assignment]
    fallback: str | None = None  # why code assigned `general`, if it did


@dataclass
class ClassificationOutcome:
    classified: list[ClassifiedReview] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)
    theme_info: dict[int, tuple[str, ThemeKind]] = field(default_factory=dict)  # id -> name, kind
    title_matches: list["TitleMatch"] = field(default_factory=list)  # new titles reused by meaning

    @property
    def fallbacks(self) -> list[ClassifiedReview]:
        return [review for review in self.classified if review.fallback]


def normalize_title(title: str) -> str:
    """A matching key: lower case, single spaces, and the last word without a plural 's'."""
    words = re.sub(r"[^\w\s/&'-]", "", title.lower()).split()
    if words:
        last = words[-1]
        if len(last) > 4 and last.endswith("ies"):
            last = last[:-3] + "y"
        elif len(last) > 4 and last.endswith(("ches", "shes", "xes", "zes", "sses")):
            last = last[:-2]
        elif len(last) > 3 and last.endswith("s") and not last.endswith("ss"):
            last = last[:-1]
        words[-1] = last
    return " ".join(words)


def is_placeholder(description: str) -> bool:
    return description.startswith(PLACEHOLDER_PREFIX)


def is_valid_title(title: str) -> bool:
    return (
        0 < len(title) <= MAX_TITLE_CHARS
        and not discover.RESIDUAL_NAME_PATTERN.search(title)
        and normalize_title(title) not in discover.RESERVED_THEME_NAMES
    )


async def candidate_review_counts(db: AsyncSession, entity_id: int) -> dict[int, int]:
    """Reviews that raised each candidate, counting a merged candidate toward the theme it merged into."""
    root_id = func.coalesce(Theme.merged_into_id, Theme.id)
    rows = await db.execute(
        select(root_id, func.count(func.distinct(ReviewTheme.review_id)))
        .join(Theme, Theme.id == ReviewTheme.theme_id)
        .where(Theme.entity_id == entity_id, Theme.kind == ThemeKind.CANDIDATE)
        .group_by(root_id)
    )
    return {theme_id: count for theme_id, count in rows.all()}


async def load_theme_set(
    db: AsyncSession, entity_id: int, min_candidate_reviews: int = CANDIDATE_MIN_REVIEWS
) -> ThemeSet:
    themes = (
        await db.scalars(select(Theme).where(Theme.entity_id == entity_id).order_by(Theme.id))
    ).all()
    established = [t for t in themes if t.kind == ThemeKind.ESTABLISHED and t.merged_into_id is None]
    general = next((t for t in themes if t.kind == ThemeKind.GENERAL), None)
    # Confirming themes can demote every discovered theme to a candidate, so candidates count too.
    if not any(t.kind != ThemeKind.GENERAL for t in themes):
        raise RuntimeError("This entity has no themes yet; run discovery first.")
    if general is None:
        raise RuntimeError("This entity is missing its `general` theme.")
    counts = await candidate_review_counts(db, entity_id)
    candidates = [
        t for t in themes
        if t.kind == ThemeKind.CANDIDATE
        and t.merged_into_id is None
        and counts.get(t.id, 0) >= min_candidate_reviews
    ]
    candidates.sort(key=lambda t: -counts[t.id])
    return ThemeSet(established=established, candidates=candidates, general=general)


def build_system_prompt(entity: Entity, themes: ThemeSet) -> str:
    subject = f"{entity.name} ({entity.description})" if entity.description else entity.name
    established_list = "\n".join(
        f"- id {theme.id}, {theme.name}: {theme.description}" for theme in themes.established
    ) or "(none yet)"
    candidate_section = ""
    if themes.candidates:
        candidate_list = "\n".join(f"- id {theme.id}, {theme.name}" for theme in themes.candidates)
        candidate_section = CANDIDATE_SECTION_TEMPLATE.format(candidate_list=candidate_list)
    return SYSTEM_PROMPT_TEMPLATE.format(
        subject=subject,
        established_list=established_list,
        candidate_section=candidate_section,
        general_id=themes.general.id,
    )


def build_output_schema(themes: ThemeSet) -> dict[str, Any]:
    """The API schema for a chunk's answer, with theme IDs restricted to the listed themes."""
    schema = transform_schema(ChunkClassification)
    theme_id_options = schema["$defs"]["ThemeAssignment"]["properties"]["theme_id"]["anyOf"]
    integer_option = next(option for option in theme_id_options if option["type"] == "integer")
    integer_option["enum"] = [theme.id for theme in themes.all_themes]
    return schema


def has_enough_text(text: str) -> bool:
    return len(re.findall(r"[^\W\d_]", text)) >= MIN_LETTERS


def clean_assignments(
    assignments: list[ThemeAssignment], themes: ThemeSet
) -> list[Assignment] | None:
    """Valid, distinct assignments, with `general` dropped when real themes are present.

    A theme or title given twice is kept once, with its sentiments combined (positive and negative
    make mixed), as the read side combines a review's tags under one theme. Returns None if nothing
    valid is left.
    """
    allowed_ids = {theme.id for theme in themes.all_themes}
    by_key: dict[int | str, Assignment] = {}  # theme ID, or a new title's normalized form
    for assignment in assignments:
        if assignment.theme_id is not None:
            if assignment.theme_id not in allowed_ids:
                continue
            key, new = assignment.theme_id, Assignment(assignment.theme_id, assignment.sentiment)
        elif assignment.new_theme_title:
            title = " ".join(assignment.new_theme_title.split())
            if not is_valid_title(title):
                continue
            key, new = normalize_title(title), Assignment(None, assignment.sentiment, title)
        else:
            continue
        by_key[key] = with_sentiment_of(by_key[key], new) if key in by_key else new
    cleaned = list(by_key.values())
    if len(cleaned) > 1:
        cleaned = [item for item in cleaned if item.theme_id != themes.general.id]
    return cleaned or None


def with_sentiment_of(kept: Assignment, other: Assignment) -> Assignment:
    """`kept`, with `other`'s sentiment combined into its own."""
    return replace(kept, sentiment=combine_sentiments([kept.sentiment, other.sentiment]))


async def classify_chunk(
    client: AsyncAnthropic,
    model: str,
    system_prompt: str,
    schema: dict[str, Any],
    themes: ThemeSet,
    chunk: list[tuple[int, str]],
    usage: TokenUsage,
) -> tuple[dict[int, list[Assignment]], dict[int, str]]:
    """Classify numbered reviews. Returns (assignments by number, fallback reasons by number).

    Reviews that come back missing or invalid are retried once, then assigned to `general`
    with no sentiment.
    """
    texts = dict(chunk)
    results: dict[int, list[Assignment]] = {}
    pending = list(texts)
    reason = "no valid answer"

    for _ in range(MAX_ATTEMPTS):
        numbered_reviews = "\n\n".join(
            f"[{number}] {texts[number][:MAX_REVIEW_CHARS]}" for number in pending
        )
        response = await client.messages.create(
            model=model,
            max_tokens=MAX_OUTPUT_TOKENS,
            system=system_prompt,
            messages=[{"role": "user", "content": f"Reviews:\n\n{numbered_reviews}"}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        )
        usage.input_tokens += response.usage.input_tokens
        usage.output_tokens += response.usage.output_tokens
        try:
            answer = next(block.text for block in response.content if block.type == "text")
            parsed = ChunkClassification.model_validate_json(answer)
        except (ValidationError, StopIteration) as error:
            if response.stop_reason == "max_tokens":
                reason = "answer cut off at the output token limit"
            else:
                reason = f"unparseable answer ({type(error).__name__})"
            continue
        for item in parsed.reviews:
            if item.review_number in pending:
                assignments = clean_assignments(item.assignments, themes)
                if assignments:
                    results[item.review_number] = assignments
                    pending.remove(item.review_number)
        if not pending:
            break
        reason = "missing or invalid in the model's answer"

    fallbacks = {number: reason for number in pending}
    for number in pending:
        results[number] = [Assignment(themes.general.id, None)]
    return results, fallbacks


@dataclass
class TitleMatch:
    title: str
    theme_id: int
    theme_name: str
    similarity: float


class ThemeResolver:
    """Turns a new title into a theme ID, creating a candidate theme when nothing matches.

    A title matches any existing theme of the entity (any kind, merged ones through the theme they
    merged into) with the same normalized name. With an embedder, a title that matches no name is
    then compared by meaning with the entity's candidates (merged ones included, each standing for
    the candidate it merged into) and reuses the closest when the similarity is at least
    TITLE_MATCH_CUTOFF. Only candidates: the classifier was shown the established themes and chose
    not to use them, so matching a title to one would overrule it, and a group whose candidate has
    since been promoted no longer counts for the same reason. A new candidate's name vector is
    stored as it is created, so later titles in the run, and later runs, can match it.

    Creation happens one title at a time on the single writing session, and the unique index on
    (entity, lower(name)) backs it up.
    """

    def __init__(self, db: AsyncSession, entity_id: int, run_id: int, embedder: Embedder | None = None):
        self.db, self.entity_id, self.run_id, self.embedder = db, entity_id, run_id, embedder
        self.index: dict[str, int] = {}
        self.candidate_ids: list[int] = []  # the candidate (group root) each vector stands for
        self.candidate_names: list[str] = []
        self.vectors = np.zeros((0, 0), dtype=np.float32)  # unit rows, one per candidate name
        self.title_vectors: dict[str, np.ndarray] = {}
        self.matches: list[TitleMatch] = []
        self.embedding_tokens = 0
        self.embedding_failure: str | None = None  # why matching by meaning stopped part way, if it did

    async def load(self) -> None:
        rows = await self.db.execute(
            select(Theme.id, Theme.name, Theme.merged_into_id).where(Theme.entity_id == self.entity_id)
        )
        self.index = {normalize_title(name): merged_into_id or theme_id for theme_id, name, merged_into_id in rows.all()}
        if self.embedder is None:
            return
        root = aliased(Theme)
        vectors = (
            await self.db.execute(
                select(root.id, root.name, ThemeEmbedding.embedding)
                .select_from(Theme)
                .join(ThemeEmbedding, ThemeEmbedding.theme_id == Theme.id)
                .join(root, root.id == func.coalesce(Theme.merged_into_id, Theme.id))
                .where(
                    Theme.entity_id == self.entity_id,
                    Theme.kind == ThemeKind.CANDIDATE,
                    root.kind == ThemeKind.CANDIDATE,
                    ThemeEmbedding.model == self.embedder.model,
                )
            )
        ).all()
        self.candidate_ids = [root_id for root_id, _, _ in vectors]
        self.candidate_names = [name for _, name, _ in vectors]
        self.vectors = unit_rows([vector for _, _, vector in vectors])

    async def prepare(self, titles: list[str]) -> None:
        """Embed, in one request, the titles that no name matches and that have no vector yet.

        Matching by meaning is a refinement: if Voyage can't be reached (or refuses the key), the rest
        of the run matches titles by name only, and an unmatched near-duplicate becomes a candidate
        for consolidation to merge. Classification must not fail for it.
        """
        if self.embedder is None or self.embedding_failure is not None:
            return
        new = sorted({
            normalize_title(title): title for title in titles
            if normalize_title(title) not in self.index and normalize_title(title) not in self.title_vectors
        }.items())
        if not new:
            return
        try:
            result = await self.embedder.embed_documents([theme_input(title) for _, title in new])
        except EmbeddingError as error:
            self.embedding_failure = str(error)  # not tried again this run: each try waits on retries
            return
        self.embedding_tokens += result.tokens
        for (key, _), vector in zip(new, unit_rows(result.vectors)):
            self.title_vectors[key] = vector

    def closest(self, key: str) -> tuple[int, str, float] | None:
        """The candidate closest in meaning to a prepared title: (its group's ID, name, similarity)."""
        vector = self.title_vectors.get(key)
        if vector is None or not self.candidate_ids:
            return None
        similarities = self.vectors @ vector
        best = int(similarities.argmax())
        return self.candidate_ids[best], self.candidate_names[best], float(similarities[best])

    async def resolve(self, title: str) -> int:
        key = normalize_title(title)
        if key in self.index:
            return self.index[key]
        closest = self.closest(key)
        if closest is not None and closest[2] >= TITLE_MATCH_CUTOFF:
            theme_id, name, similarity = closest
            self.matches.append(TitleMatch(title, theme_id, name, similarity))
            self.index[key] = theme_id
            return theme_id
        theme_id = (
            await self.db.execute(
                postgres_insert(Theme)
                .values(
                    entity_id=self.entity_id,
                    kind=ThemeKind.CANDIDATE,
                    name=title,
                    description=PLACEHOLDER_DESCRIPTION.format(title=title),
                    created_in_run_id=self.run_id,
                )
                .on_conflict_do_nothing()
                .returning(Theme.id)
            )
        ).scalar_one_or_none()
        if theme_id is None:  # the same name in another spelling of the key already exists
            theme_id = await self.db.scalar(
                select(func.coalesce(Theme.merged_into_id, Theme.id)).where(
                    Theme.entity_id == self.entity_id, func.lower(Theme.name) == title.lower()
                )
            )
        elif key in self.title_vectors:  # a new candidate: keep its vector for later titles and runs
            vector = self.title_vectors[key]
            await store_theme_vectors(self.db, self.embedder.model, self.entity_id, [theme_id], [vector.tolist()])
            self.candidate_ids.append(theme_id)
            self.candidate_names.append(title)
            self.vectors = np.vstack([self.vectors, vector]) if len(self.vectors) else vector[np.newaxis, :]
        self.index[key] = theme_id
        return theme_id


def unit_rows(vectors) -> np.ndarray:
    """Vectors as rows of a float32 matrix, each scaled to length 1, so a dot product is the cosine."""
    if not len(vectors):
        return np.zeros((0, 0), dtype=np.float32)
    matrix = np.array([np.asarray(vector, dtype=np.float32) for vector in vectors])
    return matrix / np.linalg.norm(matrix, axis=1, keepdims=True)


async def resolve_review(review: ClassifiedReview, resolver: ThemeResolver) -> ClassifiedReview:
    """Replace the review's new titles with theme IDs, creating candidates as needed.

    Two assignments can land on one theme (a title naming a theme also given by ID, or two titles
    matching one candidate); their sentiments are combined.
    """
    resolved: dict[int, Assignment] = {}
    for assignment in review.assignments:
        theme_id = assignment.theme_id
        if theme_id is None:
            theme_id = await resolver.resolve(assignment.new_title)
        new = Assignment(theme_id, assignment.sentiment)
        resolved[theme_id] = with_sentiment_of(resolved[theme_id], new) if theme_id in resolved else new
    return ClassifiedReview(review.review_id, review.text, list(resolved.values()), review.fallback)


async def fetch_unprocessed(
    db: AsyncSession,
    entity_id: int,
    limit: int | None,
    seed: str,
    include_processed: bool = False,
    review_ids: list[int] | None = None,
    max_reviews: int | None = None,
) -> list[tuple[int, str]]:
    """Reviews with no review_themes rows. With a limit: a reproducible pseudo-random sample.
    Without one, oldest first, at most `max_reviews` of them (the worker's cap on a run).

    include_processed also returns already tagged reviews, for dry-run trials of a new prompt.
    review_ids returns exactly those of the entity's reviews, tagged or not (the caller makes it a
    dry run), in ID order.
    """
    if review_ids is not None:
        query = (
            select(Review.id, Review.text)
            .where(Review.entity_id == entity_id, Review.id.in_(review_ids))
            .order_by(Review.id)
        )
        return [(review_id, text) for review_id, text in (await db.execute(query)).all()]
    already_tagged = (
        select(ReviewTheme.review_id).where(ReviewTheme.review_id == Review.id).exists()
    )
    query = select(Review.id, Review.text).where(Review.entity_id == entity_id)
    if not include_processed:
        query = query.where(~already_tagged)
    if limit:
        query = query.order_by(func.md5(cast(Review.id, String) + seed)).limit(limit)
    else:
        query = query.order_by(Review.id)
        if max_reviews is not None:
            query = query.limit(max_reviews)
    return [(review_id, text) for review_id, text in (await db.execute(query)).all()]


async def save_classifications(
    db: AsyncSession, run_id: int, classified: list[ClassifiedReview]
) -> None:
    """Save resolved tags (every assignment must have a theme_id)."""
    rows = [
        {
            "review_id": review.review_id,
            "theme_id": assignment.theme_id,
            "sentiment": assignment.sentiment,
            "run_id": run_id,
        }
        for review in classified
        for assignment in review.assignments
    ]
    if rows:
        await db.execute(postgres_insert(ReviewTheme).on_conflict_do_nothing(), rows)
    await db.commit()


async def run_classification(
    db: AsyncSession,
    client: AsyncAnthropic,
    entity: Entity,
    *,
    model: str = MODEL,
    limit: int | None = None,
    seed: str = "0",
    dry_run: bool = False,
    include_processed: bool = False,
    review_ids: list[int] | None = None,
    run: AnalysisRun | None = None,
    embedder: Embedder | None = None,
    max_reviews: int | None = None,
) -> tuple[AnalysisRun, ClassificationOutcome, ThemeSet]:
    """Classify the entity's unprocessed reviews, saving each chunk as it finishes.

    `max_reviews` caps the run, oldest reviews first; the rest wait for a later run, and the step's
    notes say so.

    Inside a worker job, pass the job as `run`. Without one, the step gets a run of its own. With an
    `embedder`, new titles are also matched to candidates by meaning (ThemeResolver); the tokens are
    recorded as an `embed` step of the same run, so each step's tokens are one model's.
    Because chunks are committed one by one, a failed or interrupted run keeps its progress and a
    re-run picks up where it stopped. On failure the session is rolled back before the failed step
    is recorded, so objects loaded earlier (such as the entity) are expired.
    """
    if (include_processed or review_ids is not None) and not dry_run:
        raise ValueError("include_processed and review_ids are only for dry runs: they would tag reviews twice.")
    entity_id = entity.id
    themes = await load_theme_set(db, entity_id)
    system_prompt = build_system_prompt(entity, themes)
    schema = build_output_schema(themes)

    tracked = await begin_step(db, entity_id, StepKind.CLASSIFY, model, run)
    run_id = tracked.run.id
    general_id = themes.general.id

    outcome = ClassificationOutcome()
    # Title matching by meaning only where tags are saved: a dry run creates no candidates.
    resolver = ThemeResolver(db, entity_id, run_id, None if dry_run else embedder)
    try:
        await resolver.load()
        # One more than the cap, to tell whether any are left over.
        reviews = await fetch_unprocessed(
            db, entity_id, limit, seed, include_processed, review_ids,
            max_reviews=None if max_reviews is None else max_reviews + 1,
        )
        capped = max_reviews is not None and len(reviews) > max_reviews
        reviews = reviews[:max_reviews] if capped else reviews

        # Reviews with almost no text skip the model and go straight to `general`.
        model_reviews = []
        for review_id, text in reviews:
            if has_enough_text(text):
                model_reviews.append((review_id, text))
            else:
                outcome.classified.append(
                    ClassifiedReview(review_id, text, [Assignment(general_id, None)], "too little text")
                )
        if outcome.classified and not dry_run:
            await save_classifications(db, run_id, outcome.classified)

        semaphore = asyncio.Semaphore(CONCURRENCY)

        async def classify_one_chunk(chunk_reviews: list[tuple[int, str]]):
            numbered = list(enumerate(chunk_reviews, start=1))
            async with semaphore:
                results, fallbacks = await classify_chunk(
                    client, model, system_prompt, schema, themes,
                    [(number, text) for number, (_, text) in numbered], outcome.usage,
                )
            return [
                ClassifiedReview(review_id, text, results[number], fallbacks.get(number))
                for number, (review_id, text) in numbered
            ]

        chunks = [model_reviews[i : i + CHUNK_SIZE] for i in range(0, len(model_reviews), CHUNK_SIZE)]
        tasks = [asyncio.create_task(classify_one_chunk(chunk)) for chunk in chunks]
        try:
            for finished in asyncio.as_completed(tasks):
                chunk_result = await finished
                if not dry_run:
                    await resolver.prepare(
                        [a.new_title for review in chunk_result for a in review.assignments if a.theme_id is None]
                    )
                    chunk_result = [await resolve_review(review, resolver) for review in chunk_result]
                    await save_classifications(db, run_id, chunk_result)
                    await tracked.progress(db, len(outcome.classified) + len(chunk_result))
                outcome.classified.extend(chunk_result)
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
        outcome.title_matches = resolver.matches
        if not dry_run:
            theme_ids = {a.theme_id for review in outcome.classified for a in review.assignments}
            rows = await db.execute(
                select(Theme.id, Theme.name, Theme.kind).where(Theme.id.in_(theme_ids))
            )
            outcome.theme_info = {theme_id: (name, kind) for theme_id, name, kind in rows.all()}
    except Exception as error:
        await tracked.fail(
            db,
            error,
            reviews_processed=len(outcome.classified),
            input_tokens=outcome.usage.input_tokens,
            output_tokens=outcome.usage.output_tokens,
        )
        raise

    if resolver.embedding_tokens:
        title_step = await begin_step(db, entity_id, StepKind.EMBED, resolver.embedder.model, tracked.run)
        await title_step.succeed(
            db,
            input_tokens=resolver.embedding_tokens,
            outcome="saved",
            warnings=f"Names of new candidates; {len(resolver.matches)} titles matched a candidate by meaning.",
        )

    warnings = []
    if capped:
        warnings.append(f"More than {max_reviews:,} reviews were waiting: the oldest {max_reviews:,} were classified and the rest wait for the next analysis")
    if resolver.matches:
        warnings.append(f"{len(resolver.matches)} new titles matched an existing candidate by meaning")
    if resolver.embedding_failure:
        warnings.append(f"Matching titles by meaning stopped, so later titles matched by name only: {resolver.embedding_failure}")
    if outcome.fallbacks:
        counts = Counter(review.fallback for review in outcome.fallbacks)
        warnings.append("Assigned to `general` by code: " + ", ".join(f"{n} ({why})" for why, n in counts.items()))
    if not dry_run:
        # Give the candidates this run created real descriptions. A failure here is only a warning.
        from describe_themes import describe_candidates  # imported here: it imports this module

        try:
            described = await describe_candidates(db, client, entity_id)
            outcome.usage.input_tokens += described.input_tokens
            outcome.usage.output_tokens += described.output_tokens
            if described.missing:
                warnings.append(f"{described.missing} candidates still have a placeholder description")
        except Exception as error:
            await db.rollback()
            await db.refresh(tracked.run)
            await db.refresh(tracked.step)
            warnings.append(f"Candidate descriptions failed: {error}")
    await tracked.succeed(
        db,
        reviews_processed=len(outcome.classified),
        input_tokens=outcome.usage.input_tokens,
        output_tokens=outcome.usage.output_tokens,
        outcome="dry run" if dry_run else "saved",
        warnings="; ".join(warnings) or None,  # notes on a step that worked; a succeeded step has no error
    )
    return tracked.run, outcome, themes


def build_report(
    entity: Entity, run: AnalysisRun, outcome: ClassificationOutcome, themes: ThemeSet
) -> dict[str, Any]:
    """Counts per theme and sentiment plus example reviews, for checking the tags by hand.

    Tags that name a new candidate (a dry run, which creates nothing) are reported by title.
    """
    names: dict[int, str] = {}
    kinds: dict[int, str] = {}
    for theme in themes.all_themes:
        names[theme.id] = theme.name
        kinds[theme.id] = theme.kind.value
    for theme_id, (name, kind) in outcome.theme_info.items():
        names.setdefault(theme_id, name)
        kinds.setdefault(theme_id, kind.value)

    def label(assignment: Assignment) -> str:
        return names.get(assignment.theme_id, f"theme {assignment.theme_id}") if assignment.theme_id else f"(new) {assignment.new_title}"

    total = len(outcome.classified) or 1
    theme_counts: Counter[str] = Counter()
    sentiment_counts: dict[str, Counter] = {}
    for review in outcome.classified:
        for assignment in review.assignments:
            theme_counts[label(assignment)] += 1
            sentiment = assignment.sentiment.value if assignment.sentiment else None
            sentiment_counts.setdefault(label(assignment), Counter())[sentiment] += 1
    tag_count = sum(theme_counts.values())
    kind_by_label = {names[theme_id]: kind for theme_id, kind in kinds.items()}

    theme_rows = [
        {
            "name": name,
            "kind": kind_by_label.get(name, "candidate"),
            "reviews": count,
            "share_percent": round(100 * count / total, 1),
            "sentiment": dict(sentiment_counts[name]),
        }
        for name, count in theme_counts.most_common()
    ]
    return {
        "entity": {"id": entity.id, "name": entity.name},
        "run_id": run.id,
        "model": run.model,
        "prompt_version": PROMPT_VERSION,
        "reviews": len(outcome.classified),
        "tags_per_review": round(tag_count / total, 2),
        "fallbacks": len(outcome.fallbacks),
        "input_tokens": run.input_tokens,
        "output_tokens": run.output_tokens,
        "candidates_shown": [theme.name for theme in themes.candidates],
        "title_matches": [
            {"title": match.title, "candidate": match.theme_name, "similarity": round(match.similarity, 3)}
            for match in outcome.title_matches
        ],
        "themes": theme_rows[:80],
        "examples": [
            {
                "review_id": review.review_id,
                "text": review.text[:300],
                "tags": [
                    {"theme": label(a), "sentiment": a.sentiment.value if a.sentiment else None}
                    for a in review.assignments
                ],
                "fallback": review.fallback,
            }
            for review in outcome.classified[:200]
        ],
    }


def print_report(report: dict[str, Any]) -> None:
    print(
        f"\nRun {report['run_id']} ({report['model']}): {report['reviews']} reviews, "
        f"{report['tags_per_review']} tags per review, {report['fallbacks']} fallbacks, "
        f"{report['input_tokens']} input / {report['output_tokens']} output tokens, "
        f"{len(report['candidates_shown'])} candidates shown to the classifier\n"
    )
    for theme in report["themes"][:30]:
        sentiments = ", ".join(f"{name}: {count}" for name, count in theme["sentiment"].items())
        print(f"{theme['share_percent']:5}%  {theme['reviews']:5}  {theme['name']}  [{sentiments}]")
    if len(report["themes"]) > 30:
        print(f"... and {len(report['themes']) - 30} more in the report")


async def main(
    entity_id: int,
    model: str,
    limit: int | None,
    seed: str,
    dry_run: bool,
    include_processed: bool,
    review_ids: list[int] | None = None,
) -> None:
    client = AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value())
    async with async_session_maker() as db:
        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise SystemExit(f"No entity with id {entity_id}")
        run, outcome, themes = await run_classification(
            db, client, entity, model=model, limit=limit, seed=seed, dry_run=dry_run,
            include_processed=include_processed, review_ids=review_ids, embedder=configured_embedder(),
        )
        if review_ids is not None and len(outcome.classified) < len(set(review_ids)):
            print(f"Note: {len(set(review_ids)) - len(outcome.classified)} listed IDs are not this entity's reviews.")
        report = build_report(entity, run, outcome, themes)
    print_report(report)

    OUTPUT_DIR.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = OUTPUT_DIR / f"entity{entity_id}_{timestamp}_run{run.id}.json"
    output_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved report to {output_path}")
    await engine.dispose()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Classify an entity's unprocessed reviews.")
    parser.add_argument("entity_id", type=int)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--limit", type=int, help="classify only a reproducible sample of this size")
    parser.add_argument("--seed", default="0", help="changes which sample --limit takes")
    parser.add_argument("--dry-run", action="store_true", help="don't save tags or create candidates")
    parser.add_argument(
        "--include-processed", action="store_true", help="with --dry-run, also take already tagged reviews"
    )
    parser.add_argument(
        "--review-ids", type=Path, help="a file of review IDs, one per line: classify exactly those, as a dry run"
    )
    args = parser.parse_args()
    if args.include_processed and not args.dry_run:
        parser.error("--include-processed needs --dry-run.")
    review_ids = None
    if args.review_ids:
        if args.limit:
            parser.error("--review-ids and --limit can't be combined.")
        # One ID per line; anything after a # is a comment.
        lines = [line.split("#")[0].strip() for line in args.review_ids.read_text(encoding="utf-8").splitlines()]
        review_ids = [int(line) for line in lines if line]
    asyncio.run(main(
        args.entity_id, args.model, args.limit, args.seed,
        args.dry_run or review_ids is not None, args.include_processed, review_ids,
    ))
