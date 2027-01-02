"""Score item extraction (extract_items.py) against the hand labels.

    python evals/items.py [--study cochon|npr] score REPORT... [--set dev] [--show N] [--rejudge]      (from src/)

A classification key (evals/<study>_<set>_key.xlsx, classification.py) has a row for each review and
theme, with the labeller's own topics behind it ("Desserts: pineapple upside down cake (positive)",
"Host stand and wait times: hostess (negative), reservations (neutral)"). Those topics are written
blind to the model, so they are an answer key for items: a topic that names something specific
within the theme is an item the extraction should find, and one that only names the theme ("dessert"
under Desserts) is not.

A dry run (extract_items.py --review-ids) is scored on the review-theme pairs it shares with the key
(by theme name: a pair the classifier no longer tags, or tags with a theme the key doesn't have, is
classification's business, not this). Sonnet judges each pair: which labelled topics are items and
which only the theme in general, which extracted item names the same thing as each labelled item, and
whether each extracted item is a real item of that theme at all (the labeller wrote down what struck
them, not every item, so an unlisted item can still be right), and whether it only restates the theme.
Extraction keeps restatements on purpose (grouping sets them aside, over a theme's whole list of
names), so they count as valid here and are reported on their own. The judgement is saved in
judgements/items_<report>.json, to read and correct by hand, and reused unless --rejudge.

Measures: recall (labelled items an extracted item matches), precision (extracted items that are real
items, matched or not) and strict precision (matched only), the share that only restate the theme,
sentiment agreement on matched items, and how many extracted items are rejected and why. --show lists that many misses and rejected items.

Only development sets: the test sets were scored for classification and are spent.
"""
import argparse
import asyncio
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from anthropic import AsyncAnthropic
from openpyxl import load_workbook
from pydantic import BaseModel, Field

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))
import codebook as cb  # noqa: E402
import discover_themes as discover  # noqa: E402
from classification import key_path  # noqa: E402
from config import settings  # noqa: E402
from labels import STUDIES, Study  # noqa: E402

JUDGEMENT_DIR = HERE / "judgements"
MODEL = cb.MODEL
REVIEWS_PER_REQUEST = 8
TOPIC = re.compile(r"(.+?)\s*\((positive|negative|mixed|neutral)\)\s*(?:,\s*|$)")


@dataclass(frozen=True)
class Labelled:
    topic: str
    sentiment: str


def read_key_topics(path: Path) -> dict[tuple[int, str], list[Labelled]]:
    """The labeller's topics behind each (review, theme) row of a key. A cell that isn't
    "topic (sentiment), ..." (a note) gives none."""
    workbook = load_workbook(path, read_only=True)
    topics: dict[tuple[int, str], list[Labelled]] = {}
    review_id = None
    for row in workbook["Key"].iter_rows(min_row=2, values_only=True):
        if not row or all(value is None for value in row[:5]):
            continue
        if row[0] is not None:
            review_id = int(row[0])
        theme = str(row[2] or "").strip()
        if review_id is None or not theme:
            continue
        cell = str(row[4] or "")
        topics[(review_id, theme)] = [Labelled(topic.strip(), sentiment) for topic, sentiment in TOPIC.findall(cell)]
    return topics


@dataclass
class Pair:
    number: int
    review_id: int
    theme: str
    description: str
    labelled: list[Labelled]
    extracted: list[dict]  # {"name", "sentiment"}


def shared_pairs(report: dict, key: dict[tuple[int, str], list[Labelled]]) -> tuple[list[Pair], dict[int, str]]:
    """The report's review-theme pairs the key also has, numbered, and the reviews' texts."""
    descriptions = {theme["name"]: theme["description"] for theme in report["themes"]}
    pairs, texts = [], {}
    for review in report["reviews_extracted"]:
        if review["failed"]:
            continue
        for theme, items in review["themes"].items():
            if (review["review_id"], theme) in key:
                texts[review["review_id"]] = review["text"]
                pairs.append(Pair(len(pairs) + 1, review["review_id"], theme, descriptions.get(theme, ""),
                                  key[(review["review_id"], theme)], items))
    return pairs, texts


JUDGE_SYSTEM = """You check an automatic extraction of items from customer reviews of {subject}.

Each review was tagged with themes. Under each theme, an item is something specific within the
theme's topic that the review singles out: a named thing (a dish, a product part, a feature, a room)
or a specific part of the topic (the hostess, reservations, load time). The theme itself in other
words ("dessert" under Desserts, "service" under a theme about service), a verdict ("overall"), and
anything outside the theme's topic are not items.

For each pair of a review and a theme you are given the topics a person labelled by hand, and the
items an extraction found. Judge:
- each labelled topic: `general` is true when it only names the theme in general (or is a verdict),
  false when it names something specific within the theme. When the theme is itself one thing (a
  single dish, feature or product), a topic naming that thing, in any wording or with its usual
  description ("mac and cheese" or "macaroni and cheese" under Mac and cheese), is the theme in
  general; a variety or part of it the review singles out is an item; `item` is the number of the extracted item
  that names the same thing, in any wording, or null. A broader or narrower thing is not the same
  ("cake" is not "pineapple cake" when the review names several cakes; it is when the review names
  only that one).
- each extracted item: `restates` is true when it only names the theme itself in other words (the
  theme's subject, or, when the theme is one thing, that thing in any wording), false when it names
  something narrower (a part, a variety, one of several things the theme covers). `valid` is true
  when it is something the review names within that theme's topic, whether or not the person labelled
  it, restatements included; false when it is a verdict or quality with no thing named, falls outside
  the theme's topic, is a person's name, or isn't in the review. Give a short `reason` when it is
  false."""


class TopicJudgement(BaseModel):
    topic: int = Field(description="The labelled topic's number within the pair")
    general: bool
    item: int | None = Field(description="The number of the extracted item naming the same thing, or null")


class ItemJudgement(BaseModel):
    item: int = Field(description="The extracted item's number within the pair")
    restates: bool = Field(description="True when it only names the theme itself in other words")
    valid: bool
    reason: str | None = Field(description="Why it isn't an item of this theme, when valid is false")


class PairJudgement(BaseModel):
    pair: int
    topics: list[TopicJudgement]
    items: list[ItemJudgement]


class BatchJudgement(BaseModel):
    pairs: list[PairJudgement]


def batch_message(pairs: list[Pair], texts: dict[int, str]) -> str:
    blocks, last_review = [], None
    for pair in pairs:
        if pair.review_id != last_review:
            blocks.append(f"Review {pair.review_id}:\n{texts[pair.review_id]}")
            last_review = pair.review_id
        labelled = "; ".join(f"({n}) {t.topic} ({t.sentiment})" for n, t in enumerate(pair.labelled, 1)) or "none"
        extracted = "; ".join(f"({n}) {i['name']} ({i['sentiment']})" for n, i in enumerate(pair.extracted, 1)) or "none"
        blocks.append(
            f"[Pair {pair.number}] review {pair.review_id}, theme {pair.theme}: {pair.description}\n"
            f"Labelled topics: {labelled}\nExtracted items: {extracted}"
        )
    return "\n\n".join(blocks)


async def judge_batch(
    client: AsyncAnthropic, subject: str, pairs: list[Pair], texts: dict[int, str], usage: discover.TokenUsage
) -> dict[int, PairJudgement]:
    by_number = {pair.number: pair for pair in pairs}

    def check(answer: BaseModel) -> None:
        assert isinstance(answer, BatchJudgement)
        given = [item.pair for item in answer.pairs]
        if sorted(given) != sorted(by_number):
            raise ValueError(f"Judge each pair exactly once: pairs {', '.join(map(str, sorted(by_number)))}.")
        for judged in answer.pairs:
            pair = by_number[judged.pair]
            cb.check_numbers([t.topic for t in judged.topics], len(pair.labelled), f"topic of pair {pair.number}", True)
            cb.check_numbers([i.item for i in judged.items], len(pair.extracted), f"item of pair {pair.number}", True)
            matched = [t.item for t in judged.topics if t.item is not None]
            cb.check_numbers(matched, len(pair.extracted), f"matched item of pair {pair.number}", False)

    answer = await cb.ask(client, JUDGE_SYSTEM.format(subject=subject), batch_message(pairs, texts),
                          BatchJudgement, check, usage)
    assert isinstance(answer, BatchJudgement)
    return {judged.pair: judged for judged in answer.pairs}


async def judgement_for(study: Study, report_path: Path, key: dict, rejudge: bool) -> tuple[list[Pair], dict[int, dict]]:
    """The pairs and their saved judgement if it still fits the report and the key, else a new one."""
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if report["entity"]["id"] != study.entity_id:
        raise SystemExit(f"{report_path.name} is a report on entity {report['entity']['id']}, not {study.name}.")
    pairs, texts = shared_pairs(report, key)
    fingerprint = [[p.review_id, p.theme, [[t.topic, t.sentiment] for t in p.labelled], p.extracted] for p in pairs]
    saved_path = JUDGEMENT_DIR / f"items_{report_path.stem}.json"
    if saved_path.exists() and not rejudge:
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        if saved["pairs"] == fingerprint:
            return pairs, {int(number): judged for number, judged in saved["judgements"].items()}
        print(f"  {saved_path.name} was judged on other pairs; judging again")
    client = AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value())
    usage = discover.TokenUsage()
    batches: list[list[Pair]] = []
    for pair in pairs:
        reviews = {p.review_id for p in batches[-1]} if batches else set()
        if not batches or (pair.review_id not in reviews and len(reviews) >= REVIEWS_PER_REQUEST):
            batches.append([])
        batches[-1].append(pair)
    semaphore = asyncio.Semaphore(3)

    async def one(batch: list[Pair]) -> dict[int, PairJudgement]:
        async with semaphore:
            return await judge_batch(client, study.subject, batch, texts, usage)

    judgements: dict[int, dict] = {}
    for result in await asyncio.gather(*(one(batch) for batch in batches)):
        judgements.update({number: judged.model_dump() for number, judged in result.items()})
    JUDGEMENT_DIR.mkdir(exist_ok=True)
    saved_path.write_text(json.dumps({
        "report": report_path.name, "prompt_version": report.get("prompt_version"), "model": MODEL,
        "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
        "pairs": fingerprint, "judgements": judgements,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  judged by {MODEL} ({usage.input_tokens} input / {usage.output_tokens} output tokens), saved to "
          f"{saved_path.relative_to(HERE.parent)}")
    return pairs, judgements


@dataclass
class ItemScore:
    report: str
    prompt_version: int | None
    pairs: int = 0
    labelled_items: int = 0
    general_topics: int = 0
    found: int = 0
    extracted: int = 0
    matched: int = 0  # extracted items matching a labelled item
    valid: int = 0  # extracted items judged real items (matched or not), restatements included
    restating: int = 0  # valid items that only name the theme itself, for grouping to set aside
    sentiment: Counter = field(default_factory=Counter)  # (labelled, extracted) of matches
    misses: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    reasons: Counter = field(default_factory=Counter)


def score_pairs(name: str, prompt_version: int | None, pairs: list[Pair], judgements: dict[int, dict]) -> ItemScore:
    result = ItemScore(name, prompt_version, pairs=len(pairs))
    for pair in pairs:
        judged = judgements[pair.number]
        matched_items = set()
        for topic in judged["topics"]:
            labelled = pair.labelled[topic["topic"] - 1]
            if topic["general"]:
                result.general_topics += 1
                continue
            result.labelled_items += 1
            if topic["item"] is not None:
                result.found += 1
                matched_items.add(topic["item"])
                given = pair.extracted[topic["item"] - 1]
                result.sentiment[(labelled.sentiment, given["sentiment"])] += 1
            else:
                result.misses.append(f"review {pair.review_id}, {pair.theme}: {labelled.topic} ({labelled.sentiment})"
                                     f"; extracted: {', '.join(i['name'] for i in pair.extracted) or 'none'}")
        for item in judged["items"]:
            result.extracted += 1
            given = pair.extracted[item["item"] - 1]
            if item["item"] in matched_items:
                result.matched += 1
            if item["valid"]:
                result.valid += 1
                # Judgements made before restatements were recorded (prompt v1, v2) have no such field.
                result.restating += bool(item.get("restates"))
            else:
                reason = (item.get("reason") or "").strip()
                result.reasons[reason.split(";")[0][:60]] += 1
                result.rejected.append(f"review {pair.review_id}, {pair.theme}: {given['name']} ({reason})")
    return result


def percent(part: int, whole: int) -> str:
    return f"{100 * part / whole:.0f}%" if whole else "-"


def print_score(result: ItemScore, show: int) -> None:
    agreed = sum(count for (labelled, given), count in result.sentiment.items() if labelled == given)
    found_total = sum(result.sentiment.values())
    print(f"\n{result.report} (prompt v{result.prompt_version}): {result.pairs} review-theme pairs")
    print(f"  labelled items found:  {result.found} of {result.labelled_items} ({percent(result.found, result.labelled_items)})"
          f"   [{result.general_topics} labelled topics only name the theme]")
    print(f"  extracted items valid: {result.valid} of {result.extracted} ({percent(result.valid, result.extracted)});"
          f" matching a labelled item: {result.matched} ({percent(result.matched, result.extracted)});"
          f" only restating the theme: {result.restating} ({percent(result.restating, result.extracted)})")
    print(f"  sentiment agrees:      {agreed} of {found_total} ({percent(agreed, found_total)})")
    if result.reasons:
        print("  rejected: " + "; ".join(f"{reason or '?'} ({count})" for reason, count in result.reasons.most_common(6)))
    for title, rows in (("Missed", result.misses), ("Rejected", result.rejected)):
        if show and rows:
            print(f"  {title} (first {min(show, len(rows))} of {len(rows)}):")
            for row in rows[:show]:
                print(f"    {row}")


async def score(study: Study, report_paths: list[Path], set_name: str, show: int, rejudge: bool) -> None:
    key = read_key_topics(key_path(study, set_name))
    for path in report_paths:
        pairs, judgements = await judgement_for(study, path, key, rejudge)
        report = json.loads(path.read_text(encoding="utf-8"))
        print_score(score_pairs(path.name, report.get("prompt_version"), pairs, judgements), show)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Score item extraction against the hand labels.")
    parser.add_argument("--study", choices=sorted(STUDIES), default="cochon")
    commands = parser.add_subparsers(dest="command", required=True)
    scoring = commands.add_parser("score", help="score dry-run reports (src/items/*.json)")
    scoring.add_argument("reports", nargs="+", type=Path)
    scoring.add_argument("--set", default="dev")
    scoring.add_argument("--show", type=int, default=0, help="list this many misses and rejected items")
    scoring.add_argument("--rejudge", action="store_true", help="judge again even if a saved judgement fits")
    args = parser.parse_args()
    if args.set != "dev":
        parser.error("Items are scored on the development sets only; the test sets are spent.")
    asyncio.run(score(STUDIES[args.study], args.reports, args.set, args.show, args.rejudge))


if __name__ == "__main__":
    main()
