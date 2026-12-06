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
reuse. Names are cleaned in code (no restatement of the theme, no duplicates).

Usage (from src/):
    python extract_items.py <entity_id> --review-ids evals/cochon_dev_ids.txt
    python extract_items.py <entity_id> --limit 100 [--seed A] [--model M]

For now every run is a dry run: it records the run and writes a report to src/items/ for checking by
hand and for scoring against the hand-labelled sets (evals/items.py). Saving items needs the item
tables, which come next.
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
from sqlalchemy.ext.asyncio import AsyncSession

from classify_reviews import CANDIDATE_MIN_REVIEWS, MAX_REVIEW_CHARS, candidate_review_counts, normalize_title
from config import settings
from database import async_session_maker, engine
from models import AnalysisRun, Entity, Review, ReviewTheme, Sentiment, StepKind, Theme, ThemeKind
from tracking import begin_step

MODEL = "claude-haiku-5-5"
PROMPT_VERSION = 2  # see docs/decisions.md
CHUNK_SIZE = 20  # reviews per request
CONCURRENCY = 3  # as classification: its output-token rate stays under the organization's limit
MAX_OUTPUT_TOKENS = 16000  # includes the model's adaptive thinking
MAX_ATTEMPTS = 2
MAX_ITEM_CHARS = 60
MAX_KNOWN_ITEMS = 30  # item names shown per theme, to reuse: the most common ones
OUTPUT_DIR = Path(__file__).parent / "items"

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

An item must be narrower than its theme: a part of it, a variety of it, or one of the several things
it covers. Check each one before you give it. These are not items:
- the theme itself in any words: its name, a synonym, or the general word for its subject ("rooms"
  or "room" under a theme about the rooms, "delivery" or "shipping" under a theme about delivery,
  "staff" or "employees" under a theme about the staff, "app" or "design" under a theme about the
  app's design, "lag" under a theme about lag);
- when the theme is about one thing (one product, one dish, one feature), that thing in any wording,
  even with its usual description ("burger" or "the house burger" under a theme about the house
  burger, "camera" under a theme about the camera). Only a variety or part of it the review singles
  out is an item ("veggie burger", "night mode");
- people's names: give the role instead ("server", "manager");
- verdicts and qualities with no thing named ("everything", "quality", "taste", "experience");
- anything outside that theme's topic: it belongs under another of the review's themes, or nowhere.
A review that speaks of a theme only in general gets an empty list for it, and many do: an empty
list is the right answer whenever the review names nothing narrower than the theme.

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
    """The themes that get items, by id: the established ones (discovered, not merged), then the
    candidates at least CANDIDATE_MIN_REVIEWS reviews raise (counting those merged into them), the
    emerging topics the pages and the chat list. A rarer candidate is a single point by construction;
    one that reaches the threshold later becomes due, as a promoted one does."""
    themes = (await db.scalars(
        select(Theme).where(
            Theme.entity_id == entity_id, Theme.merged_into_id.is_(None),
            Theme.kind.in_([ThemeKind.DISCOVERED, ThemeKind.CANDIDATE]),
        ).order_by(Theme.id)
    )).all()
    counts = await candidate_review_counts(db, entity_id)
    established = [theme for theme in themes if theme.kind == ThemeKind.DISCOVERED]
    emerging = [
        theme for theme in themes
        if theme.kind == ThemeKind.CANDIDATE and counts.get(theme.id, 0) >= CANDIDATE_MIN_REVIEWS
    ]
    return {theme.id: theme for theme in [*established, *emerging]}


async def fetch_pending(
    db: AsyncSession,
    entity_id: int,
    themes: dict[int, Theme],
    limit: int | None = None,
    seed: str = "0",
    review_ids: list[int] | None = None,
) -> list[PendingReview]:
    """The entity's reviews with the item themes each raises (through merges), in ID order; exactly
    the listed ones with review_ids, or a reproducible sample of `limit`. Reviews that raise none of
    them are left out."""
    root_id = func.coalesce(Theme.merged_into_id, Theme.id)
    query = (
        select(Review.id, Review.text, root_id)
        .join(ReviewTheme, ReviewTheme.review_id == Review.id)
        .join(Theme, Theme.id == ReviewTheme.theme_id)
        .where(Review.entity_id == entity_id, root_id.in_(list(themes)))
    )
    if review_ids is not None:
        query = query.where(Review.id.in_(review_ids))
    elif limit:
        sample = (
            select(Review.id).where(Review.entity_id == entity_id)
            .order_by(func.md5(cast(Review.id, String) + seed)).limit(limit)
        )
        query = query.where(Review.id.in_(sample))
    by_review: dict[int, PendingReview] = {}
    for review_id, text, theme_id in (await db.execute(query.order_by(Review.id))).all():
        pending = by_review.setdefault(review_id, PendingReview(review_id, text, []))
        if theme_id not in pending.theme_ids:
            pending.theme_ids.append(theme_id)
    return list(by_review.values())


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
    run: AnalysisRun | None = None,
) -> tuple[AnalysisRun, ExtractionOutcome, dict[int, Theme]]:
    """Extract items for the entity's reviews as a dry run, recorded as an `items` step."""
    entity_id = entity.id
    themes = await item_themes(db, entity_id)
    if not themes:
        raise RuntimeError("This entity has no themes to extract items for.")
    system_prompt = build_system_prompt(entity, themes, {})
    schema = build_output_schema(themes)
    tracked = await begin_step(db, entity_id, StepKind.ITEMS, model, run)
    outcome = ExtractionOutcome()
    try:
        reviews = await fetch_pending(db, entity_id, themes, limit, seed, review_ids)
        semaphore = asyncio.Semaphore(CONCURRENCY)

        async def one_chunk(chunk: list[PendingReview]) -> list[ExtractedReview]:
            async with semaphore:
                return await extract_chunk(client, model, system_prompt, schema, themes, chunk, outcome.usage)

        chunks = [reviews[start:start + CHUNK_SIZE] for start in range(0, len(reviews), CHUNK_SIZE)]
        tasks = [asyncio.create_task(one_chunk(chunk)) for chunk in chunks]
        try:
            for finished in asyncio.as_completed(tasks):
                outcome.extracted.extend(await finished)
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
        outcome="dry run",
        warnings="; ".join(notes) or None,
    )
    return tracked.run, outcome, themes


def build_report(entity: Entity, run: AnalysisRun, outcome: ExtractionOutcome, themes: dict[int, Theme]) -> dict[str, Any]:
    """Counts per theme and item, and every review with its items, for checking by hand and scoring."""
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
            for review in outcome.extracted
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


async def main(entity_id: int, model: str, limit: int | None, seed: str, review_ids: list[int] | None) -> None:
    client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    async with async_session_maker() as db:
        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise SystemExit(f"No entity with id {entity_id}")
        run, outcome, themes = await run_extraction(
            db, client, entity, model=model, limit=limit, seed=seed, review_ids=review_ids
        )
        await db.refresh(entity)
        report = build_report(entity, run, outcome, themes)
    print_report(report)
    OUTPUT_DIR.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    output_path = OUTPUT_DIR / f"entity{entity_id}_{timestamp}_run{run.id}.json"
    output_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved report to {output_path}")
    await engine.dispose()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="List the items an entity's reviews name under their themes (dry run).")
    parser.add_argument("entity_id", type=int)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--limit", type=int, help="take a reproducible sample of this many reviews")
    parser.add_argument("--seed", default="0", help="changes which sample --limit takes")
    parser.add_argument("--review-ids", type=Path, help="a file of review IDs, one per line: exactly those")
    args = parser.parse_args()
    if args.review_ids and args.limit:
        parser.error("--review-ids and --limit can't be combined.")
    if not args.review_ids and not args.limit:
        parser.error("Give --review-ids or --limit: until the item tables exist, every run is a dry run on a sample.")
    asyncio.run(main(
        args.entity_id, args.model, args.limit, args.seed, read_ids(args.review_ids) if args.review_ids else None,
    ))
