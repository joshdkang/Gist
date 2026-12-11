"""Choosing the reviews a classification run takes, over the data seeded in conftest.py."""
from classify_reviews import fetch_unprocessed


async def test_review_ids_take_exactly_those_reviews_tagged_or_not(db, seeded):
    chosen = [seeded.review_ids[5], seeded.review_ids[2], seeded.review_ids[30]]
    reviews = await fetch_unprocessed(db, seeded.entity_id, None, "0", review_ids=chosen)
    # Every seeded review is already tagged, and the listed ones come back anyway, in ID order.
    assert [review_id for review_id, _ in reviews] == sorted(chosen)
    assert await fetch_unprocessed(db, seeded.entity_id, None, "0") == []


async def test_review_ids_of_another_entity_are_left_out(db, seeded, call):
    other = (await call("POST", "/entities", json={"name": "Other"})).json()
    reviews = await fetch_unprocessed(db, other["id"], None, "0", review_ids=seeded.review_ids[:3])
    assert reviews == []


# --- one theme assigned twice in a review ------------------------------------------------------

from classify_reviews import (  # noqa: E402
    Assignment,
    ClassifiedReview,
    ThemeAssignment,
    ThemeSet,
    clean_assignments,
    resolve_review,
)
from models import Sentiment, Theme  # noqa: E402


def theme_set() -> ThemeSet:
    return ThemeSet(established=[Theme(id=1), Theme(id=2)], candidates=[], general=Theme(id=9))


def test_a_theme_given_twice_keeps_both_sentiments_as_mixed():
    cleaned = clean_assignments([
        ThemeAssignment(theme_id=1, new_theme_title=None, sentiment=Sentiment.POSITIVE),
        ThemeAssignment(theme_id=2, new_theme_title=None, sentiment=Sentiment.NEUTRAL),
        ThemeAssignment(theme_id=1, new_theme_title=None, sentiment=Sentiment.NEGATIVE),
        ThemeAssignment(theme_id=None, new_theme_title="Pork belly", sentiment=Sentiment.NEUTRAL),
        ThemeAssignment(theme_id=None, new_theme_title="pork  bellies", sentiment=Sentiment.POSITIVE),
    ], theme_set())
    assert cleaned == [
        Assignment(1, Sentiment.MIXED),
        Assignment(2, Sentiment.NEUTRAL),
        Assignment(None, Sentiment.POSITIVE, "Pork belly"),  # neutral gives way; the first title kept
    ]


class NamedResolver:
    """Resolves titles from a fixed table, as ThemeResolver would by name or meaning."""

    def __init__(self, ids: dict[str, int]):
        self.ids = ids

    async def resolve(self, title: str) -> int:
        return self.ids[title]


async def test_titles_resolving_to_one_theme_combine_their_sentiments():
    review = ClassifiedReview(1, "text", [
        Assignment(1, Sentiment.POSITIVE),
        Assignment(None, Sentiment.NEGATIVE, "Pork belly saltiness"),  # matches theme 1 by meaning
        Assignment(None, Sentiment.POSITIVE, "Patio"),
        Assignment(None, Sentiment.POSITIVE, "Outdoor seating"),  # the same candidate as Patio
    ])
    resolved = await resolve_review(
        review, NamedResolver({"Pork belly saltiness": 1, "Patio": 40, "Outdoor seating": 40})
    )
    assert resolved.assignments == [Assignment(1, Sentiment.MIXED), Assignment(40, Sentiment.POSITIVE)]
