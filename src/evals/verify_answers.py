"""Score the answer check (verify_answer.py) against hand-labelled chat answers, offline.

    python evals/verify_answers.py [--model M ...] [--set evals/verify_set.json] | --rescore REPORT

Each item of the set is an answer from a saved chat eval report (src/chat_reports/), with the
sentences found faulty by hand (none for an answer that holds up). The check is run on the saved
answer as if it were a draft, with the turn's saved tool results, the earlier turns, what was on
screen and the overview rebuilt from the database (the data hasn't changed since), so no chat calls
are made. Scores per model:
- recall: labelled faults the check flags (a flagged sentence that contains, or is contained in, the
  labelled one), overall and by kind;
- flags on clean answers, and flags in faulty answers that match no label: printed to read by hand,
  since a label set is never complete;
- cost and seconds per answer.
The full results go to src/chat_reports/verify_<time>.json. Calls the API.
"""
import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from chat import build_context, configured_client, describe_page  # noqa: E402
from chat_questions import CASES, REPORTS  # noqa: E402
from database import async_session_maker, engine  # noqa: E402
from embeddings import configured_embedder  # noqa: E402
from models import Entity  # noqa: E402
from verify_answer import CheckOutcome, Problem, check_answer, plain  # noqa: E402

DEFAULT_SET = Path(__file__).parent / "verify_set.json"
CONCURRENCY = 3


def matches(flagged: str, labelled: str) -> bool:
    first, second = plain(flagged).rstrip("."), plain(labelled).rstrip(".")
    return bool(first and second) and (first in second or second in first)


async def contexts(entity_ids: set[int]) -> dict[int, tuple[str, dict | None, Entity]]:
    """Each entity's overview, its main rating scale and the entity, built as the chat builds them."""
    built = {}
    async with async_session_maker() as db:
        for entity_id in entity_ids:
            entity = await db.get(Entity, entity_id)
            overview, context = await build_context(db, entity, configured_embedder())
            built[entity_id] = (overview, context.rating_scale, entity)
    return built


def score(model: str, items: list[dict], results: list[tuple[dict, CheckOutcome]]) -> dict:
    """Print one model's scores against the labels, and return them with every answer's check."""
    found, kinds_total, kinds_found = 0, Counter(), Counter()
    unmatched, clean_flags, rows = [], [], []
    for item, outcome in results:
        where = f"{item['report']} case {item['case']} turn {item['turn']}"
        for fault in item["faults"]:
            kinds_total[fault["kind"]] += 1
            if any(matches(problem.sentence, fault["sentence"]) for problem in outcome.problems):
                found += 1
                kinds_found[fault["kind"]] += 1
        for problem in outcome.problems:
            if not any(matches(problem.sentence, fault["sentence"]) for fault in item["faults"]):
                (unmatched if item["faults"] else clean_flags).append((where, problem))
        rows.append({**item, "check": outcome.as_record()})
    labelled = sum(kinds_total.values())
    cost = sum(outcome.cost for _, outcome in results)
    seconds = sorted(outcome.seconds for _, outcome in results)
    print(f"\n=== {model}: {found} of {labelled} labelled faults found; "
          f"{len(clean_flags)} flags on {sum(not item['faults'] for item in items)} clean answers; "
          f"{len(unmatched)} other flags in faulty answers. ${cost:.2f}, median {seconds[len(seconds) // 2]:.0f} s.")
    for kind, total in kinds_total.most_common():
        print(f"  {kinds_found[kind]}/{total} {kind}")
    for label, flagged in (("ON A CLEAN ANSWER", clean_flags), ("NOT LABELLED", unmatched)):
        for where, problem in flagged:
            print(f"  [{label}] {where}: {problem.sentence[:110]!r} ({problem.kind.value}): {problem.what_is_wrong[:160]}")
    for _, outcome in results:
        if outcome.error:
            print(f"  error: {outcome.error}")
    return {
        "found": found, "labelled": labelled, "clean_flags": len(clean_flags), "other_flags": len(unmatched),
        "cost_usd": round(cost, 4), "results": rows,
    }


def rescore(saved: Path, set_path: Path) -> None:
    """Score a saved run's checks against the current labels, without asking the model again."""
    items = json.loads(set_path.read_text(encoding="utf-8"))
    for model, scored in json.loads(saved.read_text(encoding="utf-8"))["models"].items():
        checks = {(row["report"], row["case"], row["turn"]): row["check"] for row in scored["results"]}
        results = []
        for item in items:
            check = checks.get((item["report"], item["case"], item["turn"]))
            if check is None:
                continue
            outcome = CheckOutcome(
                problems=[Problem.model_validate(problem) for problem in check["problems"]], model=check["model"],
                input_tokens=check["input_tokens"], output_tokens=check["output_tokens"], seconds=check["seconds"],
                error=check["error"],
            )
            results.append((item, outcome))
        score(model, [item for item, _ in results], results)


async def run(models: list[str], set_path: Path) -> None:
    items = json.loads(set_path.read_text(encoding="utf-8"))
    reports = {
        report: json.loads((REPORTS / f"chat_eval_{report}.json").read_text(encoding="utf-8"))
        for report in {item["report"] for item in items}
    }
    built = await contexts({CASES[item["case"] - 1].entity_id for item in items})
    screens = {}
    async with async_session_maker() as db:
        for item in items:
            case = CASES[item["case"] - 1]
            last = item["turn"] == len(case.questions)
            _, scale, entity = built[case.entity_id]
            screens[item["case"], item["turn"]] = await describe_page(db, entity, case.page if last else None, scale)
    client = configured_client()
    semaphore = asyncio.Semaphore(CONCURRENCY)
    output = {"set": str(set_path), "models": {}}

    async def check(item, model):
        case = CASES[item["case"] - 1]
        turns = reports[item["report"]][item["case"] - 1]["turns"]
        turn = turns[item["turn"] - 1]
        earlier = [(past["question"], past["answer"]) for past in turns[:item["turn"] - 1]]
        async with semaphore:
            outcome = await check_answer(
                client, model, turn["question"], screens[item["case"], item["turn"]], built[case.entity_id][0],
                turn["tool_results"], turn["answer"], earlier,
                [call for call in turn["tool_calls"] if not call["error"]],
                # The eval asked on the day its report is named for.
                f"{item['report'][:4]}-{item['report'][4:6]}-{item['report'][6:8]}",
            )
        return item, outcome

    try:
        for model in models:
            results = await asyncio.gather(*(check(item, model) for item in items))
            output["models"][model] = score(model, items, results)
    finally:
        await engine.dispose()
    path = REPORTS / f"verify_{datetime.now():%Y%m%d_%H%M%S}.json"
    path.write_text(json.dumps(output, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(f"\nReport: {path}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Score the answer check against hand-labelled answers.")
    parser.add_argument("--model", action="append", help="a model to score (repeatable)")
    parser.add_argument("--set", type=Path, default=DEFAULT_SET, help="the labelled set")
    parser.add_argument("--rescore", type=Path, help="score a saved run (verify_*.json) against the current labels")
    args = parser.parse_args()
    if args.rescore:
        rescore(args.rescore, args.set)
    else:
        asyncio.run(run(args.model or ["claude-haiku-5-5", "claude-sonnet-5-5"], args.set))
