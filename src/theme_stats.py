"""Read-side statistics over tagged reviews: how many reviews raise each theme, and how they feel.

A theme's numbers include every candidate merged into it (themes.merged_into_id), counted once per
review. When a review carries several tags that map to the same theme, its sentiment for that theme
is combined: see combine_sentiments. Items within a theme (extract_items.py) are counted the same
way: an item's numbers include every name grouping merged into it, once per review, with the review's
sentiments about those names combined.
"""
from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, case, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from models import ItemExtraction, Review, ReviewItem, ReviewTheme, Sentiment, Theme, ThemeItem


def combine_sentiments(sentiments: Iterable[Sentiment | None]) -> Sentiment | None:
    """One sentiment for several tags of the same review under one theme.

    Positive together with negative, or any mixed, is mixed. Neutral (mentioned without a clear
    feeling) gives way to positive or negative. Missing sentiments (code fallbacks) are ignored.
    """
    present = {sentiment for sentiment in sentiments if sentiment is not None}
    if Sentiment.MIXED in present or {Sentiment.POSITIVE, Sentiment.NEGATIVE} <= present:
        return Sentiment.MIXED
    for sentiment in (Sentiment.POSITIVE, Sentiment.NEGATIVE, Sentiment.NEUTRAL):
        if sentiment in present:
            return sentiment
    return None


def per_review_theme_sentiment(entity_id: int, theme_id: int | None = None):
    """A subquery with one row per (review, theme) and the review's combined sentiment for that
    theme (merged candidates counted under the theme they merged into). This is combine_sentiments
    computed in SQL. Restricted to one theme when theme_id is given."""
    root_id = func.coalesce(Theme.merged_into_id, Theme.id)

    def has(sentiment: Sentiment):
        return sentiment_flag(ReviewTheme.sentiment, sentiment)

    query = (
        select(
            ReviewTheme.review_id.label("review_id"),
            root_id.label("theme_id"),
            has(Sentiment.POSITIVE).label("positive"),
            has(Sentiment.NEGATIVE).label("negative"),
            has(Sentiment.MIXED).label("mixed"),
            has(Sentiment.NEUTRAL).label("neutral"),
        )
        .join(Theme, Theme.id == ReviewTheme.theme_id)
        .where(Theme.entity_id == entity_id)
        .group_by(ReviewTheme.review_id, root_id)
    )
    if theme_id is not None:
        query = query.where(root_id == theme_id)
    per_review = query.subquery()
    return per_review, combined_sentiment(per_review)


def sentiment_flag(column, sentiment: Sentiment):
    """Whether any of a group's rows has this sentiment (an aggregate)."""
    return func.coalesce(func.bool_or(column == sentiment), False)


def combined_sentiment(per_review):
    """combine_sentiments in SQL, over a subquery with positive, negative, mixed and neutral flags."""
    return case(
        (per_review.c.mixed | (per_review.c.positive & per_review.c.negative), Sentiment.MIXED.value),
        (per_review.c.positive, Sentiment.POSITIVE.value),
        (per_review.c.negative, Sentiment.NEGATIVE.value),
        (per_review.c.neutral, Sentiment.NEUTRAL.value),
        else_=None,
    ).label("sentiment")


def item_theme_root():
    """An item's theme (aliased), followed to its root: a candidate merged after its items were
    extracted counts under the theme it merged into."""
    item_theme = aliased(Theme)
    return item_theme, func.coalesce(item_theme.merged_into_id, item_theme.id)


def per_review_item_sentiment(theme_id: int, match: ColumnElement[bool] | None = None):
    """A subquery with one row per (review, item) under a theme, the item being the root of the
    names grouping merged, with the review's combined sentiment about it, and whether the item only
    names the theme itself; only reviews matching `match` (a condition on Review) when given."""
    item_theme, theme_root = item_theme_root()
    root = aliased(ThemeItem)
    root_id = func.coalesce(ThemeItem.merged_into_id, ThemeItem.id)

    def has(sentiment: Sentiment):
        return sentiment_flag(ReviewItem.sentiment, sentiment)

    query = (
        select(
            ReviewItem.review_id.label("review_id"),
            root.id.label("item_id"),
            root.name.label("name"),
            root.restates_theme.label("restates_theme"),
            has(Sentiment.POSITIVE).label("positive"),
            has(Sentiment.NEGATIVE).label("negative"),
            has(Sentiment.MIXED).label("mixed"),
            has(Sentiment.NEUTRAL).label("neutral"),
        )
        .join(ThemeItem, ThemeItem.id == ReviewItem.item_id)
        .join(root, root.id == root_id)
        .join(item_theme, item_theme.id == ThemeItem.theme_id)
        .where(theme_root == theme_id)
        .group_by(ReviewItem.review_id, root.id, root.name, root.restates_theme)
    )
    if match is not None:
        query = query.join(Review, Review.id == ReviewItem.review_id).where(match)
    per_review = query.subquery()
    return per_review, combined_sentiment(per_review)


def _to_counter(rows) -> Counter[Sentiment | None]:
    counter: Counter[Sentiment | None] = Counter()
    for sentiment, count in rows:
        counter[Sentiment(sentiment) if sentiment else None] += count
    return counter


async def theme_sentiment_counts(
    db: AsyncSession,
    entity_id: int,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict[int, Counter[Sentiment | None]]:
    """For each theme: the number of reviews by combined sentiment. With since or until, only
    reviews dated in that range count (undated reviews are left out)."""
    per_review, combined = per_review_theme_sentiment(entity_id)
    query = select(per_review.c.theme_id, combined, func.count()).group_by(per_review.c.theme_id, combined)
    if since is not None or until is not None:
        query = query.join(Review, Review.id == per_review.c.review_id)
        if since is not None:
            query = query.where(Review.review_date >= since)
        if until is not None:
            query = query.where(Review.review_date <= until)
    counts: dict[int, Counter[Sentiment | None]] = {}
    for theme_id, sentiment, count in (await db.execute(query)).all():
        counts.setdefault(theme_id, Counter())[Sentiment(sentiment) if sentiment else None] += count
    return counts


async def theme_sentiment_counts_by(
    db: AsyncSession, entity_id: int, windows: dict[str, ColumnElement[bool] | None]
) -> dict[str, dict[int, Counter[Sentiment | None]]]:
    """theme_sentiment_counts for several sets of reviews in one query, each named in `windows` by
    a condition on Review (None for every review).

    The theme list needs the total, a recent window and a filter (such as a rating) together, and
    every query is a round trip to the database, so each set is a COUNT ... FILTER beside the others.
    """
    per_review, combined = per_review_theme_sentiment(entity_id)
    names = list(windows)
    columns = [func.count() if windows[name] is None else func.count().filter(windows[name]) for name in names]
    rows = await db.execute(
        select(per_review.c.theme_id, combined, *columns)
        .select_from(per_review)
        .join(Review, Review.id == per_review.c.review_id)
        .group_by(per_review.c.theme_id, combined)
    )
    counts: dict[str, dict[int, Counter[Sentiment | None]]] = {name: {} for name in names}
    for theme_id, sentiment, *window_counts in rows.all():
        key = Sentiment(sentiment) if sentiment else None
        for name, count in zip(names, window_counts):
            if count:
                counts[name].setdefault(theme_id, Counter())[key] += count
    return counts


async def theme_trend(
    db: AsyncSession,
    entity_id: int,
    theme_id: int,
    interval: str,
    match: ColumnElement[bool] | None = None,
) -> list[tuple[datetime, Counter[Sentiment | None]]]:
    """Reviews per period (a date_trunc unit such as month) by combined sentiment for one theme,
    oldest first, only those matching `match` (a condition on Review) when given. Undated reviews
    are left out. Periods with no reviews are not returned."""
    per_review, combined = per_review_theme_sentiment(entity_id, theme_id)
    period = func.date_trunc(interval, Review.review_date).label("period")
    query = (
        select(period, combined, func.count())
        .select_from(per_review)
        .join(Review, Review.id == per_review.c.review_id)
        .where(Review.review_date.is_not(None))
        .group_by(period, combined)
        .order_by(period)
    )
    rows = await db.execute(query.where(match) if match is not None else query)
    trend: dict[datetime, list[tuple[str | None, int]]] = {}
    for start, sentiment, count in rows.all():
        trend.setdefault(start, []).append((sentiment, count))
    return [(start, _to_counter(items)) for start, items in trend.items()]


async def period_review_counts(
    db: AsyncSession, entity_id: int, interval: str, match: ColumnElement[bool] | None = None
) -> list[tuple[datetime, int]]:
    """Classified reviews per period (a date_trunc unit), oldest first: the denominator for a
    theme's share of a period. Only reviews matching `match` (a condition on Review) when given.
    Undated reviews are left out, and so are periods with none."""
    period = func.date_trunc(interval, Review.review_date).label("period")
    query = (
        select(period, func.count(func.distinct(ReviewTheme.review_id)))
        .select_from(ReviewTheme)
        .join(Theme, Theme.id == ReviewTheme.theme_id)
        .join(Review, Review.id == ReviewTheme.review_id)
        .where(Theme.entity_id == entity_id, Review.review_date.is_not(None))
        .group_by(period)
        .order_by(period)
    )
    rows = await db.execute(query.where(match) if match is not None else query)
    return [(start, count) for start, count in rows.all()]


# Months in each date_trunc unit that shift_period moves by month.
MONTHS_PER_PERIOD = {"month": 1, "quarter": 3, "year": 12}


def shift_period(start: datetime, interval: str, steps: int) -> datetime:
    """The start of the period `steps` periods from `start` (negative goes back). `start` must be a
    period start, as date_trunc gives it, so its day is the first of the month (or a Monday for weeks)."""
    if interval == "week":
        return start + timedelta(weeks=steps)
    months = start.year * 12 + start.month - 1 + steps * MONTHS_PER_PERIOD[interval]
    return start.replace(year=months // 12, month=months % 12 + 1)


def is_classified() -> ColumnElement[bool]:
    """A condition on Review: it has been analyzed (it has at least one tag). Every classified review
    has a review_themes row, so a review without one is waiting for analysis."""
    return exists().where(ReviewTheme.review_id == Review.id)


def classified_review_count_query(entity_id: int, match: ColumnElement[bool] | None = None):
    """A scalar subquery: reviews with at least one tag (and matching `match`, a condition on Review)."""
    query = (
        select(func.count(func.distinct(ReviewTheme.review_id)))
        .join(Theme, Theme.id == ReviewTheme.theme_id)
        .where(Theme.entity_id == entity_id)
    )
    if match is not None:
        query = query.join(Review, Review.id == ReviewTheme.review_id).where(match)
    return query.scalar_subquery()


async def classified_review_count(db: AsyncSession, entity_id: int) -> int:
    """Reviews with at least one tag."""
    return await db.scalar(select(classified_review_count_query(entity_id))) or 0


async def item_sentiment_counts(
    db: AsyncSession, theme_id: int, match: ColumnElement[bool] | None = None
) -> list[tuple[int, str, bool, Counter[Sentiment | None]]]:
    """Each item of a theme with its reviews by combined sentiment, under `match`: (item id, name,
    whether it only names the theme, counts), most reviews first, then by name."""
    per_review, combined = per_review_item_sentiment(theme_id, match)
    rows = await db.execute(
        select(per_review.c.item_id, per_review.c.name, per_review.c.restates_theme, combined, func.count())
        .group_by(per_review.c.item_id, per_review.c.name, per_review.c.restates_theme, combined)
    )
    items: dict[int, tuple[str, bool, Counter[Sentiment | None]]] = {}
    for item_id, name, restates, sentiment, count in rows.all():
        items.setdefault(item_id, (name, restates, Counter()))[2][Sentiment(sentiment) if sentiment else None] += count
    ranked = sorted(items.items(), key=lambda entry: (-sum(entry[1][2].values()), entry[1][0].lower()))
    return [(item_id, name, restates, counts) for item_id, (name, restates, counts) in ranked]


async def item_name_counts(
    db: AsyncSession, root_id: int, match: ColumnElement[bool] | None = None
) -> list[tuple[str, int]]:
    """The names merged into an item (its own included), each with the reviews that give it, under
    `match`, most first."""
    reviews = func.count(func.distinct(ReviewItem.review_id))
    query = (
        select(ThemeItem.name, reviews)
        .join(ReviewItem, ReviewItem.item_id == ThemeItem.id)
        .where(func.coalesce(ThemeItem.merged_into_id, ThemeItem.id) == root_id)
        .group_by(ThemeItem.name)
        .order_by(reviews.desc(), ThemeItem.name)
    )
    if match is not None:
        query = query.join(Review, Review.id == ReviewItem.review_id).where(match)
    return [(name, count) for name, count in (await db.execute(query)).all()]


async def theme_item_coverage(
    db: AsyncSession, theme_id: int, entity_id: int, match: ColumnElement[bool] | None = None
) -> tuple[int, int, int]:
    """For a theme under `match`: (reviews that raise it, of those whose items have been extracted,
    reviews that name at least one of its items), in one round trip."""
    per_review, _ = per_review_theme_sentiment(entity_id, theme_id)
    raising = select(per_review.c.review_id)
    if match is not None:
        raising = raising.join(Review, Review.id == per_review.c.review_id).where(match)
    raising = raising.subquery()
    extracted_theme, extracted_root = item_theme_root()
    extracted = (
        select(func.count(func.distinct(ItemExtraction.review_id)))
        .join(extracted_theme, extracted_theme.id == ItemExtraction.theme_id)
        .where(extracted_root == theme_id, ItemExtraction.review_id.in_(select(raising.c.review_id)))
    )
    items, _ = per_review_item_sentiment(theme_id, match)
    row = (
        await db.execute(
            select(
                select(func.count()).select_from(raising).scalar_subquery(),
                extracted.scalar_subquery(),
                select(func.count(func.distinct(items.c.review_id))).scalar_subquery(),
            )
        )
    ).one()
    return row[0], row[1], row[2]


async def item_trend(
    db: AsyncSession, theme_id: int, item_id: int, interval: str, match: ColumnElement[bool] | None = None
) -> list[tuple[datetime, Counter[Sentiment | None]]]:
    """An item's reviews per period by combined sentiment, oldest first, as theme_trend gives a
    theme's."""
    per_review, combined = per_review_item_sentiment(theme_id, match)
    period = func.date_trunc(interval, Review.review_date).label("period")
    rows = await db.execute(
        select(period, combined, func.count())
        .select_from(per_review)
        .join(Review, Review.id == per_review.c.review_id)
        .where(per_review.c.item_id == item_id, Review.review_date.is_not(None))
        .group_by(period, combined)
        .order_by(period)
    )
    trend: dict[datetime, list[tuple[str | None, int]]] = {}
    for start, sentiment, count in rows.all():
        trend.setdefault(start, []).append((sentiment, count))
    return [(start, _to_counter(items)) for start, items in trend.items()]
