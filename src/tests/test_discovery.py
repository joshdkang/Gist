"""Choosing discovery's sample, over reviews uploaded through the API."""
import json

from discover_themes import fetch_sample

MAPPING = json.dumps({"text": "review", "rating": "stars"})
SCALE = json.dumps({"type": "numeric", "min": 1, "max": 5})


async def upload_ratings(call, entity_id: int, ratings: list[int]) -> None:
    lines = ["review,stars"] + [
        f'"Review {number}: the patio and the parking came up, visit {number}",{rating}'
        for number, rating in enumerate(ratings)
    ]
    response = await call(
        "POST", f"/entities/{entity_id}/imports",
        files={"file": ("reviews.csv", ("\n".join(lines) + "\n").encode(), "text/csv")},
        data={"mapping": MAPPING, "rating_scale": SCALE},
    )
    assert response.status_code == 201, response.text


async def test_a_stratified_sample_short_of_the_random_size_is_topped_up(call, db):
    entity = (await call("POST", "/entities", json={"name": "Loved app"})).json()
    # Nearly every review is five-star: 10 per level would give only 10 + 2 reviews.
    await upload_ratings(call, entity["id"], [5] * 100 + [4] * 2)

    sample = await fetch_sample(db, entity["id"], per_level=10)

    assert len(sample) == 50  # the random sample's size, per_level * 5
    assert len({review.id for review in sample}) == 50  # no review twice
    assert sum(review.rating == 4 for review in sample) == 2  # the rare rating's reviews all kept


async def test_a_full_stratified_sample_is_not_topped_up(call, db):
    entity = (await call("POST", "/entities", json={"name": "Mixed app"})).json()
    await upload_ratings(call, entity["id"], [rating for rating in range(1, 6) for _ in range(20)])

    sample = await fetch_sample(db, entity["id"], per_level=10)

    assert len(sample) == 50
    assert {rating: sum(review.rating == rating for review in sample) for rating in range(1, 6)} == {
        rating: 10 for rating in range(1, 6)
    }
