"""The chat assistant (chat.py, chat_tools.py, routers/chat.py) with a scripted model.

The model is replaced by ScriptedClient, which plays back a list of responses (text and tool calls)
and records every request, so these tests cover the loop, the tools against the seeded results,
citations, history, limits, access and feedback without calling the API.
"""
import asyncio
import copy
import json
import types
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

import config
from chat import PRICES, keep_citations
from embeddings import get_embedder
from main import app
from models import ChatConversation, ChatMessage, ChatRole, ChatStatus
from routers.chat import get_chat_client

USAGE = dict(input_tokens=1000, output_tokens=100, cache_creation_input_tokens=200, cache_read_input_tokens=500)


def text(value: str):
    return ("text", value)


def tool(name: str, **arguments):
    return ("tool", name, arguments)


class ScriptedStream:
    def __init__(self, blocks, stop_reason, fail_with=None):
        self.blocks, self.stop_reason, self.fail_with = blocks, stop_reason, fail_with

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        return self.events()

    async def events(self):
        for block in self.blocks:
            if block[0] == "text":
                words = block[1].split(" ")
                for index, word in enumerate(words):
                    yield types.SimpleNamespace(type="text", text=word if index == len(words) - 1 else word + " ")
        if self.fail_with is not None:
            raise self.fail_with

    async def get_final_message(self):
        content = []
        for index, block in enumerate(self.blocks):
            if block[0] == "text":
                content.append(types.SimpleNamespace(type="text", text=block[1]))
            else:
                content.append(types.SimpleNamespace(type="tool_use", id=f"call{index}", name=block[1], input=block[2]))
        has_tool = any(block[0] == "tool" for block in self.blocks)
        stop = self.stop_reason or ("tool_use" if has_tool else "end_turn")
        return types.SimpleNamespace(content=content, stop_reason=stop, usage=types.SimpleNamespace(**USAGE))


class ScriptedClient:
    """Each response is a list of blocks, optionally with a stop reason: (blocks, "refusal")."""

    def __init__(self, *responses, fail_with=None, checks=()):
        self.responses = list(responses)
        self.requests: list[dict] = []
        self.fail_with = fail_with
        self.messages = self
        # The answer check's replies, in turn: a list of problems, or an exception to raise.
        self.checks = list(checks)
        self.check_requests: list[dict] = []

    async def create(self, **request):
        self.check_requests.append(request)
        reply = self.checks.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text=json.dumps({"problems": reply}))],
            usage=types.SimpleNamespace(input_tokens=20_000, output_tokens=200),
        )

    def stream(self, **request):
        self.requests.append(copy.deepcopy({key: value for key, value in request.items()}))
        response = self.responses.pop(0)
        blocks, stop_reason = response if isinstance(response, tuple) else (response, None)
        fail = self.fail_with if not self.responses else None
        return ScriptedStream(blocks, stop_reason, fail)


@pytest.fixture
def chat_setup(monkeypatch):
    """No embedder (so nothing reaches Voyage) and a ceiling the real database's spend can't reach."""
    monkeypatch.setattr(config.settings, "chat_daily_spend_ceiling_usd", 1e9)
    # The answer check holds the text back; the tests of the loop see it stream (the check's own
    # tests turn it on).
    monkeypatch.setattr(config.settings, "chat_verify", False)
    app.dependency_overrides[get_embedder] = lambda: None

    def use(client: ScriptedClient) -> ScriptedClient:
        app.dependency_overrides[get_chat_client] = lambda: client
        return client

    yield use
    app.dependency_overrides.pop(get_embedder, None)
    app.dependency_overrides.pop(get_chat_client, None)


def events_of(response) -> list[tuple[str, dict]]:
    events = []
    for chunk in response.text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in chunk.split("\n"))
        events.append((lines["event"], json.loads(lines["data"])))
    return events


async def ask(call, entity_id, question="What do people say about the service?", **kwargs):
    body = {"question": question, **kwargs}
    return await call("POST", f"/entities/{entity_id}/chat", json=body)


async def test_an_answer_streams_runs_tools_and_keeps_only_citations_of_reviews_it_was_shown(call, db, seeded, chat_setup):
    newest_service = seeded.review_ids[29]   # theme_reviews falls back to newest without embeddings
    never_shown = seeded.review_ids[0]
    client = chat_setup(ScriptedClient(
        [tool("theme_reviews", theme_id=seeded.service.id, limit=6)],
        [text(f"Service comes up most [r:{newest_service}] and [r:{never_shown}].")],
    ))
    response = await ask(call, seeded.entity_id)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    events = events_of(response)
    names = [name for name, _ in events]
    assert names[0] == "conversation" and names[1] == "tool" and names[-1] == "done"
    assert events[1][1] == {"name": "theme_reviews", "label": "Reading reviews"}
    streamed = "".join(data["delta"] for name, data in events if name == "text")
    assert f"[r:{never_shown}]" in streamed            # streamed as written...
    done = events[-1][1]
    assert f"[r:{newest_service}]" in done["content"] and f"[r:{never_shown}]" not in done["content"]  # ...saved without it
    assert [citation["id"] for citation in done["citations"]] == [newest_service]

    # The tool ran against the seeded results, and the result went back to the model.
    shown = json.loads(client.requests[1]["messages"][-1]["content"][0]["content"])
    assert [review["id"] for review in shown["reviews"]] == [seeded.review_ids[index] for index in range(29, 23, -1)]
    # The system prompt carries the overview, with a cache breakpoint; so does the newest message.
    system = client.requests[0]["system"]
    assert "Service" in system[-1]["text"] and system[-1]["cache_control"] == {"type": "ephemeral"}
    # Sentiment counts are named, not given in a fixed order the model could misread.
    assert "positive " in system[-1]["text"] and ", negative " in system[-1]["text"]
    assert client.requests[0]["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}

    answer = await db.get(ChatMessage, done["message_id"])
    rounds = 2
    prices = PRICES[answer.model]
    expected = (rounds * (1000 * prices.input + 100 * prices.output + 200 * prices.cache_write + 500 * prices.cache_read)) / 1e6
    assert answer.status == ChatStatus.COMPLETE and answer.cited_review_ids == [newest_service]
    assert answer.input_tokens == 2000 and answer.output_tokens == 200 and answer.cost_usd == Decimal(str(round(expected, 6)))
    assert answer.tool_calls == [{"name": "theme_reviews", "input": {"theme_id": seeded.service.id, "limit": 6}, "error": False}]
    assert "Removed citations" in answer.notes and answer.error is None


async def test_a_follow_up_sends_the_earlier_turns(call, seeded, chat_setup):
    first = chat_setup(ScriptedClient([text("Service is the biggest theme.")]))
    conversation_id = events_of(await ask(call, seeded.entity_id))[0][1]["id"]
    assert len(first.requests[0]["messages"]) == 1
    second = chat_setup(ScriptedClient([text("Mostly positive.")]))
    events = events_of(await ask(call, seeded.entity_id, "And its sentiment?", conversation_id=conversation_id))
    assert events[0][1]["id"] == conversation_id
    sent = second.requests[0]["messages"]
    assert [message["role"] for message in sent] == ["user", "assistant", "user"]
    assert sent[1]["content"] == "Service is the biggest theme."

    saved = (await call("GET", f"/entities/{seeded.entity_id}/chat")).json()
    assert saved["id"] == conversation_id
    assert [(message["role"], message["content"]) for message in saved["messages"]] == [
        ("user", "What do people say about the service?"), ("assistant", "Service is the biggest theme."),
        ("user", "And its sentiment?"), ("assistant", "Mostly positive."),
    ]


async def test_text_written_before_a_tool_call_is_discarded(call, db, seeded, chat_setup):
    chat_setup(ScriptedClient(
        [text("Let me look at the reviews."), tool("list_themes")],
        [text("Service is the biggest theme.")],
    ))
    events = events_of(await ask(call, seeded.entity_id))
    names = [name for name, _ in events]
    # The planning text streams, then is withdrawn before the tool starts; the answer follows.
    discard = names.index("discard")
    assert names[discard + 1] == "tool" and set(names[1:discard]) == {"text"}
    after = "".join(data["delta"] for name, data in events[discard:] if name == "text")
    assert after == "Service is the biggest theme."
    done = events[-1][1]
    assert done["content"] == "Service is the biggest theme."
    assert (await db.get(ChatMessage, done["message_id"])).content == "Service is the biggest theme."


async def test_count_reviews_counts_a_topic_over_time_with_its_ratings(call, seeded, chat_setup):
    client = chat_setup(ScriptedClient(
        [tool("count_reviews", q="Seed", interval="year"),
         tool("count_reviews", theme_ids=[seeded.service.id], sentiment=["negative"]),
         tool("count_reviews", rating=["1"]),
         tool("count_reviews", q="Seed", search_mode="meaning"),
         tool("count_reviews", sentiment=["negative"])],
        [text("Done.")],
    ))
    await ask(call, seeded.entity_id)
    results = client.requests[1]["messages"][-1]["content"]
    everything, negative, one_star, by_meaning = [json.loads(result["content"]) for result in results[:4]]
    page = (await call("GET", f"/entities/{seeded.entity_id}/reviews/facets", params={"q": "Seed"})).json()
    assert everything["reviews"] == page["total"]
    assert sum(row[1] for row in everything["over_time"]["rows"]) == page["total"]
    assert everything["reviews_by_overall_sentiment"] == page["overall_sentiment"]
    assert everything["ratings"]["average"] == 3.0
    # Service's ten negative reviews, all of which also raise Service; Price has 0, 3, 6 and 9.
    assert negative["reviews"] == 10 and negative["share_pct_of_all_classified"] == "25%"
    raised = {theme["name"]: theme["reviews"] for theme in negative["themes_they_raise"]}
    assert raised["Service"] == 10 and raised["Price"] == 4
    # The rating counts would describe other reviews than the ones chosen, so they are left out.
    assert one_star["reviews"] == 8 and "ratings" not in one_star
    assert sum(row[1] for row in one_star["over_time"]["rows"]) == 8
    assert "words only" in by_meaning["note"]        # no embedder in these tests
    assert results[4]["is_error"] and "needs theme_ids" in results[4]["content"]


async def test_count_reviews_counts_a_group_of_themes_as_one(call, seeded, chat_setup):
    group = [seeded.service.id, seeded.parking.id]
    client = chat_setup(ScriptedClient(
        [tool("count_reviews", theme_ids=group),
         tool("count_reviews", theme_ids=group, match="all"),
         tool("count_reviews", theme_ids=[seeded.service.id])],
        [text("Done.")],
    ))
    await ask(call, seeded.entity_id)
    either, both, service = [json.loads(result["content"]) for result in client.requests[1]["messages"][-1]["content"]]
    facets = f"/entities/{seeded.entity_id}/reviews/facets"
    union = (await call("GET", facets, params={"theme": [str(theme) for theme in group], "match": "any"})).json()
    overlap = (await call("GET", facets, params={"theme": [str(theme) for theme in group], "match": "all"})).json()
    # Service is reviews 0-29 and Parking (with Valet merged in) 20-34: 35 raise either, 10 both,
    # fewer than the 30 + 15 their own counts add up to.
    assert either["reviews"] == union["total"] == 35
    assert both["reviews"] == overlap["total"] == 10
    # Under any, only the chosen themes are listed, each with all its reviews; under all, every theme
    # the selected reviews raise.
    assert {theme["name"]: theme["reviews"] for theme in either["themes_they_raise"]} == {"Service": 30, "Parking": 15}
    assert either["themes_they_raise_covers"] == "the chosen themes only"
    assert "themes_they_raise_covers" not in both and "themes_they_raise_covers" not in service
    assert service["reviews"] == 30


async def test_search_reviews_leaves_reviews_out_of_the_list_and_its_counts(call, seeded, chat_setup):
    client = chat_setup(ScriptedClient([tool("search_reviews", limit=5)], [text("Done.")]))
    await ask(call, seeded.entity_id)
    first = json.loads(client.requests[1]["messages"][-1]["content"][0]["content"])
    newest = [review["id"] for review in first["reviews"]]
    client.responses = [[tool("search_reviews", limit=5, leave_out=newest[:2])], [text("Done.")]]
    await ask(call, seeded.entity_id)
    second = json.loads(client.requests[3]["messages"][-1]["content"][0]["content"])
    ids = [review["id"] for review in second["reviews"]]
    # The list is filled up to its limit with the next reviews, and counts only those it holds.
    assert len(ids) == 5 and ids[:3] == newest[2:]
    assert not set(ids) & set(newest[:2])
    assert second["listed"]["listed"] == 5
    assert second["left_out"] == sorted(newest[:2])
    assert "left_out" not in first


async def test_a_question_says_what_is_on_screen(call, seeded, chat_setup):
    client = chat_setup(ScriptedClient([text("Ok.")], [text("Ok.")], [text("Ok.")]))
    scale = {"type": "numeric", "min": 1, "max": 5}
    page = {
        "view": "theme", "themes": [{"id": seeded.service.id, "sentiments": ["negative"]}],
        "rating": ["1", "2"], "rating_scale": scale, "interval": "year", "period": ["2024-01-01T00:00:00Z"],
        "q": "slow", "search_mode": "words",
    }

    def sent(request: int) -> str:
        return client.requests[request]["messages"][-1]["content"][-1]["text"]

    await ask(call, seeded.entity_id, "Why is this so negative?", page=page)
    for part in (f"Service (id {seeded.service.id}, negative only)", 'ratings: "1", "2"', "2024-01-01", 'search by words: "slow"'):
        assert part in sent(0)
    assert sent(0).endswith("Why is this so negative?")
    # A theme of no such id, and a rating on a scale the tools don't filter by, are left out.
    await ask(call, seeded.entity_id, "And?", page={
        "view": "reviews", "themes": [{"id": 999999999}], "rating": ["9"], "rating_scale": {"type": "numeric", "min": 1, "max": 10}})
    assert "On screen: the list of all reviews." in sent(1)
    await ask(call, seeded.entity_id, "And now?")
    assert "On screen" not in sent(2)
    assert (await ask(call, seeded.entity_id, "Hi?", page={"view": "nowhere"})).status_code == 422
    # The page is per request, so the cached system prompt doesn't change with it.
    assert client.requests[0]["system"] == client.requests[2]["system"]


async def test_a_bad_tool_input_goes_back_as_an_error_and_a_tool_error_is_readable(call, seeded, chat_setup):
    client = chat_setup(ScriptedClient(
        [tool("theme_reviews", theme_id="not a number"), tool("theme_changes", period="1999-01-01")],
        [text("Sorry, I couldn't find that period.")],
    ))
    events = events_of(await ask(call, seeded.entity_id))
    assert events[-1][0] == "done"
    results = client.requests[1]["messages"][-1]["content"]
    assert results[0]["is_error"] and "Invalid input" in results[0]["content"]
    assert results[1]["is_error"] and "No reviews in that period" in results[1]["content"]


async def test_the_tools_return_the_pages_numbers(call, seeded, chat_setup):
    client = chat_setup(ScriptedClient(
        [tool("list_themes"), tool("theme_trend", theme_id=seeded.parking.id, interval="year"),
         tool("theme_ratings"), tool("search_reviews", q="Seed", search_mode="meaning", theme_id=seeded.price.id, limit=3)],
        [text("Done.")],
    ))
    await ask(call, seeded.entity_id)
    results = [json.loads(result["content"]) for result in client.requests[1]["messages"][-1]["content"]]
    listing, trend, ratings, search = results
    page = (await call("GET", f"/entities/{seeded.entity_id}/themes", params={"include_candidates": "true"})).json()
    assert [(theme["id"], theme["reviews"]) for theme in listing["themes"]] == [(theme["id"], theme["review_count"]) for theme in page["themes"]]
    assert [theme["name"] for theme in listing["emerging_topics"]] == ["Parking"]
    # The result says what its counts cover, and leaves out the endpoint's recent window.
    assert listing["counted_reviews"] == page["classified_reviews"]
    assert listing["counted_dates"] == [page["first_review_date"][:10], page["last_review_date"][:10]]
    assert listing["filters"] == {}
    assert all("recent" not in theme for theme in listing["themes"] + listing["emerging_topics"])
    counts = [theme["reviews"] for theme in listing["themes"]]
    assert counts == sorted(counts, reverse=True)
    assert sum(row[1] for row in trend["rows"]) == 15   # Parking with Valet merged in
    assert "share_of_period_range" in trend and "negative_share_range" in trend
    assert ratings["rated_reviews"] == 40
    # The summary counts each side's themes and significant gaps, as the list gives them.
    for label, candidate in (("established_themes", False), ("emerging_topics", True)):
        group = [theme for theme in ratings["themes"] if theme["emerging_topic"] == candidate]
        side = ratings["summary"][label]
        assert side["count"] == len(group)
        lower = [theme for theme in group if theme["average_without"] is not None and theme["average_with"] < theme["average_without"]]
        assert side["rate_lower"]["significant_names"] == [theme["name"] for theme in lower if theme["significant"]]
        assert side["rate_lower"]["themes"] + side["rate_higher"]["themes"] <= len(group)
    # Meaning search without an embedder falls back to words, and says so.
    assert "note" in search and len(search["reviews"]) == 3
    assert all("Price" in review["themes"] for review in search["reviews"])
    # The list comes with its own counts, so the model needn't count it.
    listed = search["listed"]
    assert listed["listed"] == 3
    dates = sorted(review["date"] for review in search["reviews"])
    assert listed["dates"] == [dates[0], dates[-1]]
    assert sum(listed["by_rating"].values()) + listed.get("unrated", 0) == 3
    assert list(listed["by_rating"]) == sorted(listed["by_rating"], key=float, reverse=True)
    # by_theme adds up every theme and sentiment the listed reviews carry.
    expected: dict[str, dict[str, int]] = {}
    for item in search["reviews"]:
        for name, sentiment in item["themes"].items():
            expected.setdefault(name, {}).setdefault(sentiment, 0)
            expected[name][sentiment] += 1
    assert listed["by_theme"] == expected
    # by_overall_sentiment counts each review once, over all its themes.
    counts_by_sentiment = {"only_positive": 0, "only_negative": 0, "positive_and_negative": 0, "neutral_only": 0}
    for item in search["reviews"]:
        sentiments = set(item["themes"].values())
        praise, complaint = bool(sentiments & {"positive", "mixed"}), bool(sentiments & {"negative", "mixed"})
        counts_by_sentiment[("positive_and_negative" if complaint else "only_positive") if praise else ("only_negative" if complaint else "neutral_only")] += 1
    assert listed["by_overall_sentiment"] == counts_by_sentiment
    totals = [sum(counts.values()) for counts in listed["by_theme"].values()]
    assert totals == sorted(totals, reverse=True)


async def test_a_filtered_theme_list_says_which_reviews_it_counts(call, seeded, chat_setup):
    client = chat_setup(ScriptedClient(
        [tool("list_themes", rating=["1", "2"], period=["2021-04-01", "2021-01-01"], interval="quarter", q=" Seed ")],
        [text("Done.")],
    ))
    await ask(call, seeded.entity_id)
    listing = json.loads(client.requests[1]["messages"][-1]["content"][0]["content"])
    assert listing["filters"] == {
        "rating": ["1", "2"], "periods": ["2021-01-01", "2021-04-01"], "interval": "quarter",
        "search": "Seed", "search_mode": "words",
    }
    page = (await call("GET", f"/entities/{seeded.entity_id}/themes", params={
        "rating": ["1", "2"], "rating_scale": json.dumps({"type": "numeric", "min": 1, "max": 5}),
        "period": ["2021-01-01T00:00:00", "2021-04-01T00:00:00"], "interval": "quarter", "q": "Seed",
    })).json()
    assert listing["counted_reviews"] == page["classified_reviews"]
    assert listing["counted_reviews"] > 0
    assert listing["counted_dates"] == [page["first_review_date"][:10], page["last_review_date"][:10]]
    assert "2021-01-01" <= listing["counted_dates"][0] <= listing["counted_dates"][1] < "2021-07-01"


def test_listed_summary_counts_ratings_highest_first_and_the_unrated():
    from types import SimpleNamespace
    from chat_tools import listed_summary

    def review(rating, day_of_month, *themes):
        return SimpleNamespace(
            rating=rating, review_date=datetime(2022, 1, day_of_month, tzinfo=UTC),
            themes=[SimpleNamespace(name=name, sentiment=sentiment) for name, sentiment in themes],
        )

    summary = listed_summary([
        review(3, 17, ("Price", "negative")),
        review(None, 18, ("Service", "negative")),
        review(5, 15, ("Service", "positive"), ("Desserts", "positive")),
        review(2, 5, ("Price", "negative"), ("Service", "neutral")),
        review(5, 8, ("Price", "mixed"), ("Service", "negative")),
        review(4.5, 9, ("Desserts", None)),
    ])
    assert summary == {
        "listed": 6, "dates": ["2022-01-05", "2022-01-18"],
        "by_rating": {"5": 2, "4.5": 1, "3": 1, "2": 1}, "unrated": 1,
        # Most raised first; within a theme, positive, negative, mixed, neutral; a code fallback's null last.
        "by_theme": {
            "Service": {"positive": 1, "negative": 2, "neutral": 1},
            "Price": {"negative": 2, "mixed": 1},
            "Desserts": {"positive": 1, "unknown": 1},
        },
        # Each review once over all its themes: a mixed tag is both; neutral or none is neutral only.
        "by_overall_sentiment": {"only_positive": 1, "only_negative": 3, "positive_and_negative": 1, "neutral_only": 1},
    }
    assert listed_summary([]) == {
        "listed": 0, "dates": None, "by_rating": {}, "by_theme": {},
        "by_overall_sentiment": {"only_positive": 0, "only_negative": 0, "positive_and_negative": 0, "neutral_only": 0},
    }


def test_theme_listed_summary_counts_the_sentiments_for_the_theme():
    from types import SimpleNamespace
    from chat_tools import theme_listed_summary

    def review(rating, day_of_month, sentiment):
        return SimpleNamespace(rating=rating, review_date=datetime(2022, 1, day_of_month, tzinfo=UTC), sentiment=sentiment)

    summary = theme_listed_summary([
        review(1, 3, "negative"), review(1, 9, "negative"), review(2, 4, "positive"),
        review(None, 7, "negative"), review(1, 5, "mixed"), review(1, 6, None),
    ])
    assert summary == {
        "listed": 6, "dates": ["2022-01-03", "2022-01-09"],
        "by_rating": {"2": 1, "1": 4}, "unrated": 1,
        "by_sentiment": {"positive": 1, "negative": 3, "mixed": 1, "unknown": 1},
    }


async def test_theme_reviews_counts_what_it_returns(call, seeded, chat_setup):
    client = chat_setup(ScriptedClient([tool("theme_reviews", theme_id=seeded.service.id, limit=6)], [text("Done.")]))
    await ask(call, seeded.entity_id)
    result = json.loads(client.requests[1]["messages"][-1]["content"][0]["content"])
    sentiments = [review["sentiment"] for review in result["reviews"]]
    assert result["listed"]["listed"] == len(result["reviews"]) == 6
    assert sum(result["listed"]["by_sentiment"].values()) == 6
    assert all(result["listed"]["by_sentiment"][sentiment] == sentiments.count(sentiment) for sentiment in set(sentiments))


async def test_a_refusal_is_saved_as_failed_and_cannot_be_rated(call, db, seeded, chat_setup):
    chat_setup(ScriptedClient(([text("")], "refusal")))
    events = events_of(await ask(call, seeded.entity_id))
    assert events[-1][0] == "error"
    message = await db.get(ChatMessage, events[-1][1]["message_id"])
    assert message.status == ChatStatus.FAILED
    response = await call("PUT", f"/entities/{seeded.entity_id}/chat/messages/{message.id}/feedback", json={"rating": "down"})
    assert response.status_code == 422


async def test_an_answer_cut_off_is_saved_as_interrupted(call, db, seeded, chat_setup):
    chat_setup(ScriptedClient([text("Service is")], fail_with=asyncio.CancelledError()))
    with pytest.raises(BaseException):
        await ask(call, seeded.entity_id)
    answer = await db.scalar(
        select(ChatMessage).join(ChatConversation).where(
            ChatConversation.entity_id == seeded.entity_id, ChatMessage.role == ChatRole.ASSISTANT)
    )
    assert answer.status == ChatStatus.INTERRUPTED and answer.content.startswith("Service is")


async def test_feedback_can_be_given_changed_and_cleared(call, seeded, bob, chat_setup):
    chat_setup(ScriptedClient([text("Answer.")]))
    events = events_of(await ask(call, seeded.entity_id))
    message_id = events[-1][1]["message_id"]
    path = f"/entities/{seeded.entity_id}/chat/messages/{message_id}/feedback"
    up = (await call("PUT", path, json={"rating": "up"})).json()
    assert up == {"message_id": message_id, "feedback": "up", "feedback_comment": None}
    down = (await call("PUT", path, json={"rating": "down", "comment": "  Wrong numbers "})).json()
    assert down["feedback"] == "down" and down["feedback_comment"] == "Wrong numbers"
    saved = (await call("GET", f"/entities/{seeded.entity_id}/chat")).json()
    assert saved["messages"][-1]["feedback"] == "down" and saved["messages"][-1]["feedback_comment"] == "Wrong numbers"
    cleared = (await call("PUT", path, json={"rating": None, "comment": "ignored"})).json()
    assert cleared["feedback"] is None and cleared["feedback_comment"] is None

    question_id = saved["messages"][0]["id"]
    assert (await call("PUT", path.replace(str(message_id), str(question_id)), json={"rating": "up"})).status_code == 422
    assert (await call("PUT", path, json={"rating": "up"}, person=bob)).status_code == 404   # bob can't see alice's entity


async def test_each_user_sees_only_their_own_conversations_on_a_public_entity(call, public_entity, alice, bob, chat_setup):
    chat_setup(ScriptedClient([text("For alice.")], [text("For bob.")]))
    alice_conversation = events_of(await ask(call, public_entity.id))[0][1]["id"]
    events_of(await call("POST", f"/entities/{public_entity.id}/chat", json={"question": "Hi?"}, person=bob))
    bob_view = (await call("GET", f"/entities/{public_entity.id}/chat", person=bob)).json()
    assert bob_view["id"] != alice_conversation and bob_view["messages"][-1]["content"] == "For bob."
    path = f"/entities/{public_entity.id}/chat/{alice_conversation}"
    assert (await call("GET", path, person=bob)).status_code == 404
    assert (await call("DELETE", path, person=bob)).status_code == 404
    response = await call("POST", f"/entities/{public_entity.id}/chat", person=bob,
                          json={"question": "More?", "conversation_id": alice_conversation})
    assert response.status_code == 404
    assert (await call("DELETE", path)).status_code == 204
    assert (await call("GET", path)).status_code == 404
    assert (await call("DELETE", path)).status_code == 404
    response = await call("POST", f"/entities/{public_entity.id}/chat",
                          json={"question": "More?", "conversation_id": alice_conversation})
    assert response.status_code == 404
    latest = (await call("GET", f"/entities/{public_entity.id}/chat")).json()
    assert latest is None or latest["id"] != alice_conversation


async def test_a_private_entity_is_not_found_for_others(call, seeded, bob, chat_setup):
    chat_setup(ScriptedClient())
    response = await call("POST", f"/entities/{seeded.entity_id}/chat", json={"question": "Hi?"}, person=bob)
    assert response.status_code == 404
    assert (await call("GET", f"/entities/{seeded.entity_id}/chat", person=bob)).status_code == 404


async def test_questions_are_limited_per_user_and_spend_is_capped_for_everyone(call, db, seeded, chat_setup, monkeypatch):
    client = chat_setup(ScriptedClient(*[[text("Ok.")] for _ in range(3)]))
    monkeypatch.setattr(config.settings, "chat_questions_per_user_per_day", 2)
    assert (await ask(call, seeded.entity_id)).status_code == 200
    assert (await ask(call, seeded.entity_id)).status_code == 200
    limited = await ask(call, seeded.entity_id)
    assert limited.status_code == 429 and "ask again after" in limited.json()["detail"]
    assert len(client.requests) == 2     # the model was never called for the third

    monkeypatch.setattr(config.settings, "chat_questions_per_user_per_day", 100)
    from routers.chat import spend_today
    monkeypatch.setattr(config.settings, "chat_daily_spend_ceiling_usd", await spend_today(db) + 0.5)
    conversation = await db.scalar(select(ChatConversation).where(ChatConversation.entity_id == seeded.entity_id))
    db.add(ChatMessage(conversation_id=conversation.id, role=ChatRole.ASSISTANT, content="x", cost_usd=Decimal("0.5")))
    await db.commit()
    closed = await ask(call, seeded.entity_id)
    assert closed.status_code == 503 and "tomorrow" in closed.json()["detail"]


async def test_deleting_a_conversation_removes_its_text_but_not_its_count_or_cost(call, db, seeded, chat_setup, monkeypatch):
    chat_setup(ScriptedClient(*[[text("An answer.")] for _ in range(2)]))
    monkeypatch.setattr(config.settings, "chat_questions_per_user_per_day", 2)
    assert (await ask(call, seeded.entity_id)).status_code == 200
    conversation_id = await db.scalar(select(ChatConversation.id).where(ChatConversation.entity_id == seeded.entity_id))
    answer = await db.scalar(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.role == ChatRole.ASSISTANT))
    answer.cost_usd = Decimal("0.25")
    await db.commit()
    from routers.chat import spend_today
    spent = await spend_today(db)

    assert (await call("DELETE", f"/entities/{seeded.entity_id}/chat/{conversation_id}")).status_code == 204
    db.expire_all()
    messages = (await db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conversation_id))).all()
    assert len(messages) == 2 and all(message.content == "" for message in messages)
    assert await spend_today(db) == spent
    assert (await call("GET", f"/entities/{seeded.entity_id}/chat")).json() is None

    assert (await ask(call, seeded.entity_id)).status_code == 200
    assert (await ask(call, seeded.entity_id)).status_code == 429   # the deleted question still counts


async def test_deleting_the_entity_keeps_its_questions_and_cost(call, db, seeded, chat_setup, monkeypatch):
    # Asking on an empty entity of one's own and deleting it must not give the questions or spend back.
    chat_setup(ScriptedClient([text("An answer.")]))
    monkeypatch.setattr(config.settings, "chat_questions_per_user_per_day", 1)
    entity_id = (await call("POST", "/entities", json={"name": "Throwaway"})).json()["id"]
    assert (await ask(call, entity_id)).status_code == 200
    conversation_id = await db.scalar(select(ChatConversation.id).where(ChatConversation.entity_id == entity_id))
    answer = await db.scalar(select(ChatMessage).where(
        ChatMessage.conversation_id == conversation_id, ChatMessage.role == ChatRole.ASSISTANT))
    answer.cost_usd = Decimal("0.25")
    await db.commit()
    from routers.chat import spend_today
    spent = await spend_today(db)

    assert (await call("DELETE", f"/entities/{entity_id}")).status_code == 204
    db.expire_all()
    conversation = await db.get(ChatConversation, conversation_id)
    assert conversation.entity_id is None and conversation.deleted_at is not None
    messages = (await db.scalars(select(ChatMessage).where(ChatMessage.conversation_id == conversation_id))).all()
    assert len(messages) == 2 and all(message.content == "" for message in messages)
    assert await spend_today(db) == spent
    assert (await ask(call, seeded.entity_id)).status_code == 429


async def test_a_blank_or_long_question_is_refused(call, seeded, chat_setup):
    chat_setup(ScriptedClient())
    assert (await ask(call, seeded.entity_id, "   ")).status_code == 422
    assert (await ask(call, seeded.entity_id, "x" * 2001)).status_code == 422


def test_citations_of_reviews_not_shown_are_removed():
    kept, cited, dropped = keep_citations("A [r:1][r:2], B [r:3] and [r:1].", {1, 3})
    assert kept == "A [r:1], B [r:3] and [r:1]." and cited == [1, 3] and dropped == [2]


def test_shares_and_changes_are_rounded_as_the_pages_show_them():
    """The same cases as formatShare and formatChange in the frontend's tests, plus a half, which
    the pages round up and Python's round() would send to the even number."""
    from chat_tools import percent, points

    assert percent(0.2825) == "28%"
    assert percent(0.125) == "13%"
    assert percent(0.003) == "<1% (0.3%)"
    assert percent(0) == "0%"
    assert points(-0.1006) == "−10 pts"
    assert points(0.01) == "+1 pt"
    assert points(0.002) == "+<1 pt"
    assert points(0) == "0 pts"


def test_series_range_names_the_extremes_and_the_periods_left_out():
    from chat_tools import series_range

    points = [
        ("2007-01-01", 0, 10), ("2009-01-01", 5, 96), ("2010-01-01", 7, 141),
        ("2020-01-01", 2, 155), ("2021-01-01", 4, 161), ("2022-01-01", 0, 10),
    ]
    # 5.2% and 4.96% both show as 5%, so both are the high; the two small years are named, not used.
    assert series_range(points) == {
        "low": "1% (2020-01-01)", "high": "5% (2009-01-01, 2010-01-01)",
        "left_out": "2007-01-01, 2022-01-01 (under 20 reviews each)",
    }
    assert series_range([("2021-01-01", 3, 25), ("2022-01-01", 1, 30)]) == {
        "low": "3% (2022-01-01)", "high": "12% (2021-01-01)",
    }
    assert series_range([("2022-01-01", 1, 5)]) is None



def problem(sentence: str, what: str = "The results say otherwise.", evidence: str = "share_of_period 2015: 16%") -> dict:
    return {"sentence": sentence, "kind": "series statement a period contradicts", "what_is_wrong": what, "evidence": evidence}


async def saved_answer(db, events) -> ChatMessage:
    return await db.get(ChatMessage, events[-1][1]["message_id"])


async def test_a_checked_draft_is_shown_only_once_it_holds_up(call, db, seeded, chat_setup, monkeypatch):
    monkeypatch.setattr(config.settings, "chat_verify", True)
    draft = "Service comes up in 30 of the 40 reviews."
    client = chat_setup(ScriptedClient([text(draft)], checks=[[]]))
    events = events_of(await ask(call, seeded.entity_id))
    # Progress lines, then the draft in one piece: never streamed as it was written.
    assert [data["name"] for name, data in events if name == "tool"] == ["draft", "check"]
    assert [data["delta"] for name, data in events if name == "text"] == [draft]
    message = await saved_answer(db, events)
    assert message.content == draft and message.draft is None
    assert message.verification["corrected"] is False and message.verification["problems"] == []
    # The check got the draft and the overview, on the check's model; its cost is in the answer's.
    request = client.check_requests[0]
    assert request["model"] == config.settings.chat_verify_model
    assert draft in request["messages"][0]["content"] and "Overview:" in request["messages"][0]["content"]
    # It knows today's date, as the chat model does (a draft naming it was flagged without).
    assert "Today's date, given to the assistant with the question: " in request["messages"][0]["content"]
    check_cost = Decimal(str(message.verification["cost_usd"]))
    assert check_cost > 0 and message.cost_usd > check_cost


async def test_a_draft_the_check_faults_is_corrected_before_it_is_shown(call, db, seeded, chat_setup, monkeypatch):
    monkeypatch.setattr(config.settings, "chat_verify", True)
    wrong = "The share fell from 13% in 2014 to 16% in 2015."
    draft = f"Service is steady. {wrong}"
    corrected = "Service is steady. The share rose from 13% in 2014 to 16% in 2015."
    client = chat_setup(ScriptedClient([text(draft)], [text(corrected)], checks=[[problem(wrong)]]))
    events = events_of(await ask(call, seeded.entity_id))
    assert [data["name"] for name, data in events if name == "tool"] == ["draft", "check", "revise"]
    assert "".join(data["delta"] for name, data in events if name == "text") == corrected
    message = await saved_answer(db, events)
    assert message.content == corrected and message.draft == draft and message.verification["corrected"] is True
    # Both the model's problem and the code check's finding ("fell" for a rise) went to the correction,
    # which may not call tools, as a reply to the draft.
    correction = client.requests[-1]
    assert correction["tool_choice"] == {"type": "none"}
    request_text = correction["messages"][-1]["content"][-1]["text"]
    assert wrong in request_text and "fell from 13% in 2014 to 16%" in request_text
    assert [finding["finding"] for finding in message.verification["code_findings"]] == ["fell from 13% in 2014 to 16%"]
    assert message.verification["changed_unasked"] == []    # "Service is steady." kept word for word


async def test_a_failed_check_shows_the_draft_and_says_so(call, db, seeded, chat_setup, monkeypatch):
    monkeypatch.setattr(config.settings, "chat_verify", True)
    draft = "Service comes up in 30 of the 40 reviews."
    chat_setup(ScriptedClient([text(draft)], checks=[TimeoutError()]))
    events = events_of(await ask(call, seeded.entity_id))
    assert events[-1][0] == "done" and events[-1][1]["content"] == draft
    message = await saved_answer(db, events)
    assert "The check failed" in message.notes and message.verification["error"].startswith("The check failed")


async def test_a_failed_correction_shows_the_draft(call, db, seeded, chat_setup, monkeypatch):
    monkeypatch.setattr(config.settings, "chat_verify", True)
    wrong = "Service comes up in 31 of the 40 reviews."
    chat_setup(ScriptedClient([text(wrong)], ([text("Partly")], "refusal"), checks=[[problem(wrong)]]))
    events = events_of(await ask(call, seeded.entity_id))
    names = [name for name, _ in events]
    # What the correction streamed is cleared, and the draft shown in its place.
    assert names.index("discard") > names.index("text")
    assert events[-2] == ("text", {"delta": wrong}) and events[-1][1]["content"] == wrong
    message = await saved_answer(db, events)
    assert message.draft is None and message.verification["corrected"] is False
    assert "The correction failed" in message.notes


def test_the_check_sees_each_result_after_the_call_that_made_it():
    from verify_answer import check_message

    calls = [{"name": "search_reviews", "input": {"sort": "lowest", "limit": 6}, "error": False}]
    message = check_message("Q?", "", "Overview.", ['{"listed":{"listed":6}}'], "Draft.", calls=calls)
    assert '[1] search_reviews({"sort": "lowest", "limit": 6})\n{"listed":{"listed":6}}' in message
    # Calls that don't match the results one for one are left out rather than misattributed.
    assert "search_reviews" not in check_message("Q?", "", "Overview.", ["{}", "{}"], "Draft.", calls=calls)


def test_a_correction_may_change_only_the_sentences_named():
    from chat import correction_request, dropped_sentences, finding_fragment
    from verify_answer import Problem

    flagged = Problem(sentence="It fell from 13% to 16%.", kind="series statement a period contradicts",
                      what_is_wrong="A rise.", evidence="13%, 16%")
    request = correction_request([("a count", "'3 of the 8' citing 2")], [flagged])
    assert "word for word" in request and "depends on one of them" in request and "It fell from 13% to 16%." in request
    assert finding_fragment("'3 of the 8' citing 2") == "3 of the 8"
    assert finding_fragment("fell from 13% in 2014 to 16%") == "fell from 13% in 2014 to 16%"
    draft = "It fell from 13% to 16%. 3 of the 8 praise it [r:1][r:2]. I didn't count other wording."
    kept = "It rose from 13% to 16%. 3 of the 8 praise it [r:1][r:2][r:3]. I didn't count other wording."
    assert dropped_sentences(draft, kept, ["It fell from 13% to 16%.", "3 of the 8"]) == []
    # A caveat no problem named, deleted by the correction, is reported.
    lost = "It rose from 13% to 16%. 3 of the 8 praise it [r:1][r:2][r:3]."
    assert dropped_sentences(draft, lost, ["It fell from 13% to 16%.", "3 of the 8"]) == ["I didn't count other wording."]


async def test_writing_the_answer_shows_from_the_start_of_the_round_after_tools(call, db, seeded, chat_setup, monkeypatch):
    monkeypatch.setattr(config.settings, "chat_verify", True)
    client = chat_setup(ScriptedClient(
        [tool("theme_reviews", theme_id=seeded.service.id, limit=3)],
        [text("Service comes up in 30 of the 40 reviews.")],
        checks=[[]],
    ))
    events = events_of(await ask(call, seeded.entity_id))
    tools = [data["name"] for name, data in events if name == "tool"]
    # The tool, then "Writing the answer" as the next round starts (before its thinking), once.
    assert tools == ["theme_reviews", "draft", "check"]
    assert len(client.requests) == 2
