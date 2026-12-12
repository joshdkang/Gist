"""Checking a consolidation's groups against the entity's themes, over the data seeded in conftest.py."""
import pytest
from sqlalchemy import select

from consolidate_themes import (
    ConsolidationResult,
    apply_consolidation,
    entity_theme_names,
    list_candidates,
    validate_result,
)
from models import Theme


def one_group(name: str, member_ids: list[int]) -> ConsolidationResult:
    return ConsolidationResult.model_validate(
        {"groups": [{"name": name, "description": "Getting to the car.", "member_ids": member_ids}], "standalone": []}
    )


@pytest.mark.parametrize("taken", ["Valet", "valet", "Service"])
async def test_a_group_may_not_take_the_name_of_another_theme(db, seeded, taken):
    candidates = await list_candidates(db, seeded.entity_id)  # Parking and Rare; Valet is merged into Parking
    result = one_group(taken, [candidate.id for candidate in candidates])
    with pytest.raises(ValueError, match="already used by another theme"):
        validate_result(result, candidates, await entity_theme_names(db, seeded.entity_id))


@pytest.mark.parametrize("name", ["Parking", "Car access"])
async def test_a_group_named_like_a_member_or_newly_applies(db, seeded, name):
    candidates = await list_candidates(db, seeded.entity_id)
    result = one_group(name, [candidate.id for candidate in candidates])
    validate_result(result, candidates, await entity_theme_names(db, seeded.entity_id))
    run_id = await db.scalar(select(Theme.created_in_run_id).where(Theme.entity_id == seeded.entity_id).limit(1))

    await apply_consolidation(db, run_id, result)

    root = await db.scalar(select(Theme).where(Theme.entity_id == seeded.entity_id, Theme.name == name))
    merged = list(await db.scalars(select(Theme.name).where(Theme.merged_into_id == root.id)))
    assert sorted(merged) == sorted({"Parking", "Rare", "Valet"} - {name})  # Valet re-pointed: one level deep
