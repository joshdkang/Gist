"""Experiment: group candidates by embedding, against Sonnet's consolidation groups.

    python evals/cluster_candidates.py [ENTITY_ID ...] [--text name|described] [--show N]

Consolidation asks Sonnet to group overlapping candidates in one prompt. This tests two ways
embeddings could take part, on the candidates Sonnet saw (as in title_match.py), with its groups as
the answer:

1. Instead of Sonnet: agglomerative clustering of the candidates with complete linkage (every pair in
   a cluster at least the cutoff, so no chaining from one item to a different one through
   intermediates). Pairwise precision and recall against Sonnet's groups, by cutoff.
2. Before Sonnet: split a long candidate list into loose clusters, each consolidated in a prompt of
   its own, so Sonnet compares related candidates in short lists. With average linkage at a low
   cutoff, it reports how many of Sonnet's same-group pairs fall inside one cluster (a pair split
   across clusters is a merge Sonnet could no longer make), the number of clusters, and the largest.

`--text name` embeds the names (stored, as for title matching); `--text described` embeds each name
with its description, here only (about 3,500 short texts). Sonnet's groups are incomplete on Cochon
(see title_match.py), so precision against them is a lower bound and --show lists disagreements to
read by hand.
"""
import argparse
import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import func, select  # noqa: E402

from database import async_session_maker, engine  # noqa: E402
from embeddings import configured_embedder  # noqa: E402
from models import AnalysisRun, RunStep, StepKind, Theme, ThemeEmbedding, ThemeKind  # noqa: E402

DEFAULT_ENTITIES = [11, 115, 156, 157, 158, 1591]
STRICT_CUTOFFS = [0.80, 0.85, 0.88, 0.90, 0.92, 0.94, 0.96]
LOOSE_CUTOFFS = [0.50, 0.55, 0.60, 0.65, 0.70, 0.75]


@dataclass
class Candidates:
    entity_id: int
    names: list[str]
    groups: list[int]  # Sonnet's group (the root) of each
    similarity: np.ndarray  # cosine similarity of every pair


async def seen_candidates(entity_id: int, embedder, text: str) -> Candidates | None:
    async with async_session_maker() as db:
        last = await db.scalar(
            select(func.max(RunStep.run_id))
            .join(AnalysisRun, AnalysisRun.id == RunStep.run_id)
            .where(AnalysisRun.entity_id == entity_id, RunStep.kind == StepKind.CONSOLIDATE, RunStep.outcome == "applied")
        )
        if last is None:
            return None
        rows = (
            await db.execute(
                select(Theme.id, Theme.name, Theme.description, Theme.merged_into_id, ThemeEmbedding.embedding)
                .join(ThemeEmbedding, ThemeEmbedding.theme_id == Theme.id)
                .where(
                    Theme.entity_id == entity_id,
                    Theme.kind == ThemeKind.CANDIDATE,
                    ThemeEmbedding.model == embedder.model,
                    Theme.discovered_in_run_id <= last,
                )
                .order_by(Theme.id)
            )
        ).all()
    if len(rows) < 2:
        return None
    if text == "described":
        vectors = (await embedder.embed_documents([f"{name}: {description}" for _, name, description, _, _ in rows])).vectors
    else:
        vectors = [vector for *_, vector in rows]
    matrix = np.array([np.asarray(vector, dtype=np.float32) for vector in vectors])
    matrix /= np.linalg.norm(matrix, axis=1, keepdims=True)
    return Candidates(
        entity_id,
        [name for _, name, _, _, _ in rows],
        [merged_into or theme_id for theme_id, _, _, merged_into, _ in rows],
        matrix @ matrix.T,
    )


def cluster(similarity: np.ndarray, cutoff: float, linkage: str) -> list[int]:
    """Agglomerative clustering: repeatedly join the two most similar clusters while their linkage
    similarity is at least `cutoff` (complete: the least similar pair; average: the mean pair).
    Returns a cluster label per item."""
    size = len(similarity)
    linked = similarity.astype(np.float64).copy()
    np.fill_diagonal(linked, -np.inf)
    members = np.ones(size)
    alive = np.ones(size, dtype=bool)
    labels = np.arange(size)
    while True:
        best = int(np.argmax(linked))
        first, second = divmod(best, size)
        if linked[first, second] < cutoff:
            break
        if linkage == "complete":
            merged = np.minimum(linked[first], linked[second])
        else:
            merged = (members[first] * linked[first] + members[second] * linked[second]) / (members[first] + members[second])
        merged[~alive] = -np.inf
        merged[first] = -np.inf
        linked[first], linked[:, first] = merged, merged
        linked[second, :] = -np.inf
        linked[:, second] = -np.inf
        alive[second] = False
        members[first] += members[second]
        labels[labels == second] = first
    return labels.tolist()


def same_pairs(labels: list[int]) -> set[tuple[int, int]]:
    by_label: dict[int, list[int]] = {}
    for position, label in enumerate(labels):
        by_label.setdefault(label, []).append(position)
    return {(one, other) for positions in by_label.values()
            for index, one in enumerate(positions) for other in positions[index + 1:]}


async def main(entity_ids: list[int], text: str, show: int) -> None:
    embedder = configured_embedder()
    if embedder is None:
        raise SystemExit("Set VOYAGE_API_KEY in .env first.")
    try:
        sets = [found for entity_id in entity_ids if (found := await seen_candidates(entity_id, embedder, text))]
    finally:
        await engine.dispose()
    sonnet = {candidates.entity_id: same_pairs(candidates.groups) for candidates in sets}
    print(f"Embedding {text}s. Candidates Sonnet saw, and its same-group pairs: "
          + ", ".join(f"{c.entity_id} {len(c.names)}/{len(sonnet[c.entity_id])}" for c in sets))

    print("\n1. Instead of Sonnet (complete linkage): pairwise precision / recall against Sonnet's groups")
    print(f"{'cutoff':>7}  " + "  ".join(f"{c.entity_id:>13}" for c in sets))
    disagreements = []
    for cutoff in STRICT_CUTOFFS:
        cells = []
        for candidates in sets:
            ours = same_pairs(cluster(candidates.similarity, cutoff, "complete"))
            theirs = sonnet[candidates.entity_id]
            precision = len(ours & theirs) / len(ours) if ours else 1.0
            recall = len(ours & theirs) / len(theirs) if theirs else 0.0
            cells.append(f"{precision:>6.0%} /{recall:>4.0%}")
            if show and cutoff == 0.90:
                disagreements += [(candidates.similarity[one, other], candidates.names[one], candidates.names[other], candidates.entity_id)
                                  for one, other in ours - theirs]
        print(f"{cutoff:>7}  " + "  ".join(f"{cell:>13}" for cell in cells))

    print("\n2. Before Sonnet (average linkage): Sonnet's pairs kept inside one cluster, clusters, largest")
    print(f"{'cutoff':>7}  " + "  ".join(f"{c.entity_id:>17}" for c in sets))
    for cutoff in LOOSE_CUTOFFS:
        cells = []
        for candidates in sets:
            labels = cluster(candidates.similarity, cutoff, "average")
            kept = len(same_pairs(labels) & sonnet[candidates.entity_id]) / max(len(sonnet[candidates.entity_id]), 1)
            sizes = np.bincount(labels)
            cells.append(f"{kept:>4.0%} {len(set(labels)):>5} {sizes.max():>5}")
        print(f"{cutoff:>7}  " + "  ".join(f"{cell:>17}" for cell in cells))

    if show:
        print(f"\nClustered together at 0.90 but not grouped by Sonnet (a sample of {show}):")
        rng = np.random.default_rng(0)
        for index in rng.permutation(len(disagreements))[:show]:
            similarity, one, other, entity_id = disagreements[index]
            print(f"  {similarity:.3f}  {one}  |  {other}   ({entity_id})")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Group candidates by embedding, against Sonnet's consolidation groups.")
    parser.add_argument("entity_ids", type=int, nargs="*", default=DEFAULT_ENTITIES)
    parser.add_argument("--text", choices=["name", "described"], default="name")
    parser.add_argument("--show", type=int, default=0, help="list N pairs clustered at 0.90 that Sonnet kept apart")
    args = parser.parse_args()
    asyncio.run(main(args.entity_ids, args.text, args.show))
