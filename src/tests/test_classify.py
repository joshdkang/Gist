"""Choosing the reviews a classification run takes, over the data seeded in conftest.py."""
from sqlalchemy import select

from classify_reviews import fetch_unprocessed


async def test_review_ids_take_exactly_those_reviews_tagged_or_not(db, seeded):
    chosen = [seeded.review_ids[5], seeded.review_ids[2], seeded.review_ids[30]]
    reviews = await fetch_unprocessed(db, seeded.entity_id, None, "0", review_ids=chosen)
    # Every seeded review is already tagged, and the listed ones come back anyway, in ID order.
    assert [review_id for review_id, _ in reviews] == sorted(chosen)
    assert await fetch_unprocessed(db, seeded.entity_id, None, "0") == []


async def test_max_reviews_takes_the_oldest_waiting(db, seeded):
    from sqlalchemy import delete
    from models import ReviewTheme
    untagged = seeded.review_ids[10:15]
    await db.execute(delete(ReviewTheme).where(ReviewTheme.review_id.in_(untagged)))
    reviews = await fetch_unprocessed(db, seeded.entity_id, None, "0", max_reviews=3)
    assert [review_id for review_id, _ in reviews] == sorted(untagged)[:3]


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


# --- the worker's cap on a run -----------------------------------------------------------------

async def test_a_capped_run_classifies_the_oldest_and_says_the_rest_wait(db, call):
    # Reviews with too little text skip the model, so no client is needed for this.
    from classify_reviews import run_classification
    from models import Entity, Import, ImportStatus, Review, RunStep, StepKind, Theme, ThemeKind

    entity_id = (await call("POST", "/entities", json={"name": "Capped"})).json()["id"]
    data_import = Import(entity_id=entity_id, filename="short.csv", source="csv", status=ImportStatus.COMPLETED)
    db.add(data_import)
    db.add(Theme(entity_id=entity_id, kind=ThemeKind.ESTABLISHED, name="Service", description="About service."))
    await db.flush()
    db.add_all(Review(entity_id=entity_id, import_id=data_import.id, content_hash=f"short-{index}", text="ok")
               for index in range(3))
    await db.commit()
    entity = await db.get(Entity, entity_id)

    run, outcome, _ = await run_classification(db, None, entity, dry_run=True, max_reviews=2)
    assert len(outcome.classified) == 2
    step = await db.scalar(select(RunStep).where(RunStep.run_id == run.id, RunStep.kind == StepKind.CLASSIFY))
    assert "the oldest 2 were classified and the rest wait" in step.notes

    run, outcome, _ = await run_classification(db, None, entity, dry_run=True, max_reviews=3)
    step = await db.scalar(select(RunStep).where(RunStep.run_id == run.id, RunStep.kind == StepKind.CLASSIFY))
    assert len(outcome.classified) == 3 and "wait for the next" not in step.notes  # exactly at the cap
