"""A theme's most typical reviews (representative.py): on topic, varied, in proportion to its sentiments."""
from collections import Counter

import numpy as np
import pytest
from sqlalchemy import update

from embeddings import embed_missing_reviews, get_embedder
from main import app
from models import Review
from representative import interleave, most_relevant_and_varied


def test_the_next_pick_is_close_to_the_theme_and_unlike_the_picks_so_far():
    # Reviews 0 and 1 say the same thing; 2 is a little further from the theme but different.
    closeness = np.array([0.9, 0.89, 0.8], dtype=np.float32)
    similarity = np.array([[1.0, 0.99, 0.1], [0.99, 1.0, 0.1], [0.1, 0.1, 1.0]], dtype=np.float32)
    assert most_relevant_and_varied(closeness, similarity) == [0, 2, 1]


def test_the_sentiments_are_interleaved_in_proportion():
    merged = interleave({"positive": [1, 2, 3, 4, 5, 6], "negative": [7, 8, 9]}, {"positive": 20, "negative": 10})
    assert merged == [1, 7, 2, 3, 8, 4, 5, 9, 6]
    # Every prefix keeps close to two to one.
    assert Counter(review_id <= 6 for review_id in merged[:3]) == {True: 2, False: 1}
    # A sentiment that runs out leaves the rest to the others.
    assert interleave({"positive": [1], "negative": [7, 8]}, {"positive": 9, "negative": 1}) == [1, 7, 8]


@pytest.fixture
def use_embedder(fake_embedder):
    app.dependency_overrides[get_embedder] = lambda: fake_embedder
    yield fake_embedder
    app.dependency_overrides.pop(get_embedder, None)


async def on_topic(db, seeded, embedder):
    """Review 5 (Service, positive) talks about the service; the others are "Seed review N"."""
    await db.execute(update(Review).where(Review.id == seeded.review_ids[5]).values(text="The service here was slow"))
    await db.commit()
    await embed_missing_reviews(db, embedder, seeded.entity_id)


async def test_relevance_puts_the_on_topic_review_first_and_mixes_the_sentiments(call, db, seeded, use_embedder):
    await on_topic(db, seeded, use_embedder)
    path = f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews"
    # Service: 30 reviews, 20 positive and 10 negative.
    first = (await call("GET", path, params={"order": "relevance", "limit": 6})).json()
    assert first[0]["id"] == seeded.review_ids[5]
    assert Counter(review["sentiment"] for review in first) == {"positive": 4, "negative": 2}
    rest = (await call("GET", path, params={"order": "relevance", "limit": 100, "offset": 6})).json()
    ids = [review["id"] for review in first + rest]
    assert len(ids) == 30 and set(ids) == set(seeded.review_ids[:30])   # every review, once

    negative = (await call("GET", path, params={"order": "relevance", "sentiment": "negative", "limit": 100})).json()
    assert {review["sentiment"] for review in negative} == {"negative"} and len(negative) == 10


async def test_relevance_pages_past_the_pools_in_order_of_closeness(call, db, seeded, use_embedder, monkeypatch):
    import representative

    monkeypatch.setattr(representative, "POOL_PER_SENTIMENT", 3)   # pools of 3 + 3, then the rest
    await on_topic(db, seeded, use_embedder)
    path = f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews"
    pages = [(await call("GET", path, params={"order": "relevance", "limit": 4, "offset": offset})).json()
             for offset in range(0, 32, 4)]
    ids = [review["id"] for page in pages for review in page]
    assert len(ids) == 30 and len(set(ids)) == 30


async def test_relevance_falls_back_to_newest_without_embeddings(call, db, seeded, use_embedder):
    path = f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews"
    newest = (await call("GET", path, params={"limit": 10})).json()
    # Nothing embedded yet, then no embedder at all: the newest first either way.
    assert (await call("GET", path, params={"order": "relevance", "limit": 10})).json() == newest
    app.dependency_overrides[get_embedder] = lambda: None
    assert (await call("GET", path, params={"order": "relevance", "limit": 10})).json() == newest
