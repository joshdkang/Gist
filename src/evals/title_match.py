"""Calibrate matching a new candidate title to an existing candidate by meaning, against Sonnet's merges.

    python evals/title_match.py [ENTITY_ID ...] [--show N]

Consolidation asked Sonnet to group overlapping candidates, and its merges (`merged_into_id`) are
the answer here: two candidates are the same point when Sonnet put them in one group. Only the
candidates that existed at an entity's last applied consolidation count, since Sonnet never saw the
later ones.

The resolver (classify_reviews.ThemeResolver) will reuse the nearest existing candidate when its
name's similarity to the new title is at least a cutoff, so each candidate is treated as if it were
new: its nearest other candidate by name is found, and a match is right when the two are in one of
Sonnet's groups. For each cutoff:

- precision: of the candidates that would match, the share matched to their own group;
- recall: of the candidates Sonnet grouped with another, the share matched within their group.

Sonnet's groups are incomplete where an entity had many candidates (Cochon's consolidation grouped
about 1,500 in one prompt and left "Pig head" and "Pig's head" apart), so precision against them is
a lower bound, and the matches outside its groups need reading by hand (--show).

A wrong match is the costly error: it folds a distinct point into another for good (at creation, not
as a reversible merge), while a missed one is left for consolidation to merge as it does now. So the
cutoff is chosen for precision.
"""
import argparse
import asyncio
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from database import async_session_maker, engine  # noqa: E402
from embeddings import configured_embedder  # noqa: E402
from models import AnalysisRun, RunStep, StepKind, Theme, ThemeEmbedding, ThemeKind  # noqa: E402

DEFAULT_ENTITIES = [11, 115, 156, 157, 158, 1591]
CUTOFFS = [round(0.80 + 0.01 * step, 2) for step in range(20)]  # 0.80 to 0.99


@dataclass
class Pair:
    entity_id: int
    name: str
    nearest: str
    similarity: float
    same_group: bool
    grouped: bool  # Sonnet grouped this candidate with at least one other


async def pairs_for(entity_id: int, model: str) -> list[Pair]:
    async with async_session_maker() as db:
        last_consolidation = await db.scalar(
            select(func.max(RunStep.run_id))
            .join(AnalysisRun, AnalysisRun.id == RunStep.run_id)
            .where(AnalysisRun.entity_id == entity_id, RunStep.kind == StepKind.CONSOLIDATE, RunStep.outcome == "applied")
        )
        if last_consolidation is None:
            return []
        rows = (
            await db.execute(
                select(Theme.id, Theme.name, Theme.merged_into_id, ThemeEmbedding.embedding)
                .join(ThemeEmbedding, ThemeEmbedding.theme_id == Theme.id)
                .where(
                    Theme.entity_id == entity_id,
                    Theme.kind == ThemeKind.CANDIDATE,
                    ThemeEmbedding.model == model,
                    Theme.discovered_in_run_id <= last_consolidation,  # a worker job classifies and consolidates in one run
                )
            )
        ).all()
    if len(rows) < 2:
        return []
    group = {theme_id: merged_into or theme_id for theme_id, _, merged_into, _ in rows}
    sizes = defaultdict(int)
    for root in group.values():
        sizes[root] += 1
    matrix = np.array([np.asarray(vector, dtype=np.float32) for *_, vector in rows])
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
    similarity = matrix @ matrix.T
    np.fill_diagonal(similarity, -1.0)
    pairs = []
    for position, (theme_id, name, _, _) in enumerate(rows):
        nearest = int(similarity[position].argmax())
        nearest_id = rows[nearest][0]
        pairs.append(Pair(
            entity_id, name, rows[nearest][1], float(similarity[position, nearest]),
            group[theme_id] == group[nearest_id], sizes[group[theme_id]] > 1,
        ))
    return pairs


def scores(pairs: list[Pair], cutoff: float) -> tuple[int, float, float]:
    matched = [pair for pair in pairs if pair.similarity >= cutoff]
    right = sum(pair.same_group for pair in matched)
    grouped = sum(pair.grouped for pair in pairs)
    precision = right / len(matched) if matched else 1.0
    recall = right / grouped if grouped else 0.0
    return len(matched), precision, recall


async def main(entity_ids: list[int], show: int) -> None:
    embedder = configured_embedder()
    if embedder is None:
        raise SystemExit("Set VOYAGE_API_KEY in .env first.")
    try:
        by_entity = {entity_id: await pairs_for(entity_id, embedder.model) for entity_id in entity_ids}
    finally:
        await engine.dispose()
    every = [pair for pairs in by_entity.values() for pair in pairs]
    if not every:
        raise SystemExit("No embedded candidates: run embed_reviews.py on these entities first.")
    print("candidates Sonnet saw, and how many it grouped with another: " + ", ".join(
        f"{entity_id} {len(pairs)}/{sum(pair.grouped for pair in pairs)}" for entity_id, pairs in by_entity.items()))
    print(f"\n{'cutoff':>7}{'matched':>9}{'precision':>11}{'recall':>8}   precision by entity")
    for cutoff in CUTOFFS:
        matched, precision, recall = scores(every, cutoff)
        per_entity = "  ".join(
            f"{entity_id}:{scores(pairs, cutoff)[1]:.0%}" for entity_id, pairs in by_entity.items() if pairs)
        print(f"{cutoff:>7}{matched:>9}{precision:>11.0%}{recall:>8.0%}   {per_entity}")
    if show:
        for label, chosen in (("Matched outside Sonnet's group", [p for p in every if not p.same_group]),
                              ("Matched inside it", [p for p in every if p.same_group])):
            print(f"\n{label}, most similar first:")
            for pair in sorted(chosen, key=lambda pair: -pair.similarity)[:show]:
                print(f"  {pair.similarity:.3f}  {pair.name}  ->  {pair.nearest}   ({pair.entity_id})")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Calibrate candidate title matching against Sonnet's merges.")
    parser.add_argument("entity_ids", type=int, nargs="*", default=DEFAULT_ENTITIES)
    parser.add_argument("--show", type=int, default=0, help="list the N closest matches inside and outside Sonnet's groups")
    args = parser.parse_args()
    asyncio.run(main(args.entity_ids, args.show))
