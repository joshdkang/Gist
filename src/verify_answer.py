"""The check of a chat answer's draft against what it was written from, before the user sees it.

The chat model writes from the overview and its tool results, and some sentences say more than
those support: a claim about a group of themes nothing counted, what the reviews read say taken for
a larger set, a statement its own figures contradict. Twenty prompt versions held back many such
faults but left these, and each new rule caused a fault of its own (see "Verifying chat answers" in
docs/decisions.md). So a second request reads the draft with every source and lists the sentences it
can show are wrong, each with the evidence; chat.py has the chat model correct those sentences.

The request uses structured output (a JSON schema from the Pydantic model) like the analysis steps.
"""
import enum
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from anthropic import AsyncAnthropic, transform_schema
from pydantic import BaseModel, ValidationError

PROMPT_VERSION = 3  # see docs/decisions.md
MAX_OUTPUT_TOKENS = 4000

# Dollars per million tokens: input, output.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
}


class ProblemKind(enum.StrEnum):
    NUMBER = "number not in the sources"
    GROUP = "group of themes nothing counted"
    READ_FOR_SET = "reviews read taken for a larger set"
    WRONG_MEASURE = "count used for what it doesn't measure"
    RANKING = "ranking, only or most the figures contradict"
    JUDGEMENT = "judgement word its numbers contradict"
    SERIES = "series statement a period contradicts"
    SELF_CONTRADICTION = "contradicts another sentence"
    OUTSIDE = "claim from outside the sources"


class Problem(BaseModel):
    sentence: str
    kind: ProblemKind
    what_is_wrong: str
    evidence: str


class Verification(BaseModel):
    problems: list[Problem]


SYSTEM = """\
You check a draft answer before it is shown to a user. The answer is about the reviews of one thing \
(a product, an app, a place, a service) and was written by an assistant from two sources only: the \
overview of the reviews' themes, and the results of the tools it called. You get the question, \
what the user had on screen, both sources and the draft. Each tool result comes after the call that \
made it, the tool's name and input: the input says what the result covers (a search's words, a sort, \
a rating or period filter, reviews left out of a list). List every sentence of the draft that the \
sources show is wrong or don't support, with the evidence. List nothing else.

Look for these problems:
- A number that isn't in the sources, and isn't a comparison or difference of numbers that are.
- A claim about a group of themes (a category such as "the delivery themes", "account problems", \
"the accessories") that no source counted, when the themes' own figures in the sources don't bear it \
out. If the overview shows it plainly (every theme in the group is mostly negative, say), it is \
supported.
- What the reviews the assistant read say, stated for a larger set it didn't read or count: the \
reasons a whole theme's or a filter's reviews are negative, drawn from the few reviews returned.
- A count used for something it doesn't measure: a count of reviews with both praise and complaint \
across all their themes, offered as reviews that praise one particular thing.
- "Only", "the one", "the most", "the highest", "most of" or a ranking that the figures contradict, \
including a ranking given in an order the tool didn't give.
- A judgement word its own numbers contradict: "comes close" for a third of the size, "a narrow \
band" for a range of 30 points, "common" for 2% of reviews.
- A statement about a series (a range over several years, a peak, "every year", a rise or fall) \
that a period in the tool's rows contradicts, a band whose years don't match its figures, or a \
series summed up without a high or low the result's range fields name.
- A sentence that contradicts another sentence or figure in the draft.
- A claim from outside the sources: world events, causes, or facts about the business that no \
review or count gives.

Don't list: wording, style, length or order; a claim the sources support even if the draft gives \
no count for it; what the quoted reviews say (citations are checked separately); a figure the \
draft gives as untested or as possibly chance; anything you can't point to evidence against. When \
the draft holds up, return no problems.

For each problem give the sentence exactly as it is in the draft, its kind, what is wrong in one \
sentence, and the evidence: the figures or rows from the sources, quoted.
"""


@dataclass
class CheckOutcome:
    problems: list[Problem] = field(default_factory=list)
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    error: str | None = None

    @property
    def cost(self) -> float:
        input_price, output_price = PRICES[self.model]
        return (self.input_tokens * input_price + self.output_tokens * output_price) / 1_000_000

    def as_record(self) -> dict[str, Any]:
        return {
            "model": self.model, "prompt_version": PROMPT_VERSION,
            "problems": [problem.model_dump(mode="json") for problem in self.problems],
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
            "cost_usd": round(self.cost, 6), "seconds": round(self.seconds, 1), "error": self.error,
        }


def plain(text: str) -> str:
    """Text without markdown emphasis, list marks, citations or extra spacing, to compare sentences."""
    text = re.sub(r"\[r:\d+\]|\*\*|__|`", "", text)
    text = re.sub(r"(?m)^\s*(?:[-*]|\d+\.)\s+", "", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def in_draft(sentence: str, draft: str) -> bool:
    """Whether the quoted sentence is in the draft, whatever its emphasis, list marks or spacing."""
    quoted = plain(sentence).rstrip(".")
    return bool(quoted) and quoted in plain(draft)


def check_message(
    question: str, on_screen: str, overview: str, results: list[str], draft: str,
    earlier: list[tuple[str, str]] = (), calls: list[dict] | None = None, today: str = "",
) -> str:
    """The check's request. `calls` are the calls that produced the results, one for one (the
    successful ones: a failed call has no result): with them each result is labelled with its tool
    and input, so the check knows that a second list left a review out, or that a search was sorted
    by rating (two false alarms in the first eval runs came from not knowing)."""
    parts = []
    if earlier:
        parts.append("Earlier in the conversation (context; its figures may be repeated):\n" + "\n\n".join(
            f"Q: {past_question}\nA: {past_answer}" for past_question, past_answer in earlier
        ))
    parts.append(f"Question: {question}")
    if today:
        # The assistant gets the date with the question; without it, the check took a date the
        # draft named for one in no source.
        parts.append(f"Today's date, given to the assistant with the question: {today}")
    if on_screen:
        parts.append(f"On screen: {on_screen}")
    parts.append(f"Overview:\n{overview}")
    if results:
        labels = (
            [f"{call['name']}({json.dumps(call['input'], ensure_ascii=False)})" for call in calls]
            if calls is not None and len(calls) == len(results) else [""] * len(results)
        )
        parts.append("Tool results, in the order they were called, each after its call:\n" + "\n\n".join(
            f"[{number}] {label}\n{result}" if label else f"[{number}] {result}"
            for number, (label, result) in enumerate(zip(labels, results), 1)
        ))
    else:
        parts.append("Tool results: none (the draft was written from the overview).")
    parts.append(f"Draft:\n{draft}")
    return "\n\n".join(parts)


async def check_answer(
    client: AsyncAnthropic,
    model: str,
    question: str,
    on_screen: str,
    overview: str,
    results: list[str],
    draft: str,
    earlier: list[tuple[str, str]] = (),
    calls: list[dict] | None = None,
    today: str = "",
) -> CheckOutcome:
    """The draft's problems. Never raises for a bad answer: the error is recorded and the problems
    are empty, so the caller shows the draft unchecked."""
    outcome = CheckOutcome(model=model)
    started = time.monotonic()
    request: dict[str, Any] = dict(
        model=model,
        max_tokens=MAX_OUTPUT_TOKENS,
        system=SYSTEM,
        messages=[{"role": "user", "content": check_message(question, on_screen, overview, results, draft, earlier, calls, today)}],
        output_config={"format": {"type": "json_schema", "schema": transform_schema(Verification)}},
    )
    if "sonnet" in model or "opus" in model:
        request["thinking"] = {"type": "adaptive"}
    response = await client.messages.create(**request)
    outcome.input_tokens = response.usage.input_tokens or 0
    outcome.output_tokens = response.usage.output_tokens or 0
    outcome.seconds = time.monotonic() - started
    try:
        text = next(block.text for block in response.content if block.type == "text")
        verification = Verification.model_validate_json(text)
    except (StopIteration, ValidationError) as error:
        outcome.error = f"unreadable check: {type(error).__name__}"
        return outcome
    # A sentence the draft doesn't contain can't be corrected; keep only real ones.
    outcome.problems = [problem for problem in verification.problems if in_draft(problem.sentence, draft)]
    dropped = len(verification.problems) - len(outcome.problems)
    if dropped:
        outcome.error = f"{dropped} problems quoted a sentence not in the draft"
    return outcome
