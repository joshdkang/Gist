"""Items within themes (extract_items.py, group_items.py) with a stubbed model client, against the
seeded results: which themes get items, which pairs are pending, saving and resuming, and grouping
item names with its undo."""
import json
import re
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

import extract_items as extract
import group_items as grouping
import tracking
from models import Entity, ItemExtraction, ReviewItem, ThemeItem


@pytest.fixture(autouse=True)
def no_heartbeats(monkeypatch):
    # The test session's connection can't be shared with a heartbeat on its own connection.
    monkeypatch.setattr(tracking, "heartbeats_enabled", False)


def response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(type="text", text=json.dumps(payload))],
        usage=SimpleNamespace(input_tokens=100, output_tokens=20),
        stop_reason="end_turn",
    )


class ExtractionClient:
    """Answers an extraction request from the message itself: each review gets, per theme, the items
    `items_for(theme name)` gives. Reviews whose text is in `skip` are left out of every answer."""

    def __init__(self, items_for, skip: frozenset[str] = frozenset()):
        self.items_for, self.skip, self.requests = items_for, skip, 0
        self.messages = self

    async def create(self, **request):
        self.requests += 1
        reviews = []
        text = request["messages"][0]["content"]
        for number, review_text, theme_line in re.findall(r"\[(\d+)\] (.*)\nThemes: (.*)", text):
            if review_text in self.skip:
                continue
            themes = re.findall(r"id (\d+), ([^;]+)", theme_line)
            reviews.append({
                "review_number": int(number),
                "themes": [{"theme_id": int(theme_id), "items": self.items_for(name.strip())} for theme_id, name in themes],
            })
        return response({"reviews": reviews})


def seeded_items(theme_name: str) -> list[dict]:
    if theme_name == "Service":
        # "Service" is the theme's exact name and is dropped; "waiters" is "waiter" again.
        return [{"name": "waiter", "sentiment": "positive"}, {"name": "Service", "sentiment": "positive"},
                {"name": "waiters", "sentiment": "negative"}, {"name": "bar  staff", "sentiment": "negative"}]
    if theme_name == "Parking":
        return [{"name": "valet stand", "sentiment": "neutral"}]
    return []


async def entity_of(db, seeded) -> Entity:
    return await db.get(Entity, seeded.entity_id)


async def test_items_are_extracted_for_established_themes_and_listed_candidates(db, seeded):
    themes = await extract.item_themes(db, seeded.entity_id)
    # Rare is a candidate too few reviews raise, Valet is merged into Parking, General has no topic.
    assert set(themes) == {seeded.service.id, seeded.price.id, seeded.parking.id}
    pending = await extract.fetch_pending(db, seeded.entity_id, themes)
    by_review = {review.review_id: review.theme_ids for review in pending}
    # Review 20 raises Parking twice (its own tag and Valet's), and is one pair for it.
    assert by_review[seeded.review_ids[20]] == [seeded.service.id, seeded.parking.id]
    assert by_review[seeded.review_ids[33]] == [seeded.parking.id]  # through Valet
    assert sum(len(theme_ids) for theme_ids in by_review.values()) == 30 + 10 + 15
    assert seeded.review_ids[35] not in by_review and seeded.review_ids[37] not in by_review


async def test_extraction_saves_items_marks_pairs_done_and_resumes(db, seeded):
    entity = await entity_of(db, seeded)
    skipped = "Seed review 5"  # never answered: left undone, for a later run
    client = ExtractionClient(seeded_items, skip=frozenset({skipped}))
    run, outcome, _ = await extract.run_extraction(db, client, entity)
    assert run.input_tokens and outcome.extracted
    assert [review.review_id for review in outcome.extracted if review.failed] == [seeded.review_ids[5]]

    names = {name for name, in (await db.execute(select(ThemeItem.name).where(ThemeItem.theme_id == seeded.service.id))).all()}
    assert names == {"waiter", "bar staff"}  # no "Service", one row for waiter and waiters
    extractions = await db.scalar(select(func.count()).select_from(ItemExtraction).where(ItemExtraction.run_id == run.id))
    assert extractions == 55 - 2  # review 5's Service and Price pairs are left
    waiter = await db.scalar(select(ThemeItem).where(ThemeItem.theme_id == seeded.service.id, ThemeItem.name == "waiter"))
    mentions = await db.scalar(select(func.count()).select_from(ReviewItem).where(ReviewItem.item_id == waiter.id))
    assert mentions == 30 - 1
    # Review 33 raises Parking only through Valet; its item is saved under Parking.
    valet_stand = await db.scalar(select(ThemeItem).where(ThemeItem.name == "valet stand"))
    assert valet_stand.theme_id == seeded.parking.id

    # The next run takes only what's left, and reuses the theme's names.
    answering = ExtractionClient(seeded_items)
    await extract.run_extraction(db, answering, entity)
    assert answering.requests == 1
    assert await extract.fetch_pending(db, seeded.entity_id, await extract.item_themes(db, seeded.entity_id)) == []
    known = await extract.known_item_names(db, await extract.item_themes(db, seeded.entity_id))
    assert known[seeded.service.id] == ["bar staff", "waiter"]  # 30 reviews each, so by name
    assert known[seeded.parking.id] == ["valet stand"]


async def test_a_dry_run_saves_nothing_and_review_ids_needs_one(db, seeded):
    entity = await entity_of(db, seeded)
    client = ExtractionClient(seeded_items)
    with pytest.raises(ValueError):
        await extract.run_extraction(db, client, entity, review_ids=[seeded.review_ids[0]])
    run, outcome, _ = await extract.run_extraction(db, client, entity, review_ids=seeded.review_ids[:3], dry_run=True)
    assert len(outcome.extracted) == 3
    assert await db.scalar(select(func.count()).select_from(ItemExtraction).where(ItemExtraction.run_id == run.id)) == 0
    assert await db.scalar(select(func.count()).select_from(ThemeItem).where(ThemeItem.created_in_run_id == run.id)) == 0


class GroupingClient:
    """Groups by the names it is shown: `plan(names)` gives the groups by name."""

    def __init__(self, plan):
        self.plan, self.requests = plan, []
        self.messages = self

    async def create(self, **request):
        text = request["messages"][0]["content"]
        self.requests.append(text)
        numbers = {name: int(number) for number, name in re.findall(r"\[(\d+)\] (.+?) \(\d+ reviews\)", text)}
        groups = [
            {"names": [numbers[name] for name in names], "keep": numbers[keep], "restates_theme": restates}
            for names, keep, restates in self.plan(numbers)
        ]
        return response({"groups": groups})


async def test_grouping_merges_names_marks_the_theme_itself_and_undoes(db, seeded):
    entity = await entity_of(db, seeded)

    def service_items(theme_name: str) -> list[dict]:
        if theme_name != "Service":
            return []
        return [{"name": "waiter", "sentiment": "positive"}, {"name": "waitstaff", "sentiment": "neutral"},
                {"name": "staff", "sentiment": "positive"}, {"name": "bartender", "sentiment": "negative"},
                {"name": "bartenders' attitude", "sentiment": "negative"}]

    await extract.run_extraction(db, ExtractionClient(service_items), entity)
    assert await grouping.themes_due(db, [seeded.service.id], min_new=grouping.MIN_NEW_NAMES) == []
    assert await grouping.themes_due(db, [seeded.service.id], min_new=1) == [seeded.service.id]

    def plan(numbers):
        return [
            (["waiter", "waitstaff", "staff"], "staff", True),  # only the theme itself
        ]

    client = GroupingClient(plan)
    run, outcome = await grouping.run_grouping(db, client, entity, [seeded.service.id, seeded.price.id])
    assert len(client.requests) == 1  # Price has no names
    assert (outcome.merged, outcome.restating_marked) == (2, 1)
    names = await grouping.item_names(db, seeded.service.id)
    assert [(name.name, name.reviews, name.restates_theme) for name in names] == [
        ("bartender", 30, False), ("bartenders' attitude", 30, False), ("staff", 30, True),
    ]
    # Every name shown was seen, so nothing is due until new names arrive.
    assert await grouping.themes_due(db, [seeded.service.id], min_new=1) == []

    # A later grouping sees the marked group as such, and can merge into it.
    def again(numbers):
        return [(["staff", "bartenders' attitude"], "staff", True)]

    await db.execute(ThemeItem.__table__.update().where(ThemeItem.name == "bartenders' attitude").values(grouped_in_run_id=None))
    later = GroupingClient(again)
    later_run, _ = await grouping.run_grouping(db, later, entity, [seeded.service.id])
    assert "(already marked as naming the theme itself)" in later.requests[0]

    # Undoing the later run restores the first; undoing the first restores the names.
    await grouping.undo_grouping(db, later_run.id)
    assert [name.name for name in await grouping.item_names(db, seeded.service.id)] == [
        "bartender", "bartenders' attitude", "staff",
    ]
    await grouping.undo_grouping(db, run.id)
    names = await grouping.item_names(db, seeded.service.id)
    assert sorted(name.name for name in names) == ["bartender", "bartenders' attitude", "staff", "waiter", "waitstaff"]
    assert not any(name.restates_theme for name in names)


def test_a_grouping_is_checked():
    def check(groups, count=4):
        grouping.check_grouping(grouping.Grouping(groups=[grouping.NameGroup(**group) for group in groups]), count)

    check([{"names": [1, 2], "keep": 1, "restates_theme": False}, {"names": [3], "keep": 3, "restates_theme": True}])
    for bad in (
        [{"names": [1, 5], "keep": 1, "restates_theme": False}],  # no name 5
        [{"names": [1, 2], "keep": 3, "restates_theme": False}],  # keeps a name not in the group
        [{"names": [1, 2], "keep": 1, "restates_theme": False}, {"names": [2, 3], "keep": 3, "restates_theme": False}],
        [{"names": [1], "keep": 1, "restates_theme": False}],  # a group of one that doesn't restate
        [{"names": [1], "keep": 1, "restates_theme": True}, {"names": [2], "keep": 2, "restates_theme": True}],
    ):
        with pytest.raises(ValueError):
            check(bad)

async def test_a_grouping_dry_run_is_applied_later_from_its_report(db, seeded):
    entity = await entity_of(db, seeded)

    def service_items(theme_name: str) -> list[dict]:
        return [{"name": "waiter", "sentiment": "positive"}, {"name": "server", "sentiment": "positive"},
                {"name": "bartender", "sentiment": "negative"}] if theme_name == "Service" else []

    await extract.run_extraction(db, ExtractionClient(service_items), entity)
    client = GroupingClient(lambda numbers: [(["waiter", "server"], "waiter", True)])
    proposed_run, outcome = await grouping.run_grouping(db, client, entity, [seeded.service.id], dry_run=True)
    assert outcome.merged == 0 and all(not name.restates_theme for name in await grouping.item_names(db, seeded.service.id))
    report = {"entity": {"id": seeded.entity_id}, "run_id": proposed_run.id, "dry_run": True,
              "themes": grouping.grouping_report(outcome)}

    run, merged, marked, notes = await grouping.apply_report(db, seeded.entity_id, report, "report.json")
    assert (merged, marked, notes) == (1, 1, [])
    names = await grouping.item_names(db, seeded.service.id)
    assert [(name.name, name.restates_theme) for name in names] == [("bartender", False), ("waiter", True)]

    # Applying it again finds names that are no longer roots, and skips the theme.
    _, merged, _, notes = await grouping.apply_report(db, seeded.entity_id, report, "report.json")
    assert merged == 0 and notes == ["Service skipped: its names changed since the report"]
    await grouping.undo_grouping(db, run.id)
    assert len(await grouping.item_names(db, seeded.service.id)) == 3

