"""Items within themes (extract_items.py, group_items.py) with a stubbed model client, against the
seeded results: which themes get items, which pairs are pending, saving and resuming, and grouping
item names with its undo, and the worker's item steps."""
import csv
import io
import json
import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update

import extract_items as extract
import group_items as grouping
import tracking
import worker
from models import (
    AnalysisRun, Entity, ItemExtraction, ReviewItem, RunStatus, RunStep, RunType, StepKind, StepStatus, ThemeItem,
)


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
    # Five names, under MIN_NEW_NAMES, but never grouped: due.
    assert await grouping.themes_due(db, [seeded.service.id], min_new=grouping.MIN_NEW_NAMES) == [seeded.service.id]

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
    # One new name doesn't make a grouped theme due in the worker; it does for a backfill.
    assert await grouping.themes_due(db, [seeded.service.id], min_new=grouping.MIN_NEW_NAMES) == []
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



async def items_ready(db, seeded) -> dict[str, int]:
    """Seeded items under Service, grouped: "staff" marked as the theme itself. Every review raising Service names "waiter" (negative on every third, as the theme) and,
    from review 20 on, "bartender" (positive). Returns the item ids by kept name."""
    entity = await entity_of(db, seeded)
    index_of = {f"Seed review {index}": index for index in range(40)}

    class SeededItems(ExtractionClient):
        async def create(self, **request):
            reviews = []
            for number, text, theme_line in re.findall(r"\[(\d+)\] (.*)\nThemes: (.*)", request["messages"][0]["content"]):
                index = index_of[text]
                themes = []
                for theme_id, name in re.findall(r"id (\d+), ([^;]+)", theme_line):
                    items = []
                    if name.strip() == "Service":
                        items.append({"name": "waiter", "sentiment": "negative" if index % 3 == 0 else "positive"})
                        items.append({"name": "staff", "sentiment": "positive"})
                        if index >= 20:
                            items.append({"name": "bartender", "sentiment": "positive"})
                    themes.append({"theme_id": int(theme_id), "items": items})
                reviews.append({"review_number": int(number), "themes": themes})
            return response({"reviews": reviews})

    await extract.run_extraction(db, SeededItems(lambda name: []), entity)
    await grouping.run_grouping(db, GroupingClient(lambda numbers: [(["staff"], "staff", True)]), entity, [seeded.service.id])
    rows = (await db.execute(select(ThemeItem.name, ThemeItem.id).where(ThemeItem.theme_id == seeded.service.id))).all()
    return dict(rows)


async def test_a_theme_s_items_are_counted_with_the_theme_itself_apart(call, db, seeded):
    ids = await items_ready(db, seeded)
    base = f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/items"
    body = (await call("GET", base)).json()
    assert (body["theme_reviews"], body["extracted_reviews"], body["reviews_with_items"]) == (30, 30, 30)
    assert [(item["name"], item["review_count"]) for item in body["items"]] == [("waiter", 30), ("bartender", 10)]
    waiter = body["items"][0]
    assert waiter["share"] == 1.0
    assert (waiter["sentiment"]["negative"], waiter["sentiment"]["positive"]) == (10, 20)
    assert body["theme_itself"]["name"] == "staff" and body["theme_itself"]["review_count"] == 30
    assert body["theme_itself_names"] == [{"name": "staff", "review_count": 30}]

    # Filters narrow every count: reviews 20-29 are the 2021-2022 ones with a bartender.
    rating_scale = json.dumps({"type": "numeric", "min": 1, "max": 5})
    filtered = (await call("GET", base, params={"rating": ["5"], "rating_scale": rating_scale})).json()
    assert filtered["theme_reviews"] == 6  # ratings cycle 1-5 over reviews 0-29
    assert sum(item["review_count"] for item in filtered["items"] if item["name"] == "waiter") == 6

    # An item's trend and its reviews.
    trend = (await call("GET", f"{base}/{ids['bartender']}/trend", params={"interval": "year"})).json()
    assert sum(point["sentiment"]["total"] for point in trend["points"]) == 10
    assert sum(point["period_reviews"] for point in trend["points"]) == 30
    reviews = (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews",
                          params={"item": [ids["bartender"]], "limit": 50})).json()
    assert len(reviews) == 10
    assert all({"name": "bartender", "sentiment": "positive", "theme_itself": False, "id": ids["bartender"]} in review["items"]
               for review in reviews)
    # The sentiment about an item, as a theme's page filters once an item is chosen.
    negative = (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews",
                           params={"item": [ids["waiter"]], "item_sentiment": "negative", "limit": 50})).json()
    assert len(negative) == 10
    assert all({"name": "waiter", "sentiment": "negative", "theme_itself": False, "id": ids["waiter"]} in review["items"]
               for review in negative)
    assert (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews",
                       params={"item_sentiment": "negative"})).status_code == 422
    # An item of another theme, or no item, is a 404.
    assert (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.price.id}/items/{ids['bartender']}/trend")).status_code == 404
    assert (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/items/0/trend")).status_code == 404


async def test_the_reviews_export_filters_by_item_as_the_theme_s_page_does(call, db, seeded):
    ids = await items_ready(db, seeded)
    path = f"/entities/{seeded.entity_id}/exports/reviews.csv"
    response = await call("GET", path, params={"theme_id": seeded.service.id, "item": [ids["waiter"]], "item_sentiment": "negative"})
    assert response.status_code == 200, response.text
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8")[1:])))
    listed = (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews",
                         params={"item": [ids["waiter"]], "item_sentiment": "negative", "limit": 50})).json()
    assert sorted(int(row["review_id"]) for row in rows) == sorted(review["id"] for review in listed)
    assert "-waiter-negative-" in response.headers["content-disposition"]
    # An item needs its theme.
    assert (await call("GET", path, params={"item": [ids["waiter"]]})).status_code == 422


async def test_items_follow_a_grouping_merge(call, db, seeded):
    ids = await items_ready(db, seeded)
    entity = await entity_of(db, seeded)
    await db.execute(ThemeItem.__table__.update().where(ThemeItem.id == ids["staff"]).values(grouped_in_run_id=None))
    await grouping.run_grouping(db, GroupingClient(lambda numbers: [(["waiter", "bartender"], "waiter", False)]), entity,
                                [seeded.service.id])
    base = f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/items"
    body = (await call("GET", base)).json()
    # A review naming both counts once for the merged item.
    assert [(item["name"], item["review_count"]) for item in body["items"]] == [("waiter", 30)]
    # The merged name's id stands for its item.
    trend = (await call("GET", f"{base}/{ids['bartender']}/trend", params={"interval": "year"})).json()
    assert trend["item_id"] == ids["waiter"] and trend["name"] == "waiter"


async def test_the_chat_s_item_tools_give_the_endpoints_numbers(call, db, seeded):
    from chat_tools import ToolContext, run_tool

    ids = await items_ready(db, seeded)
    context = ToolContext(db, await entity_of(db, seeded), None, {"type": "numeric", "min": 1, "max": 5})
    content, error = await run_tool(context, "theme_items", {"theme_id": seeded.service.id})
    assert not error
    result = json.loads(content)
    page = (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/items")).json()
    assert result["theme_reviews"] == page["theme_reviews"] == 30
    # A theme with few items lists them all, most reviews first.
    assert result["items"][0] == {"id": ids["waiter"], "name": "waiter", "reviews": 30, "share_of_theme_pct": "100%",
                                  "sentiment": {"positive": 20, "negative": 10, "mixed": 0, "neutral": 0}}
    assert [item["name"] for item in result["items"]] == ["waiter", "bartender"] and "not_listed" not in result
    # Ordered by negative reviews, and by the share of its own reviews that is positive (with that share).
    negative = json.loads((await run_tool(context, "theme_items", {"theme_id": seeded.service.id, "order": "negative"}))[0])
    assert [(item["name"], item["sentiment"]["negative"]) for item in negative["items"]] == [("waiter", 10), ("bartender", 0)]
    liked = json.loads((await run_tool(context, "theme_items", {"theme_id": seeded.service.id, "order": "positive_share"}))[0])
    assert [(item["name"], item["positive_share_of_its_reviews"]) for item in liked["items"]] == [
        ("bartender", "100%"), ("waiter", "67%"),
    ]
    assert result["theme_itself"]["name"] == "staff" and result["theme_itself"]["names"] == ["staff (30)"]
    assert "coverage" not in result  # every review's items have been read

    content, error = await run_tool(context, "item_trend",
                                    {"theme_id": seeded.service.id, "item_id": ids["bartender"], "interval": "year"})
    trend = json.loads(content)
    assert not error and trend["item"] == "bartender"
    assert sum(row[1] for row in trend["rows"]) == 10

    content, error = await run_tool(context, "theme_reviews",
                                    {"theme_id": seeded.service.id, "item_ids": [ids["bartender"]], "limit": 10})
    reviews = json.loads(content)["reviews"]
    assert len(reviews) == 10 and all("bartender: positive" in review["items"] for review in reviews)
    assert all("staff: positive" not in review["items"] for review in reviews)  # the theme itself isn't an item
    # An item of another theme is an error the model can read.
    content, error = await run_tool(context, "item_trend", {"theme_id": seeded.price.id, "item_id": ids["bartender"]})
    assert error and "Item not found" in content


async def test_the_chat_sees_an_item_on_screen_and_lists_its_reviews_by_the_sentiment_about_it(call, db, seeded):
    from chat import describe_page
    from chat_tools import ToolContext, run_tool
    from schemas import ChatPage, ChatPageItem, ChatPageTheme, ChatView

    ids = await items_ready(db, seeded)
    entity = await entity_of(db, seeded)
    scale = {"type": "numeric", "min": 1, "max": 5}

    def page(theme_id: int, *items: ChatPageItem) -> ChatPage:
        return ChatPage(view=ChatView.THEME, themes=[ChatPageTheme(id=theme_id)], items=list(items))

    # The item and the sentiment about it, with the screen's other filters.
    on_screen = await describe_page(db, entity, page(seeded.service.id, ChatPageItem(id=ids["waiter"], sentiments=["negative"])), scale)
    assert f"themes: Service (id {seeded.service.id}); reviews naming the item waiter (id {ids['waiter']}, negative about it only)" in on_screen
    # An item of another theme, or of no such id, is left out, as a stale theme is.
    for stale in (page(seeded.price.id, ChatPageItem(id=ids["waiter"])), page(seeded.service.id, ChatPageItem(id=999999999))):
        assert "item" not in await describe_page(db, entity, stale, scale)

    # theme_reviews lists exactly those reviews, and counts them by the sentiment about each item.
    context = ToolContext(db, entity, None, scale)
    content, error = await run_tool(context, "theme_reviews", {
        "theme_id": seeded.service.id, "item_ids": [ids["waiter"]], "item_sentiment": "negative", "limit": 10})
    assert not error, content
    result = json.loads(content)
    listed = (await call("GET", f"/entities/{seeded.entity_id}/themes/{seeded.service.id}/reviews",
                         params={"item": [ids["waiter"]], "item_sentiment": "negative", "limit": 20})).json()
    assert not error and sorted(review["id"] for review in result["reviews"]) == sorted(review["id"] for review in listed)
    assert result["listed"]["listed"] == 10 and result["listed"]["by_item"]["waiter"] == {"negative": 10}
    assert "staff" not in result["listed"]["by_item"]  # the theme itself isn't an item
    content, error = await run_tool(context, "theme_reviews", {"theme_id": seeded.service.id, "item_sentiment": "negative"})
    assert error and "item_sentiment needs item_ids" in content


class WorkerClient:
    """Answers extraction requests (Haiku) as ExtractionClient and grouping requests (Sonnet) with no
    merges; with `fail`, every extraction request raises."""

    def __init__(self, fail: bool = False):
        self.extraction = ExtractionClient(seeded_items)
        self.grouping = GroupingClient(lambda numbers: [])
        self.fail, self.models = fail, []
        self.messages = self

    async def create(self, **request):
        self.models.append(request["model"])
        if request["model"] == extract.MODEL:
            if self.fail:
                raise RuntimeError("the model is down")
            return await self.extraction.create(**request)
        return await self.grouping.create(**request)


async def worker_run(db, seeded, after=None):
    """A worker job for the seeded entity; `after`, the job before it, is finished first (an entity
    has one running run at most)."""
    if after is not None:
        after.status = RunStatus.SUCCEEDED
        await db.flush()
    run = AnalysisRun(entity_id=seeded.entity_id, type=RunType.ANALYZE, status=RunStatus.RUNNING)
    db.add(run)
    await db.flush()
    return run


async def run_steps(db, run) -> list[tuple[StepKind, StepStatus]]:
    rows = await db.execute(select(RunStep.kind, RunStep.status).where(RunStep.run_id == run.id).order_by(RunStep.id))
    return [tuple(row) for row in rows.all()]


async def test_the_worker_extracts_and_groups_items_once(db, seeded):
    run = await worker_run(db, seeded)
    client = WorkerClient()
    assert await worker.analyze_items(db, client, run) == []
    assert await run_steps(db, run) == [
        (StepKind.ITEMS, StepStatus.SUCCEEDED), (StepKind.GROUP_ITEMS, StepStatus.SUCCEEDED),
    ]
    assert not await extract.has_pending(db, seeded.entity_id)
    # Service and Parking have names and were never grouped; Price has none.
    assert client.models.count(grouping.MODEL) == 2

    # Nothing pending and nothing due: the next job does no item step.
    again = await worker_run(db, seeded, after=run)
    assert await worker.analyze_items(db, WorkerClient(), again) == []
    assert await run_steps(db, again) == []


async def test_a_failed_item_step_is_a_note_and_waits_an_hour(db, seeded):
    run = await worker_run(db, seeded)
    notes = await worker.analyze_items(db, WorkerClient(fail=True), run)
    assert len(notes) == 1 and notes[0].startswith("items failed")
    # No names were saved, so no theme is due for grouping.
    assert await run_steps(db, run) == [(StepKind.ITEMS, StepStatus.FAILED)]

    later = await worker_run(db, seeded, after=run)
    client = WorkerClient()
    notes = await worker.analyze_items(db, client, later)
    assert notes[0].startswith("Skipped items")
    assert client.models == []
    assert await run_steps(db, later) == [(StepKind.ITEMS, StepStatus.SKIPPED)]


async def test_a_job_whose_worker_stopped_is_queued_again_and_redoes_its_step(db, seeded):
    run = await worker_run(db, seeded)
    db.add(RunStep(run_id=run.id, kind=StepKind.ITEMS, status=StepStatus.RUNNING))
    run.heartbeat_at = datetime.now(UTC) - 2 * tracking.STALE_AFTER
    await db.flush()

    await worker.recover_stale_runs(db)
    await db.refresh(run)
    assert run.status == RunStatus.QUEUED
    assert await run_steps(db, run) == [(StepKind.ITEMS, StepStatus.INTERRUPTED)]
    # Interrupted is not failed: no cooldown, so the job queued again does the step.
    assert await worker.recent_failure(db, seeded.entity_id, StepKind.ITEMS) is None
    run.status = RunStatus.RUNNING
    await db.flush()
    assert await worker.analyze_items(db, WorkerClient(), run) == []
    assert (StepKind.ITEMS, StepStatus.SUCCEEDED) in await run_steps(db, run)


async def test_a_job_whose_worker_keeps_stopping_is_failed_after_its_attempts(db, seeded):
    run = await worker_run(db, seeded)
    run.attempts = worker.MAX_RUN_ATTEMPTS
    run.heartbeat_at = datetime.now(UTC) - 2 * tracking.STALE_AFTER
    await db.flush()

    await worker.recover_stale_runs(db)
    await db.refresh(run)
    assert run.status == RunStatus.FAILED
    assert f"stopped {worker.MAX_RUN_ATTEMPTS} times" in run.error


async def test_a_claim_counts_an_attempt(db, seeded):
    # The claim takes the oldest queued run in the database: set any others aside (rolled back).
    await db.execute(update(AnalysisRun).where(AnalysisRun.status == RunStatus.QUEUED).values(status=RunStatus.FAILED))
    run = AnalysisRun(entity_id=seeded.entity_id, type=RunType.ANALYZE, status=RunStatus.QUEUED)
    db.add(run)
    await db.flush()
    claimed = await worker.claim_next_run(db)
    assert claimed is not None and claimed.id == run.id
    await db.refresh(run)
    assert run.status == RunStatus.RUNNING and run.attempts == 1



def test_a_large_theme_lists_items_named_more_than_once_and_shares_need_enough_reviews():
    from chat_tools import ALL_ITEMS_UP_TO, MIN_ITEM_REVIEWS_FOR_SHARE, ItemOrder, ordered_items

    def item(number, reviews, negative):
        sentiment = SimpleNamespace(positive=reviews - negative, negative=negative, mixed=0, neutral=0)
        return SimpleNamespace(id=number, name=f"item {number:03}", review_count=reviews, share=reviews / 500, sentiment=sentiment)

    # Ten items named in several reviews, then many named once.
    items = [item(number, 20 - number, number % 3) for number in range(10)]
    items += [item(number, 1, 1) for number in range(10, 10 + ALL_ITEMS_UP_TO)]
    rows, left_out = ordered_items(items, ItemOrder.REVIEWS)
    assert len(rows) == 10 and left_out == {"named_in_one_review": ALL_ITEMS_UP_TO}
    # Most negative reviews first; ties go to the item more reviews name.
    rows, _ = ordered_items(items, ItemOrder.NEGATIVE)
    assert [row["sentiment"]["negative"] for row in rows[:4]] == [2, 2, 2, 1]
    assert rows[0]["reviews"] == 18
    # A share ranks only items with enough reviews: none of those named once, however negative.
    rows, left_out = ordered_items(items, ItemOrder.NEGATIVE_SHARE)
    assert all(row["reviews"] >= MIN_ITEM_REVIEWS_FOR_SHARE for row in rows)
    assert rows[0]["negative_share_of_its_reviews"] == "17%"   # 2 of 12
    assert left_out["fewer_than_min_reviews"]["items"] == len(items) - len(rows)
    # Mixed and neutral rank the same way: item 1 (19 reviews) has 3 mixed, item 2 (18) has 4 mixed
    # and item 4 (16) has 5 neutral.
    for number, mixed, neutral in ((1, 3, 0), (2, 4, 0), (4, 0, 5)):
        sentiment = items[number].sentiment
        sentiment.mixed, sentiment.neutral = mixed, neutral
        sentiment.positive -= mixed + neutral
    rows, _ = ordered_items(items, ItemOrder.MIXED)
    assert [(row["id"], row["sentiment"]["mixed"]) for row in rows[:2]] == [(2, 4), (1, 3)]
    rows, _ = ordered_items(items, ItemOrder.MIXED_SHARE)
    assert [(row["id"], row["mixed_share_of_its_reviews"]) for row in rows[:2]] == [(2, "22%"), (1, "16%")]
    rows, _ = ordered_items(items, ItemOrder.NEUTRAL_SHARE)
    assert (rows[0]["id"], rows[0]["neutral_share_of_its_reviews"]) == (4, "31%")
    # A small theme lists every item.
    rows, left_out = ordered_items(items[:ALL_ITEMS_UP_TO], ItemOrder.REVIEWS)
    assert len(rows) == ALL_ITEMS_UP_TO and left_out == {}
