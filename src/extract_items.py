"""Items within themes: for each review and each theme it raises, the items it names.

A theme is the topic (aspect-based sentiment analysis calls it the aspect category); an item is the
specific thing or part of that topic a review singles out (the aspect term): a dish, a feature, a
room, or a part such as "hostess" or "reservations". Each item gets its own sentiment, so a theme's
reviews can be broken down ("which dessert", "what about the service"). This is a separate pass after
classification (option 1b in docs/decisions.md): it reads each review with the themes it already has
and adds items under them, leaving the theme tags untouched. Established themes get items, and so do
the candidates at least 10 reviews raise (the emerging topics the pages list); a rarer candidate is a
single point, and General has no topic.

The model sees each review with its themes, and for each theme the item names already seen, to
reuse. Extraction is permissive: it keeps names close to the theme's own ("alligator bites" under a
theme about fried alligator), because whether a name only restates the theme is decided once per
theme, over all of its names, when they are grouped, not review by review (prompts that tried the
latter lost recall and still let restatements through). Code drops only the theme's exact name
(normalized) and duplicates.

Usage (from src/):
    python extract_items.py <entity_id> [--limit N] [--seed A] [--model M] [--dry-run] [--group]
    python extract_items.py <entity_id> --review-ids evals/cochon_dev_ids.txt
    python extract_items.py <entity_id> --group-only [--dry-run]
    python extract_items.py --from-report src/items/entity11_grouping_run123_....json
    python extract_items.py --undo-group RUN_ID

Without --review-ids, items are saved (theme_items, review_items) as each chunk finishes, with an
item_extractions row for every (review, theme) pair done, so an interrupted run picks up where it
stopped and a later run takes only the pairs not done yet: new reviews, and themes that have since
become established or reached the candidate threshold. --limit takes a reproducible sample of that.
--review-ids extracts exactly the listed reviews, always as a dry run (nothing saved), for scoring
against the hand-labelled sets (evals/items.py); --dry-run makes any run one. Every run writes a report
to src/items/ (git-ignored: it holds review text). --group groups each theme's item names after
extracting (group_items.py), and --group-only groups without extracting; with --dry-run they only
propose, and --from-report applies a proposal's report later without asking the model again.
"""
import argparse
import asyncio
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from anthropic import AsyncAnthropic, transform_schema
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import String, cast, func, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from classify_reviews import CANDIDATE_MIN_REVIEWS, MAX_REVIEW_CHARS, candidate_review_counts, normalize_title
from config import settings
from database import async_session_maker, engine
from models import (
    AnalysisRun,
    Entity,
    ItemExtraction,
    Review,
    ReviewItem,
    ReviewTheme,
    Sentiment,
    StepKind,
    Theme,
    ThemeItem,
    ThemeKind,
)
from tracking import begin_step

MODEL = "claude-haiku-5-5"
PROMPT_VERSION = 3  # see docs/decisions.md
CHUNK_SIZE = 20  # reviews per request
CONCURRENCY = 3  # as classification: its output-token rate stays under the organization's limit
MAX_OUTPUT_TOKENS = 16000  # includes the model's adaptive thinking
MAX_ATTEMPTS = 2
MAX_ITEM_CHARS = 60
MAX_KNOWN_ITEMS = 30  # item names shown per theme, to reuse: the most common ones
OUTPUT_DIR = Path(__file__).parent / "items"
REPORT_REVIEWS = 300  # reviews listed in a report on a saved run

SYSTEM_PROMPT_TEMPLATE = """You read customer reviews of {subject} and list the specific items each
review names under each theme it has been tagged with.

Each review comes with the themes it raises. For each of those themes, list the items the review
names within that theme's topic, each with the reviewer's sentiment about it.

An item is something specific within the theme's topic that the review singles out:
- a named thing, such as a product part, a feature, a page, a room or something on a menu
  ("charging port", "checkout page", "rooftop pool", "family suite", "lemon tart");
- or a specific part of the topic, what about it the review talks about ("check-in", "front desk",
  "delivery time", "return policy", "battery life", "attentiveness").
Name it in the review's own words, as briefly as names it, with no opinion in the name ("tart", not
"soggy tart"). Lower case, except for proper names. Two different things are two items.

List what the review names, even when a name is close to the theme's own (the names that only
restate a theme are sorted out later, over all of its reviews). These are not items:
- people's names: give the role instead ("server", "manager");
- verdicts and qualities with no thing named ("everything", "quality", "experience");
- anything outside that theme's topic: it belongs under another of the review's themes, or nowhere.
A review that names nothing within a theme gets an empty list for it.

Sentiment is the reviewer's feeling about that item only:
- positive or negative: they like or dislike it;
- mixed: they say something good and something bad about that same item;
- neutral: it is mentioned without any judgement.

When a review names an item already seen under that theme (listed below), use the listed name.

Themes:
{theme_list}"""


class ItemMention(BaseModel):
    name: str = Field(description="The item, in the review's words, with no opinion in it")
    sentiment: Sentiment


class ThemeItems(BaseModel):
    theme_id: int = Field(description="The id of one of the review's themes")
    items: list[ItemMention] = Field(description="The items the review names under this theme; empty if none")


class ReviewItems(BaseModel):
    review_number: int = Field(description="The number shown in brackets before the review")
    themes: list[ThemeItems]


class ChunkItems(BaseModel):
    reviews: list[ReviewItems]


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class PendingReview:
    """A review with the themes (roots) it raises that get items."""
    review_id: int
    text: str
    theme_ids: list[int]


@dataclass(frozen=True)
class Item:
    name: str
    sentiment: Sentiment


@dataclass
class ExtractedReview:
    review_id: int
    text: str
    items: dict[int, list[Item]]  # theme -> items (an empty list: the review names none)
    missing: list[int] = field(default_factory=list)  # themes the model's answer left out
    failed: bool = False  # no valid answer for the review after a retry


@dataclass
class ExtractionOutcome:
    extracted: list[ExtractedReview] = field(default_factory=list)
    usage: TokenUsage = field(default_factory=TokenUsage)


async def item_themes(db: AsyncSession, entity_id: int) -> dict[int, Theme]:
    """The themes that get items, by id: the established ones (not merged), then the
    candidates at least CANDIDATE_MIN_REVIEWS reviews raise (counting those merged into them), the
    emerging topics the pages and the chat list. A rarer candidate is a single point by construction;
    one that reaches the threshold later becomes due, as a promoted one does."""
    themes = (await db.scalars(
        select(Theme).where(
            Theme.entity_id == entity_id, Theme.merged_into_id.is_(None),
            Theme.kind.in_([ThemeKind.ESTABLISHED, ThemeKind.CANDIDATE]),
        ).order_by(Theme.id)
    )).all()
    counts = await candidate_review_counts(db, entity_id)
    established = [theme for theme in themes if theme.kind == ThemeKind.ESTABLISHED]
    emerging = [
        theme for theme in themes
        if theme.kind == ThemeKind.CANDIDATE and counts.get(theme.id, 0) >= CANDIDATE_MIN_REVIEWS
    ]
    return {theme.id: theme for theme in [*established, *emerging]}


def pairs_query(entity_id: int, themes: dict[int, Theme], *columns):
    """The entity's (review, item theme) pairs, a theme followed to its root, selecting `columns`."""
    root_id = func.coalesce(Theme.merged_into_id, Theme.id)
    return (
        select(*columns)
        .select_from(Review)
        .join(ReviewTheme, ReviewTheme.review_id == Review.id)
        .join(Theme, Theme.id == ReviewTheme.theme_id)
        .where(Review.entity_id == entity_id, root_id.in_(list(themes)))
    )


def pair_done(root_id):
    """Whether the review's pair with the theme root `root_id` has an item_extractions row, through
    the root of the theme it was recorded under."""
    extracted_theme = aliased(Theme)
    return (
        select(ItemExtraction.review_id)
        .join(extracted_theme, extracted_theme.id == ItemExtraction.theme_id)
        .where(
            ItemExtraction.review_id == Review.id,
            func.coalesce(extracted_theme.merged_into_id, extracted_theme.id) == root_id,
        )
        .exists()
    )


async def has_pending(db: AsyncSession, entity_id: int) -> bool:
    """Whether any of the entity's (review, item theme) pairs is not done, without loading them."""
    themes = await item_themes(db, entity_id)
    if not themes:
        return False
    root_id = func.coalesce(Theme.merged_into_id, Theme.id)
    pending = pairs_query(entity_id, themes, Review.id).where(~pair_done(root_id)).exists()
    return bool(await db.scalar(select(pending)))


async def fetch_pending(
    db: AsyncSession,
    entity_id: int,
    themes: dict[int, Theme],
    limit: int | None = None,
    seed: str = "0",
    review_ids: list[int] | None = None,
) -> list[PendingReview]:
    """The entity's reviews with the item themes each raises (through merges), in ID order: exactly
    the listed ones with review_ids (done or not, for a dry run); otherwise the pairs not done yet,
    optionally in a reproducible sample of `limit` reviews. Reviews left with no theme are left out.

    A pair is done when an item_extractions row for that review has a theme whose root is the same:
    a candidate merged into another after its items were extracted still counts for the root, so
    its reviews aren't extracted twice."""
    root_id = func.coalesce(Theme.merged_into_id, Theme.id)
    query = pairs_query(entity_id, themes, Review.id, Review.text, root_id)
    if review_ids is None:
        query = query.where(~pair_done(root_id))
    if review_ids is not None:
        query = query.where(Review.id.in_(review_ids))
    elif limit:
        sample = (
            select(Review.id).where(Review.entity_id == entity_id)
            .order_by(func.md5(cast(Review.id, String) + seed)).limit(limit)
        )
        query = query.where(Review.id.in_(sample))
    by_review: dict[int, PendingReview] = {}
    for review_id, text, theme_id in (await db.execute(query.order_by(Review.id, root_id))).all():
        pending = by_review.setdefault(review_id, PendingReview(review_id, text, []))
        if theme_id not in pending.theme_ids:
            pending.theme_ids.append(theme_id)
    return list(by_review.values())


def item_theme_root():
    """An item's theme, followed to its root (a candidate merged after its items were extracted)."""
    item_theme = aliased(Theme)
    return item_theme, func.coalesce(item_theme.merged_into_id, item_theme.id)


async def known_item_names(db: AsyncSession, themes: dict[int, Theme]) -> dict[int, list[str]]:
    """Each theme's items so far (group roots), most reviews first, for the prompt to reuse."""
    item_theme, theme_root = item_theme_root()
    root_item = aliased(ThemeItem)
    rows = await db.execute(
        select(theme_root, root_item.name, func.count(func.distinct(ReviewItem.review_id)).label("reviews"))
        .select_from(ThemeItem)
        .join(item_theme, item_theme.id == ThemeItem.theme_id)
        .join(root_item, root_item.id == func.coalesce(ThemeItem.merged_into_id, ThemeItem.id))
        .join(ReviewItem, ReviewItem.item_id == ThemeItem.id)
        .where(theme_root.in_(list(themes)))
        .group_by(theme_root, root_item.id, root_item.name)
        .order_by(theme_root, func.count(func.distinct(ReviewItem.review_id)).desc(), root_item.name)
    )
    names: dict[int, list[str]] = defaultdict(list)
    for theme_id, name, _ in rows.all():
        names[theme_id].append(name)
    return dict(names)


class ItemResolver:
    """Turns an item name under a theme into a theme_items id, creating the row when no name of the
    theme's items normalizes the same (case, spacing, a plural s). Names are matched within the
    theme's root, so items saved under a candidate later merged into another are reused. Creation is
    one name at a time on the single writing session, and the unique index on (theme, lower(name))
    backs it up."""

    def __init__(self, db: AsyncSession, run_id: int):
        self.db, self.run_id = db, run_id
        self.index: dict[tuple[int, str], int] = {}

    async def load(self, themes: dict[int, Theme]) -> None:
        item_theme, theme_root = item_theme_root()
        rows = await self.db.execute(
            select(theme_root, ThemeItem.id, ThemeItem.name)
            .join(item_theme, item_theme.id == ThemeItem.theme_id)
            .where(theme_root.in_(list(themes)))
            .order_by(ThemeItem.id)
        )
        for theme_id, item_id, name in rows.all():
            self.index.setdefault((theme_id, normalize_title(name)), item_id)

    async def resolve(self, theme_id: int, name: str) -> int:
        key = (theme_id, normalize_title(name))
        if key in self.index:
            return self.index[key]
        item_id = (
            await self.db.execute(
                postgres_insert(ThemeItem)
                .values(theme_id=theme_id, name=name, created_in_run_id=self.run_id)
                .on_conflict_do_nothing()
                .returning(ThemeItem.id)
            )
        ).scalar_one_or_none()
        if item_id is None:  # the same name in another case already exists under this theme
            item_id = await self.db.scalar(
                select(ThemeItem.id).where(ThemeItem.theme_id == theme_id, func.lower(ThemeItem.name) == name.lower())
            )
        self.index[key] = item_id
        return item_id


async def save_extracted(db: AsyncSession, run_id: int, extracted: list[ExtractedReview], resolver: ItemResolver) -> None:
    """Save a chunk's items, and mark each of its (review, theme) pairs done. A review with no valid
    answer is left undone, for a later run."""
    extractions, mentions = [], []
    for review in extracted:
        if review.failed:
            continue
        for theme_id, items in review.items.items():
            extractions.append({"review_id": review.review_id, "theme_id": theme_id, "run_id": run_id})
            for item in items:
                item_id = await resolver.resolve(theme_id, item.name)
                mentions.append({
                    "review_id": review.review_id, "item_id": item_id, "sentiment": item.sentiment, "run_id": run_id,
                })
    if extractions:
        await db.execute(postgres_insert(ItemExtraction).on_conflict_do_nothing(), extractions)
    if mentions:
        await db.execute(postgres_insert(ReviewItem).on_conflict_do_nothing(), mentions)
    await db.commit()


def build_system_prompt(entity: Entity, themes: dict[int, Theme], known_items: dict[int, list[str]]) -> str:
    subject = f"{entity.name} ({entity.description})" if entity.description else entity.name
    lines = []
    for theme in themes.values():
        lines.append(f"- id {theme.id}, {theme.name}: {theme.description}")
        if known_items.get(theme.id):
            lines.append(f"  Items already seen: {', '.join(known_items[theme.id][:MAX_KNOWN_ITEMS])}")
    return SYSTEM_PROMPT_TEMPLATE.format(subject=subject, theme_list="\n".join(lines))


def build_output_schema(themes: dict[int, Theme]) -> dict[str, Any]:
    """The answer's schema, with theme ids restricted to the themes that get items."""
    schema = transform_schema(ChunkItems)
    schema["$defs"]["ThemeItems"]["properties"]["theme_id"]["enum"] = list(themes)
    return schema


def clean_items(items: list[ItemMention], theme: Theme) -> list[Item]:
    """Distinct, named items: no restatement of the theme's own name, nothing too long or empty."""
    theme_key = normalize_title(theme.name)
    seen: set[str] = set()
    cleaned = []
    for item in items:
        name = " ".join(item.name.split())
        key = normalize_title(name)
        if not name or len(name) > MAX_ITEM_CHARS or key == theme_key or key in seen:
            continue
        seen.add(key)
        cleaned.append(Item(name, item.sentiment))
    return cleaned


def review_block(number: int, review: PendingReview, themes: dict[int, Theme]) -> str:
    theme_names = "; ".join(f"id {theme_id}, {themes[theme_id].name}" for theme_id in review.theme_ids)
    return f"[{number}] {review.text[:MAX_REVIEW_CHARS]}\nThemes: {theme_names}"


async def extract_chunk(
    client: AsyncAnthropic,
    model: str,
    system_prompt: str,
    schema: dict[str, Any],
    themes: dict[int, Theme],
    chunk: list[PendingReview],
    usage: TokenUsage,
) -> list[ExtractedReview]:
    """Items for a chunk of reviews. A review missing from the answer is asked again once; after
    that it is marked failed (and, once items are saved, left for a later run)."""
    numbered = dict(enumerate(chunk, start=1))
    results: dict[int, ExtractedReview] = {}
    pending = list(numbered)
    for _ in range(MAX_ATTEMPTS):
        message = "\n\n".join(review_block(number, numbered[number], themes) for number in pending)
        response = await client.messages.create(
            model=model,
            max_tokens=MAX_OUTPUT_TOKENS,
            system=system_prompt,
            messages=[{"role": "user", "content": f"Reviews:\n\n{message}"}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        )
        usage.input_tokens += response.usage.input_tokens
        usage.output_tokens += response.usage.output_tokens
        try:
            answer = next(block.text for block in response.content if block.type == "text")
            parsed = ChunkItems.model_validate_json(answer)
        except (ValidationError, StopIteration):
            continue
        for item in parsed.reviews:
            if item.review_number not in pending:
                continue
            review = numbered[item.review_number]
            given = {entry.theme_id: entry.items for entry in item.themes if entry.theme_id in review.theme_ids}
            results[item.review_number] = ExtractedReview(
                review.review_id,
                review.text,
                {theme_id: clean_items(given.get(theme_id, []), themes[theme_id]) for theme_id in review.theme_ids},
                missing=[theme_id for theme_id in review.theme_ids if theme_id not in given],
            )
            pending.remove(item.review_number)
        if not pending:
            break
    for number in pending:
        review = numbered[number]
        results[number] = ExtractedReview(review.review_id, review.text, {}, failed=True)
    return [results[number] for number in numbered]


async def run_extraction(
    db: AsyncSession,
    client: AsyncAnthropic,
    entity: Entity,
    *,
    model: str = MODEL,
    limit: int | None = None,
    seed: str = "0",
    review_ids: list[int] | None = None,
    dry_run: bool = False,
    run: AnalysisRun | None = None,
) -> tuple[AnalysisRun, ExtractionOutcome, dict[int, Theme]]:
    """Extract items for the entity's pairs not done yet, saving each chunk as it finishes, recorded
    as an `items` step. Inside a worker job, pass the job as `run`; without one the step gets a run of
    its own. review_ids (exactly those reviews, done or not) is only for dry runs.

    Because chunks are committed one by one, a failed or interrupted run keeps its progress. On
    failure the session is rolled back before the failed step is recorded, so objects loaded earlier
    (such as the entity) are expired."""
    if review_ids is not None and not dry_run:
        raise ValueError("review_ids is only for dry runs: it takes pairs that may already be done.")
    entity_id = entity.id
    themes = await item_themes(db, entity_id)
    if not themes:
        raise RuntimeError("This entity has no themes to extract items for.")
    system_prompt = build_system_prompt(entity, themes, await known_item_names(db, themes))
    schema = build_output_schema(themes)
    tracked = await begin_step(db, entity_id, StepKind.ITEMS, model, run)
    resolver = ItemResolver(db, tracked.run.id)
    outcome = ExtractionOutcome()
    try:
        await resolver.load(themes)
        reviews = await fetch_pending(db, entity_id, themes, limit, seed, review_ids)
        semaphore = asyncio.Semaphore(CONCURRENCY)

        async def one_chunk(chunk: list[PendingReview]) -> list[ExtractedReview]:
            async with semaphore:
                return await extract_chunk(client, model, system_prompt, schema, themes, chunk, outcome.usage)

        chunks = [reviews[start:start + CHUNK_SIZE] for start in range(0, len(reviews), CHUNK_SIZE)]
        tasks = [asyncio.create_task(one_chunk(chunk)) for chunk in chunks]
        try:
            for finished in asyncio.as_completed(tasks):
                chunk_result = await finished
                if not dry_run:
                    await save_extracted(db, tracked.run.id, chunk_result, resolver)
                outcome.extracted.extend(chunk_result)
                if not dry_run:
                    await tracked.progress(db, len(outcome.extracted))
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
    except Exception as error:
        await tracked.fail(
            db, error, reviews_processed=len(outcome.extracted),
            input_tokens=outcome.usage.input_tokens, output_tokens=outcome.usage.output_tokens,
        )
        raise
    outcome.extracted.sort(key=lambda review: review.review_id)
    failed = sum(review.failed for review in outcome.extracted)
    missing = sum(len(review.missing) for review in outcome.extracted)
    notes = [note for note in (
        f"{failed} reviews had no valid answer" if failed else "",
        f"{missing} themes left out of the answers (taken as no items)" if missing else "",
    ) if note]
    await tracked.succeed(
        db,
        reviews_processed=len(outcome.extracted),
        input_tokens=outcome.usage.input_tokens,
        output_tokens=outcome.usage.output_tokens,
        outcome="dry run" if dry_run else "saved",
        warnings="; ".join(notes) or None,
    )
    return tracked.run, outcome, themes


def build_report(
    entity: Entity, run: AnalysisRun, outcome: ExtractionOutcome, themes: dict[int, Theme], every_review: bool
) -> dict[str, Any]:
    """Counts per theme and item, and the reviews with their items (every one for a scored dry run,
    the first REPORT_REVIEWS otherwise), for checking by hand and scoring."""
    item_counts: dict[int, Counter] = defaultdict(Counter)
    pairs = pairs_with_items = mentions = 0
    for review in outcome.extracted:
        for theme_id, items in review.items.items():
            pairs += 1
            pairs_with_items += bool(items)
            mentions += len(items)
            for item in items:
                item_counts[theme_id][normalize_title(item.name)] += 1
    return {
        "entity": {"id": entity.id, "name": entity.name},
        "run_id": run.id,
        "model": run.model,
        "prompt_version": PROMPT_VERSION,
        "reviews": len(outcome.extracted),
        "review_theme_pairs": pairs,
        "pairs_with_items": pairs_with_items,
        "items_per_pair": round(mentions / pairs, 2) if pairs else 0,
        "failed_reviews": [review.review_id for review in outcome.extracted if review.failed],
        "input_tokens": run.input_tokens,
        "output_tokens": run.output_tokens,
        "themes": [
            {
                "id": theme.id, "name": theme.name, "description": theme.description,
                "top_items": item_counts[theme.id].most_common(30),
            }
            for theme in themes.values()
        ],
        "reviews_extracted": [
            {
                "review_id": review.review_id,
                "text": review.text,
                "failed": review.failed,
                "themes": {
                    themes[theme_id].name: [{"name": item.name, "sentiment": item.sentiment.value} for item in items]
                    for theme_id, items in review.items.items()
                },
            }
            for review in (outcome.extracted if every_review else outcome.extracted[:REPORT_REVIEWS])
        ],
    }


def print_report(report: dict[str, Any]) -> None:
    print(
        f"\nRun {report['run_id']} ({report['model']}, prompt v{report['prompt_version']}): {report['reviews']} reviews, "
        f"{report['review_theme_pairs']} review-theme pairs, {report['pairs_with_items']} with items, "
        f"{report['items_per_pair']} items per pair, {len(report['failed_reviews'])} failed, "
        f"{report['input_tokens']} input / {report['output_tokens']} output tokens\n"
    )
    for theme in report["themes"]:
        if theme["top_items"]:
            top = ", ".join(f"{name} ({count})" for name, count in theme["top_items"][:8])
            print(f"{theme['name']}: {top}")


def read_ids(path: Path) -> list[int]:
    """One ID per line; anything after a # is a comment."""
    lines = [line.split("#")[0].strip() for line in path.read_text(encoding="utf-8").splitlines()]
    return [int(line) for line in lines if line]


def write_report(name: str, report: dict[str, Any]) -> Path:
    OUTPUT_DIR.mkdir(exist_ok=True)
    path = OUTPUT_DIR / f"{name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


async def main(
    entity_id: int, model: str, limit: int | None, seed: str, review_ids: list[int] | None,
    dry_run: bool, group: bool, group_only: bool,
) -> None:
    from group_items import PROMPT_VERSION as GROUP_PROMPT_VERSION, grouping_report, run_grouping

    client = AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value())
    async with async_session_maker() as db:
        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise SystemExit(f"No entity with id {entity_id}")
        if not group_only:
            run, outcome, themes = await run_extraction(
                db, client, entity, model=model, limit=limit, seed=seed, review_ids=review_ids, dry_run=dry_run,
            )
            await db.refresh(entity)
            report = build_report(entity, run, outcome, themes, every_review=review_ids is not None)
            print_report(report)
            print(f"\nSaved report to {write_report(f'entity{entity_id}_run{run.id}', report)}")
        if group or group_only:
            await db.refresh(entity)
            themes = await item_themes(db, entity_id)
            run, grouped = await run_grouping(db, client, entity, list(themes), dry_run=dry_run)
            print(f"\nGrouping run {run.id}: {len(grouped.themes)} themes, {grouped.merged} names merged, "
                  f"{grouped.restating_marked} restating groups marked, {grouped.input_tokens} input / "
                  f"{grouped.output_tokens} output tokens")
            for failure in grouped.failed:
                print(f"  no grouping: {failure}")
            path = write_report(f"entity{entity_id}_grouping_run{run.id}", {
                "entity": {"id": entity_id}, "run_id": run.id, "prompt_version": GROUP_PROMPT_VERSION, "dry_run": dry_run,
                "themes": grouping_report(grouped),
            })
            print(f"Saved grouping report to {path}")
    await engine.dispose()


async def apply_grouping_report(path: Path) -> None:
    from group_items import apply_report

    report = json.loads(path.read_text(encoding="utf-8"))
    if not report.get("dry_run"):
        raise SystemExit(f"{path.name} is the report of a grouping that was already applied.")
    async with async_session_maker() as db:
        run, merged, marked, notes = await apply_report(db, report["entity"]["id"], report, path.name)
    print(f"Grouping run {run.id}: applied {path.name}, {merged} names merged, {marked} restating groups marked.")
    for note in notes:
        print(f"  {note}")
    await engine.dispose()


async def undo(run_id: int) -> None:
    from group_items import undo_grouping

    async with async_session_maker() as db:
        print(f"Cleared {await undo_grouping(db, run_id)} merges of grouping run {run_id}.")
    await engine.dispose()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="List the items an entity's reviews name under their themes.")
    parser.add_argument("entity_id", type=int, nargs="?")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--limit", type=int, help="take only the pending pairs of a reproducible sample of this many reviews")
    parser.add_argument("--seed", default="0", help="changes which sample --limit takes")
    parser.add_argument("--review-ids", type=Path, help="a file of review IDs, one per line: exactly those, as a dry run")
    parser.add_argument("--dry-run", action="store_true", help="save nothing (grouping only proposes)")
    parser.add_argument("--group", action="store_true", help="group each theme's item names after extracting")
    parser.add_argument("--group-only", action="store_true", help="group item names without extracting")
    parser.add_argument("--undo-group", type=int, metavar="RUN_ID", help="clear a grouping run's merges and marks")
    parser.add_argument("--from-report", type=Path, metavar="PATH",
                        help="apply a grouping dry run's report (src/items/*_grouping_run*.json) without asking the model again")
    args = parser.parse_args()
    if args.undo_group is not None:
        asyncio.run(undo(args.undo_group))
        raise SystemExit
    if args.from_report is not None:
        asyncio.run(apply_grouping_report(args.from_report))
        raise SystemExit
    if args.entity_id is None:
        parser.error("Give an entity id.")
    if args.review_ids and args.limit:
        parser.error("--review-ids and --limit can't be combined.")
    if args.review_ids and (args.group or args.group_only):
        parser.error("--review-ids is a dry run of extraction; grouping works on saved items.")
    asyncio.run(main(
        args.entity_id, args.model, args.limit, args.seed, read_ids(args.review_ids) if args.review_ids else None,
        args.dry_run or args.review_ids is not None, args.group, args.group_only,
    ))
