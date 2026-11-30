"""A theme's most typical reviews: on its topic, varied, and in proportion to its sentiments.

The theme's own name and description are embedded as a search, and its reviews are ranked by how
close they are to it. Not by how close they are to the centre of the theme's reviews: a review
embeds as a whole, and a review raising five themes sits near the middle of all of them, so the
centre picked generic "everything was great" reviews (one review was the most typical of both a
restaurant's service and its gumbo). The description picks reviews about the theme.

Ranked that way alone, the top reviews repeat each other and lean to one sentiment (complaints
tend to dwell on a topic, so a price theme's closest reviews were all negative). So, within each
sentiment, the closest POOL_PER_SENTIMENT reviews are reordered by maximal marginal relevance (each
next review is close to the theme and unlike the ones already picked), and the sentiments are
interleaved in proportion to the theme's own mix, so any first few reviews are a fair sample. After
the pools, reviews follow in order of closeness. See "Typical reviews" in docs/decisions.md.
"""
from collections import defaultdict
from collections.abc import Sequence

import numpy as np
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from embeddings import Embedder, EmbeddingError
from models import Review, ReviewEmbedding, Theme
from theme_stats import per_review_theme_sentiment

POOL_PER_SENTIMENT = 50
# How much a review's likeness to those already picked counts against it (maximal marginal
# relevance: score = (1 - VARIETY) * closeness to the theme - VARIETY * likeness to the closest pick).
VARIETY = 0.3


def theme_query(theme: Theme) -> str:
    """What is embedded for a theme when its typical reviews are wanted."""
    return f"{theme.name}: {theme.description}"


def most_relevant_and_varied(closeness: np.ndarray, similarity: np.ndarray) -> list[int]:
    """Positions in maximal marginal relevance order. `similarity` holds every pair's cosine
    similarity (a symmetric matrix)."""
    remaining = list(range(len(closeness)))
    order: list[int] = []
    likeness = np.full(len(closeness), -1.0, dtype=np.float32)  # to the most alike pick so far
    while remaining:
        scores = [(1 - VARIETY) * closeness[position] - VARIETY * max(likeness[position], 0.0) for position in remaining]
        best = remaining.pop(int(np.argmax(scores)))
        order.append(best)
        likeness = np.maximum(likeness, similarity[best])
    return order


def interleave(orders: dict[str, list[int]], counts: dict[str, int]) -> list[int]:
    """One list from each sentiment's ordered reviews, each prefix as close as it can be to the
    sentiments' shares in `counts` (the next review comes from the sentiment furthest behind its
    share; ties go to the larger sentiment)."""
    total = sum(counts[sentiment] for sentiment in orders) or 1
    taken = defaultdict(int)
    merged: list[int] = []
    while True:
        open_sentiments = [sentiment for sentiment in orders if taken[sentiment] < len(orders[sentiment])]
        if not open_sentiments:
            return merged
        position = len(merged) + 1
        sentiment = max(
            open_sentiments,
            key=lambda name: (counts[name] * position / total - taken[name], counts[name], name),
        )
        merged.append(orders[sentiment][taken[sentiment]])
        taken[sentiment] += 1


def filters(match: ColumnElement[bool] | None, combined, sentiment: str | None) -> list[ColumnElement[bool]]:
    """The conditions for one query: each query has its own copy of the sentiment subquery."""
    conditions = [] if match is None else [match]
    if sentiment is not None:
        conditions.append(combined == sentiment)
    return conditions


def unit(vector: Sequence[float]) -> np.ndarray:
    array = np.asarray(vector, dtype=np.float32)
    return array / np.linalg.norm(array)


async def theme_vector(embedder: Embedder | None, theme: Theme) -> np.ndarray | None:
    """The theme as a search, or None when embeddings aren't configured or Voyage can't be reached
    (the caller then falls back to another order)."""
    if embedder is None:
        return None
    try:
        return unit(await embedder.embed_query(theme_query(theme)))
    except EmbeddingError:
        return None


async def typical_review_ids(
    db: AsyncSession,
    entity_id: int,
    theme: Theme,
    model: str,
    vector: np.ndarray,
    match: ColumnElement[bool] | None = None,
    sentiment: str | None = None,
) -> list[int]:
    """The theme's most typical embedded reviews among those meeting `match` (a condition on Review)
    and, if given, with that combined sentiment for the theme: up to POOL_PER_SENTIMENT per
    sentiment, in the order described above. Empty when none is embedded."""
    per_review, combined = per_review_theme_sentiment(entity_id, theme.id)
    conditions = filters(match, combined, sentiment)
    distance = ReviewEmbedding.embedding.cosine_distance(vector.tolist())
    ranked = (
        select(
            Review.id.label("review_id"),
            func.coalesce(combined, "none").label("sentiment"),
            (1 - distance).label("closeness"),
            ReviewEmbedding.embedding.label("embedding"),
            func.row_number().over(partition_by=combined, order_by=(distance, Review.id)).label("rank"),
            func.count().over(partition_by=combined).label("reviews"),
        )
        .join(per_review, per_review.c.review_id == Review.id)
        .join(ReviewEmbedding, (ReviewEmbedding.review_id == Review.id) & (ReviewEmbedding.model == model))
        .where(*conditions)
        .subquery()
    )
    pools = select(ranked).where(ranked.c.rank <= POOL_PER_SENTIMENT).cte("pools")
    rows = (
        await db.execute(
            select(pools.c.review_id, pools.c.sentiment, pools.c.closeness, pools.c.reviews)
            .order_by(pools.c.sentiment, pools.c.rank)
        )
    ).all()
    # Each pool's pairwise similarities, computed by Postgres: the vectors themselves are slow to
    # fetch (pgvector's SQLAlchemy type reads them as text), and a pair is one number.
    first, second = pools.alias("first"), pools.alias("second")
    pairs = (
        await db.execute(
            select(first.c.review_id, second.c.review_id, 1 - first.c.embedding.cosine_distance(second.c.embedding))
            .join(second, (second.c.sentiment == first.c.sentiment) & (second.c.review_id > first.c.review_id))
        )
    ).all()
    pair_similarity = {(one, other): float(similarity) for one, other, similarity in pairs}

    by_sentiment: dict[str, list[tuple[int, float]]] = defaultdict(list)
    counts: dict[str, int] = {}
    for review_id, sentiment, closeness, reviews in rows:
        by_sentiment[sentiment].append((review_id, float(closeness)))
        counts[sentiment] = reviews
    orders = {}
    for sentiment, pool in by_sentiment.items():
        ids = [review_id for review_id, _ in pool]
        similarity = np.eye(len(ids), dtype=np.float32)
        for row, one in enumerate(ids):
            for column in range(row + 1, len(ids)):
                other = ids[column]
                value = pair_similarity.get((one, other), pair_similarity.get((other, one), 0.0))
                similarity[row, column] = similarity[column, row] = value
        closeness = np.array([closeness for _, closeness in pool], dtype=np.float32)
        orders[sentiment] = [ids[position] for position in most_relevant_and_varied(closeness, similarity)]
    return interleave(orders, counts)


async def typical_page(
    db: AsyncSession,
    entity_id: int,
    theme: Theme,
    model: str,
    vector: np.ndarray,
    match: ColumnElement[bool] | None,
    sentiment: str | None,
    limit: int,
    offset: int,
) -> list[int] | None:
    """One page of review IDs in typical order: the pools first, then every other matching review
    by closeness (reviews not embedded yet last, newest first). None when no matching review is
    embedded, so the caller can fall back to another order."""
    pools = await typical_review_ids(db, entity_id, theme, model, vector, match, sentiment)
    if not pools:
        return None
    page = pools[offset : offset + limit]
    if len(page) == limit:
        return page
    per_review, combined = per_review_theme_sentiment(entity_id, theme.id)
    conditions = filters(match, combined, sentiment)
    distance = ReviewEmbedding.embedding.cosine_distance(vector.tolist())
    rest = (
        select(Review.id)
        .join(per_review, per_review.c.review_id == Review.id)
        .outerjoin(ReviewEmbedding, (ReviewEmbedding.review_id == Review.id) & (ReviewEmbedding.model == model))
        .where(*conditions, Review.id.not_in(pools))
        .order_by(distance.nulls_last(), Review.review_date.desc().nulls_last(), Review.id.desc())
        .limit(limit - len(page))
        .offset(max(0, offset - len(pools)))
    )
    return page + list(await db.scalars(rest))
