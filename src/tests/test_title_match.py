"""Matching a new candidate title to an existing candidate by meaning (classify_reviews.ThemeResolver).

The fake embedder's vectors are a text's words, so "Parking spaces" and "Parking" have a similarity of
about 0.71 (one shared word of two): the tests lower the cutoff to that where they want a match.
"""
from sqlalchemy import func, select, update

import classify_reviews
from classify_reviews import ThemeResolver
from embeddings import EmbeddingError, embed_missing_theme_names
from models import AnalysisRun, RunStatus, RunType, Theme, ThemeEmbedding, ThemeKind


async def resolver_for(db, seeded, embedder) -> ThemeResolver:
    await embed_missing_theme_names(db, embedder, seeded.entity_id)
    run = AnalysisRun(entity_id=seeded.entity_id, type=RunType.CLASSIFY, status=RunStatus.RUNNING)
    db.add(run)
    await db.flush()
    resolver = ThemeResolver(db, seeded.entity_id, run.id, embedder)
    await resolver.load()
    return resolver


async def resolve(resolver: ThemeResolver, *titles: str) -> list[int]:
    await resolver.prepare(list(titles))
    return [await resolver.resolve(title) for title in titles]


async def test_a_title_close_to_a_candidate_reuses_it(db, seeded, fake_embedder, monkeypatch):
    monkeypatch.setattr(classify_reviews, "TITLE_MATCH_CUTOFF", 0.7)
    resolver = await resolver_for(db, seeded, fake_embedder)
    # Close to Parking itself, and close to Valet, which merged into Parking: both reuse Parking.
    assert await resolve(resolver, "Parking spaces", "Valet stand") == [seeded.parking.id, seeded.parking.id]
    assert [(match.title, match.theme_name) for match in resolver.matches] == [
        ("Parking spaces", "Parking"), ("Valet stand", "Parking")]
    assert resolver.embedding_tokens == 2   # the fake counts one per text, both in one request


async def test_below_the_cutoff_a_new_candidate_is_made_and_kept_for_later_titles(db, seeded, fake_embedder):
    resolver = await resolver_for(db, seeded, fake_embedder)
    [created] = await resolve(resolver, "Parking spaces")   # 0.71 against Parking: under the real cutoff
    assert created not in {seeded.parking.id, seeded.rare.id} and not resolver.matches
    stored = await db.scalar(select(ThemeEmbedding).where(ThemeEmbedding.theme_id == created))
    assert stored is not None and stored.model == fake_embedder.model
    # The same words in another order: a different name, the same meaning, so the new candidate.
    assert await resolve(resolver, "Spaces parking") == [created]


async def test_established_themes_and_promoted_groups_are_never_matched(db, seeded, fake_embedder, monkeypatch):
    monkeypatch.setattr(classify_reviews, "TITLE_MATCH_CUTOFF", 0.7)
    await db.execute(update(Theme).where(Theme.id == seeded.parking.id).values(kind=ThemeKind.ESTABLISHED))
    await db.commit()
    resolver = await resolver_for(db, seeded, fake_embedder)
    service_staff, valet_stand = await resolve(resolver, "Service staff", "Valet stand")
    # Service is established, and Valet's group was promoted: the classifier chose neither.
    assert service_staff != seeded.service.id and valet_stand != seeded.parking.id
    assert not resolver.matches
    new = await db.scalar(
        select(func.count()).select_from(Theme).where(Theme.id.in_([service_staff, valet_stand]), Theme.kind == ThemeKind.CANDIDATE)
    )
    assert new == 2


async def test_without_an_embedder_only_names_match(db, seeded):
    run = AnalysisRun(entity_id=seeded.entity_id, type=RunType.CLASSIFY, status=RunStatus.RUNNING)
    db.add(run)
    await db.flush()
    resolver = ThemeResolver(db, seeded.entity_id, run.id)
    await resolver.load()
    await resolver.prepare(["parkings", "Parking spaces"])   # nothing to embed with
    assert await resolver.resolve("parkings") == seeded.parking.id   # the normalized name
    assert await resolver.resolve("Parking spaces") != seeded.parking.id
    assert not resolver.title_vectors and resolver.embedding_tokens == 0


class UnreachableEmbedder:
    """Voyage down, or refusing the key: every request fails."""
    model = "fake-embedder"

    def __init__(self):
        self.requests = 0

    async def embed_documents(self, texts):
        self.requests += 1
        raise EmbeddingError("Voyage returned 401: invalid key")


async def test_when_voyage_fails_titles_match_by_name_and_classification_goes_on(db, seeded, fake_embedder):
    await embed_missing_theme_names(db, fake_embedder, seeded.entity_id)   # stored earlier, while it worked
    run = AnalysisRun(entity_id=seeded.entity_id, type=RunType.CLASSIFY, status=RunStatus.RUNNING)
    db.add(run)
    await db.flush()
    embedder = UnreachableEmbedder()
    resolver = ThemeResolver(db, seeded.entity_id, run.id, embedder)
    await resolver.load()

    # No exception: the failure is recorded and the titles are resolved by name.
    assert await resolve(resolver, "parkings") == [seeded.parking.id]
    [created] = await resolve(resolver, "Parking spaces")
    assert created != seeded.parking.id
    assert resolver.embedding_failure == "Voyage returned 401: invalid key"
    await resolve(resolver, "Valet area")   # a later chunk's title
    assert embedder.requests == 1   # not tried again for the rest of the run
    assert not resolver.title_vectors and resolver.embedding_tokens == 0
    # The new candidate has no stored vector, so the next run's embed step will embed its name.
    assert await db.scalar(select(ThemeEmbedding).where(ThemeEmbedding.theme_id == created)) is None
