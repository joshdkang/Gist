"""Grouping item names: one item per group, and the names that only restate their theme set aside.

Extraction (extract_items.py) is permissive: a review's own wording becomes an item name, so one
dish arrives as "lemon tart", "lemon tarts" and "the tart", and a theme about one thing collects that
thing's names ("alligator bites", "gator" under a theme about fried alligator). For each theme, Sonnet
sees its item names with how many reviews gave each, groups the names that mean one item, and marks
the group that only names the theme itself. Deciding that once per theme, over all its names, is
consistent where deciding it review by review was not (docs/decisions.md, "Items within themes").

A group is applied as consolidation applies one (consolidate_themes.py): the kept name's row is the
root, the others point at it by `merged_into_id` (one level deep: anything merged into them moves to
the root), and `merged_in_run_id` records the run, so undo_grouping can clear it. Mentions are never
moved; counts follow the mapping. The restating group's root gets `restates_theme`: item counts
list that group on its own, by name and count, instead of ranking it among the items, so a wrong mark
costs ranking order, not information.

A theme is due when enough of its names (roots) have never been seen by a grouping: every theme with
new names on a backfill, at least MIN_NEW_NAMES of them in the worker.
"""
import asyncio
from dataclasses import dataclass, field
from typing import Any

from anthropic import AsyncAnthropic, transform_schema
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

import discover_themes as discover
from models import AnalysisRun, Entity, ReviewItem, StepKind, Theme, ThemeItem
from tracking import begin_step, set_step_outcome

MODEL = discover.MODEL  # Sonnet, as consolidation
PROMPT_VERSION = 3  # see docs/decisions.md
MIN_NEW_NAMES = 10  # names never grouped that make a grouped theme due again in the worker
CONCURRENCY = 3  # requests in flight at once
MAX_OUTPUT_TOKENS = 16000
MAX_ATTEMPTS = 2

SYSTEM_TEMPLATE = """You tidy the item names that an automatic extraction found in customer reviews of
{subject}, under one theme. An item is something specific within the theme that reviews single out: a
named thing, or a part of the theme's topic.

Theme: {name}: {description}

You get the theme's item names, numbered, each with how many reviews gave it. Do two things.

1. Group the names that mean the same item: spellings and typos, singular and plural, word order, a
   shorter or longer wording of one thing ("lemon tart", "lemon tarts", "the lemon tart dessert"),
   and names that say something about the same aspect ("fast checkout" and "slow checkout" are both
   checkout speed). Don't group different things, however close: two varieties, two parts, two roles,
   or a thing and one of its parts stay apart ("single room" and "double room", "screen" and "screen
   brightness", "night manager" and "duty manager"). When unsure, leave names apart.

2. Mark the names that only name the theme itself, the whole of it, and put all of them in one group
   with restates_theme true. A name for one of several things a theme covers is an item, not a
   restatement: it says which part of the theme a review is about. Under a theme about check-in and
   checkout, "check-in" and "checkout" are items, and so are "receptionist" and "luggage storage";
   only a name for the whole ("the arrival and departure process") restates it. Restatements are:
   - the theme's whole subject in other words ("rooms" or "the room" under a theme about the rooms);
   - when the theme is about a group of people, any name for its members, whatever the word
     ("staff", "employees", "receptionists" or "desk clerks" under a theme about the front desk
     staff);
   - when the theme is about one thing, that thing in any wording, and in any form, cut or portion
     it comes in ("burger", "the house burger", "the patty" or "burger sliders" under a theme about
     the house burger).
   Not restatements: a distinct role within the group ("concierge", "night manager"), a part of what
   the people do ("check-in speed", "attentiveness"), and, for one thing, a variety, a part or
   something served or sold with it ("veggie burger", "bun", "fries", "the sauce").

For each group give the numbers of its names and the number of the name to keep: the clearest,
most neutral wording (never one that states an opinion, such as "slow checkout", when a neutral
one is in the group), usually the most common. List only groups of two or more names, and the
restating group whatever its size. Names you don't list stay as they are."""


class NameGroup(BaseModel):
    names: list[int] = Field(description="The numbers of the names in the group")
    keep: int = Field(description="The number of the name to keep for the group")
    restates_theme: bool = Field(description="True for the group of names that only name the theme itself")


class Grouping(BaseModel):
    groups: list[NameGroup]


@dataclass
class ItemName:
    id: int  # a root of theme_items
    name: str
    reviews: int  # reviews naming it or a name merged into it
    restates_theme: bool


@dataclass
class ThemeGrouping:
    theme_id: int
    theme_name: str
    names: list[ItemName]
    groups: list[NameGroup] = field(default_factory=list)


@dataclass
class GroupingOutcome:
    themes: list[ThemeGrouping] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    merged: int = 0
    restating_marked: int = 0
    failed: list[str] = field(default_factory=list)  # themes whose grouping had no valid answer


def theme_root_of_item():
    """An item's theme, followed to its root."""
    item_theme = aliased(Theme)
    return item_theme, func.coalesce(item_theme.merged_into_id, item_theme.id)


async def item_names(db: AsyncSession, theme_id: int) -> list[ItemName]:
    """A theme's item roots, most reviews first, each counting the reviews that name it or any name
    merged into it, once."""
    item_theme, theme_root = theme_root_of_item()
    root = aliased(ThemeItem)
    reviews = func.count(func.distinct(ReviewItem.review_id))
    rows = await db.execute(
        select(root.id, root.name, reviews, root.restates_theme)
        .select_from(ThemeItem)
        .join(item_theme, item_theme.id == ThemeItem.theme_id)
        .join(root, root.id == func.coalesce(ThemeItem.merged_into_id, ThemeItem.id))
        .join(ReviewItem, ReviewItem.item_id == ThemeItem.id)
        .where(theme_root == theme_id)
        .group_by(root.id, root.name, root.restates_theme)
        .order_by(reviews.desc(), root.name)
    )
    return [ItemName(item_id, name, count, restates) for item_id, name, count, restates in rows.all()]


async def themes_due(db: AsyncSession, theme_ids: list[int], min_new: int) -> list[int]:
    """The themes with at least `min_new` item roots no grouping has seen, or never grouped at all
    (any names): a small theme would otherwise wait for names forever, its spellings counted apart."""
    item_theme, theme_root = theme_root_of_item()
    new = func.count().filter(ThemeItem.grouped_in_run_id.is_(None))
    rows = await db.execute(
        select(theme_root, new, func.count())
        .select_from(ThemeItem)
        .join(item_theme, item_theme.id == ThemeItem.theme_id)
        .where(theme_root.in_(theme_ids), ThemeItem.merged_into_id.is_(None))
        .group_by(theme_root)
    )
    return [theme_id for theme_id, new_names, names in rows.all() if new_names and (new_names >= min_new or new_names == names)]


def names_message(names: list[ItemName]) -> str:
    return "\n".join(
        f"[{number}] {name.name} ({name.reviews} reviews)"
        + (" (already marked as naming the theme itself)" if name.restates_theme else "")
        for number, name in enumerate(names, start=1)
    )


def check_grouping(grouping: Grouping, count: int) -> None:
    """Raise ValueError unless every number is a name, no name is in two groups, each group keeps one
    of its own names, groups that don't restate have two or more names, and one group at most
    restates the theme."""
    seen: set[int] = set()
    for group in grouping.groups:
        outside = [number for number in group.names if not 1 <= number <= count]
        if outside:
            raise ValueError(f"There is no name {', '.join(map(str, outside))} (they are numbered 1 to {count}).")
        twice = seen & set(group.names) or {n for n in group.names if group.names.count(n) > 1}
        if twice:
            raise ValueError(f"Each name may be in one group only; repeated: {', '.join(map(str, sorted(twice)))}.")
        seen |= set(group.names)
        if group.keep not in group.names:
            raise ValueError(f"A group must keep one of its own names; {group.keep} is not in {group.names}.")
        if not group.restates_theme and len(group.names) < 2:
            raise ValueError("List a group only when it has two or more names, or it restates the theme.")
    if sum(group.restates_theme for group in grouping.groups) > 1:
        raise ValueError("Put every name that only names the theme in one group.")


async def request_grouping(
    client: AsyncAnthropic, entity: Entity, theme: Theme, names: list[ItemName], outcome: GroupingOutcome
) -> Grouping:
    """Sonnet's grouping of a theme's names, validated and checked, with one retry."""
    subject = f"{entity.name} ({entity.description})" if entity.description else entity.name
    system = SYSTEM_TEMPLATE.format(subject=subject, name=theme.name, description=theme.description)
    message = f"Item names:\n{names_message(names)}"
    last_error = None
    for _ in range(MAX_ATTEMPTS):
        content = message + (f"\n\nYour previous answer was rejected: {last_error}\nTry again." if last_error else "")
        response = await client.messages.create(
            model=MODEL,
            max_tokens=MAX_OUTPUT_TOKENS,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"format": {"type": "json_schema", "schema": transform_schema(Grouping)}},
        )
        outcome.input_tokens += response.usage.input_tokens
        outcome.output_tokens += response.usage.output_tokens
        try:
            if response.stop_reason != "end_turn":
                raise ValueError(f"No complete answer (stop reason: {response.stop_reason}).")
            grouping = Grouping.model_validate_json(next(block.text for block in response.content if block.type == "text"))
            check_grouping(grouping, len(names))
            return grouping
        except (ValueError, StopIteration) as error:  # ValidationError is a ValueError
            last_error = str(error)
    raise RuntimeError(f"No valid grouping after {MAX_ATTEMPTS} attempts: {last_error}")


@dataclass(frozen=True)
class IdGroup:
    """A group by item ids: the name kept, every name in the group, and whether it restates the theme."""
    keep_id: int
    item_ids: tuple[int, ...]
    restates_theme: bool


def id_groups(names: list[ItemName], grouping: Grouping) -> list[IdGroup]:
    return [
        IdGroup(names[group.keep - 1].id, tuple(names[number - 1].id for number in group.names), group.restates_theme)
        for group in grouping.groups
    ]


async def apply_id_groups(
    db: AsyncSession, run_id: int, shown_ids: list[int], groups: list[IdGroup], restating_ids: set[int]
) -> tuple[int, int]:
    """Merge each group into the name it keeps and mark the restating group; every name shown is
    recorded as seen by this run. Returns (names merged, restating roots newly marked)."""
    merged = marked = 0
    for group in groups:
        others = [item_id for item_id in group.item_ids if item_id != group.keep_id]
        if others:
            await db.execute(
                update(ThemeItem).where(ThemeItem.id.in_(others)).values(merged_into_id=group.keep_id, merged_in_run_id=run_id)
            )
            # One level deep: what was merged into a name merged now points at the kept one.
            await db.execute(update(ThemeItem).where(ThemeItem.merged_into_id.in_(others)).values(merged_into_id=group.keep_id))
            merged += len(others)
        if group.restates_theme and group.keep_id not in restating_ids:
            await db.execute(
                update(ThemeItem).where(ThemeItem.id == group.keep_id).values(restates_theme=True, restates_in_run_id=run_id)
            )
            marked += 1
    await db.execute(update(ThemeItem).where(ThemeItem.id.in_(shown_ids)).values(grouped_in_run_id=run_id))
    await db.commit()
    return merged, marked


async def apply_grouping(db: AsyncSession, run_id: int, names: list[ItemName], grouping: Grouping) -> tuple[int, int]:
    return await apply_id_groups(
        db, run_id, [name.id for name in names], id_groups(names, grouping),
        {name.id for name in names if name.restates_theme},
    )


async def apply_report(db: AsyncSession, entity_id: int, report: dict[str, Any], report_name: str) -> tuple[AnalysisRun, int, int, list[str]]:
    """Apply a dry run's groups (a grouping report) without asking the model again, as a run of its
    own (so it can be undone). A theme whose grouped names are no longer all roots of it (an
    extraction or grouping since changed them) is skipped and noted. Returns (run, names merged,
    restating groups marked, notes)."""
    tracked = await begin_step(db, entity_id, StepKind.GROUP_ITEMS, None)
    merged = marked = 0
    notes: list[str] = []
    try:
        for entry in report["themes"]:
            current = {name.id: name for name in await item_names(db, entry["theme_id"])}
            groups = [IdGroup(group["keep_id"], tuple(group["item_ids"]), group["restates_theme"]) for group in entry["groups"]]
            if any(item_id not in current for group in groups for item_id in group.item_ids):
                notes.append(f"{entry['theme']} skipped: its names changed since the report")
                continue
            shown = [item_id for item_id in entry["shown_ids"] if item_id in current]
            restating = {item_id for item_id, name in current.items() if name.restates_theme}
            theme_merged, theme_marked = await apply_id_groups(db, tracked.run.id, shown, groups, restating)
            merged += theme_merged
            marked += theme_marked
    except Exception as error:
        await tracked.fail(db, error)
        raise
    await tracked.succeed(
        db, outcome="applied",
        warnings="; ".join([f"applied {report_name} (run {report.get('run_id')}'s proposals): {merged} names merged, "
                            f"{marked} restating groups marked", *notes]),
    )
    return tracked.run, merged, marked, notes


async def run_grouping(
    db: AsyncSession,
    client: AsyncAnthropic,
    entity: Entity,
    theme_ids: list[int],
    *,
    min_new: int = 1,
    dry_run: bool = False,
    run: AnalysisRun | None = None,
) -> tuple[AnalysisRun, GroupingOutcome]:
    """Group the item names of each of the given themes that is due, one request per theme (several
    in flight), applying each as it comes back (unless dry_run), recorded as a `group items` step. A theme whose request
    fails is noted and left for a later run; the others still go ahead."""
    entity_id = entity.id
    due = await themes_due(db, theme_ids, min_new)
    themes = {theme.id: theme for theme in await db.scalars(select(Theme).where(Theme.id.in_(due)))}
    tracked = await begin_step(db, entity_id, StepKind.GROUP_ITEMS, MODEL, run)
    outcome = GroupingOutcome()
    try:
        # Names are read first, on the one session; the requests then go out CONCURRENCY at a time,
        # and each grouping is applied as it comes back. Themes don't share names, so order is free.
        # Every name, however rare: a name left out would never be grouped. The largest theme so far
        # has 519 names, well within one request.
        theme_names = {theme_id: await item_names(db, theme_id) for theme_id in due}
        semaphore = asyncio.Semaphore(CONCURRENCY)

        async def one(theme_id: int) -> tuple[int, Grouping | None]:
            async with semaphore:
                try:
                    return theme_id, await request_grouping(client, entity, themes[theme_id], theme_names[theme_id], outcome)
                except RuntimeError as error:
                    outcome.failed.append(f"{themes[theme_id].name}: {error}")
                    return theme_id, None

        tasks = [asyncio.create_task(one(theme_id)) for theme_id in due if theme_names[theme_id]]
        try:
            for finished in asyncio.as_completed(tasks):
                theme_id, grouping = await finished
                if grouping is None:
                    continue
                names = theme_names[theme_id]
                outcome.themes.append(ThemeGrouping(theme_id, themes[theme_id].name, names, grouping.groups))
                if not dry_run:
                    merged, marked = await apply_grouping(db, tracked.run.id, names, grouping)
                    outcome.merged += merged
                    outcome.restating_marked += marked
        except BaseException:
            for task in tasks:
                task.cancel()
            raise
    except Exception as error:
        await tracked.fail(db, error, input_tokens=outcome.input_tokens, output_tokens=outcome.output_tokens)
        raise
    notes = [f"{len(outcome.themes)} themes grouped, {outcome.merged} names merged, "
             f"{outcome.restating_marked} restating groups marked"]
    if outcome.failed:
        notes.append(f"no grouping for {len(outcome.failed)} themes: " + "; ".join(outcome.failed))
    await tracked.succeed(
        db,
        input_tokens=outcome.input_tokens,
        output_tokens=outcome.output_tokens,
        outcome="proposed" if dry_run else "applied",
        warnings="; ".join(notes),
    )
    return tracked.run, outcome


async def undo_grouping(db: AsyncSession, run_id: int) -> int:
    """Clear the merges and restating marks a grouping run made, and what it saw. Exact when it is the
    latest grouping of those themes (a later one may have built on it). Returns the merges undone."""
    result = await db.execute(
        update(ThemeItem).where(ThemeItem.merged_in_run_id == run_id).values(merged_into_id=None, merged_in_run_id=None)
    )
    await db.execute(
        update(ThemeItem).where(ThemeItem.restates_in_run_id == run_id).values(restates_theme=False, restates_in_run_id=None)
    )
    await db.execute(update(ThemeItem).where(ThemeItem.grouped_in_run_id == run_id).values(grouped_in_run_id=None))
    await set_step_outcome(db, run_id, StepKind.GROUP_ITEMS, "undone")
    await db.commit()
    return result.rowcount


def grouping_report(outcome: GroupingOutcome) -> list[dict[str, Any]]:
    """Each theme's groups by name, to check by hand, and by item id, to apply later (apply_report)."""
    return [
        {
            "theme": grouped.theme_name,
            "theme_id": grouped.theme_id,
            "names": len(grouped.names),
            "shown_ids": [name.id for name in grouped.names],
            "groups": [
                {
                    "keep": grouped.names[group.keep - 1].name,
                    "restates_theme": group.restates_theme,
                    "names": [f"{grouped.names[n - 1].name} ({grouped.names[n - 1].reviews})" for n in group.names],
                    "keep_id": grouped.names[group.keep - 1].id,
                    "item_ids": [grouped.names[n - 1].id for n in group.names],
                }
                for group in grouped.groups
            ],
        }
        for grouped in outcome.themes
    ]
