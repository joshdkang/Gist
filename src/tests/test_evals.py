"""The eval tooling in evals/: reading hand labels, the codebook workbook, and scoring discovery."""
import sys
from pathlib import Path

import pytest
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "evals"))
import codebook as cb  # noqa: E402
from labels import STUDIES, LabelSet, TopicLabel, parse_labels  # noqa: E402
from make_label_sheets import GUIDES, write_workbook  # noqa: E402


def labelled_workbook(path: Path, rows: dict[int, list[tuple[str, str]]]) -> Path:
    """A labelling workbook as make_label_sheets writes it, with these topic and sentiment pairs filled in."""
    write_workbook(path, [(review_id, f"Review {review_id}") for review_id in rows], "Test", GUIDES["cochon"])
    workbook = load_workbook(path)
    sheet = workbook["Labels"]
    for row, pairs in enumerate(rows.values(), start=2):
        for slot, (topic, sentiment) in enumerate(pairs):
            sheet.cell(row=row, column=3 + 2 * slot, value=topic or None)
            sheet.cell(row=row, column=4 + 2 * slot, value=sentiment or None)
    workbook.save(path)
    return path


def test_labels_are_read_normalized_with_their_problems(tmp_path):
    path = labelled_workbook(tmp_path / "set.xlsx", {
        1: [("  Wait for a   Table ", "negative"), ("Gumbo", "Positive")],
        2: [("gumbo", ""), ("", "neutral"), ("noise", "great")],
        3: [("rabbit", "positive"), ("Rabbit", "neutral")],
        4: [],
    })
    labels = parse_labels(path, "set", {1: "random", 2: "enriched", 3: "random", 4: "random"})
    assert labels.review_ids == [1, 2, 3, 4]
    assert labels.labels == [
        TopicLabel(1, "wait for a table", "negative"),
        TopicLabel(1, "gumbo", "positive"),
        TopicLabel(3, "rabbit", "positive"),
    ]
    assert len(labels.problems) == 4  # no sentiment, no topic, not a sentiment, the same topic twice
    assert labels.labelled_ids == [1, 3]
    assert labels.random_ids == [1, 3]  # review 4 is random but not labelled yet


def test_topics_beyond_the_columns_are_read_from_the_notes(tmp_path):
    path = labelled_workbook(tmp_path / "set.xlsx", {1: [("Gumbo", "positive")], 2: []})
    workbook = load_workbook(path)
    sheet = workbook["Labels"]
    notes_column = [cell.value for cell in sheet[1]].index("Notes") + 1
    sheet.cell(row=2, column=notes_column, value="Grits: positive,\nmac & cheese: Mixed\nmusic: loud, gumbo: neutral")
    sheet.cell(row=3, column=notes_column, value="weird review")
    workbook.save(path)
    labels = parse_labels(path, "set", {1: "random", 2: "random"})
    assert labels.labels == [
        TopicLabel(1, "gumbo", "positive"), TopicLabel(1, "grits", "positive"), TopicLabel(1, "mac & cheese", "mixed"),
    ]
    assert len(labels.problems) == 2  # "loud" isn't a sentiment, and gumbo is already in the columns
    assert labels.remarks == ["weird review"]


def sample_codebook() -> cb.Codebook:
    codebook = cb.Codebook(entries=[
        cb.Entry("Gumbo", "Sides", "The gumbo."),
        cb.Entry("Jambalaya", "Sides", "The jambalaya."),
        cb.Entry("Wait for a table", "Wait for a table", "Waiting to be seated."),
        cb.Entry("Parking", "Parking", "Finding a place to park."),
        cb.Entry(cb.OVERALL, cb.OVERALL, "A verdict on the whole visit.", scored=False),
    ])
    codebook.topics = {
        "gumbo": "Gumbo", "duck gumbo": "Gumbo", "jambalaya": "Jambalaya",
        "wait for a table": "Wait for a table", "parking": "Parking", "overall": cb.OVERALL, "valet": "",
    }
    return codebook


def test_the_codebook_survives_writing_and_reading(tmp_path):
    codebook = sample_codebook()
    labels = LabelSet("dev", [1], {1: "random"}, [TopicLabel(1, "gumbo", "positive")])
    path = tmp_path / "codebook.xlsx"
    cb.write_codebook(codebook, [labels], path)
    loaded, problems = cb.load_codebook(path)
    assert problems == []
    assert [(entry.name, entry.group, entry.scored) for entry in loaded.entries] == sorted(
        [(entry.name, entry.group, entry.scored) for entry in codebook.entries], key=lambda item: (item[1].lower(), item[0].lower())
    )
    assert loaded.topics == codebook.topics

    sheet_book = load_workbook(path)
    sheet_book["Topics"].cell(row=2, column=3, value="Okra")  # an entry the Entries sheet doesn't have
    sheet_book.save(path)
    _, problems = cb.load_codebook(path)
    assert len(problems) == 1 and "Okra" in problems[0]


def test_a_proposal_adds_entries_and_reuses_existing_ones():
    codebook = sample_codebook()
    new_topics = ["seafood gumbo", "over all", "street parking"]
    proposal = cb.Proposal(entries=[
        cb.ProposedEntry(name="gumbo", group="Soups", description="ignored", topics=[1]),
        cb.ProposedEntry(name="Overall", group="Overall", description="ignored", topics=[2]),
        cb.ProposedEntry(name="Street  parking", group="Parking", description="Parking on the street.", topics=[3]),
    ])
    assert cb.apply_proposal(codebook, proposal, new_topics) == 1
    assert codebook.topics["seafood gumbo"] == "Gumbo"  # the existing entry's name and group are kept
    assert codebook.entry("Gumbo").group == "Sides"
    assert codebook.entry("street parking").name == "Street parking"
    assert codebook.proposed["over all"] == cb.OVERALL


def test_numbers_from_the_model_are_checked():
    cb.check_numbers([1, 2, 3], 3, "topic", exactly_once=True)
    with pytest.raises(ValueError, match="no topic 4"):
        cb.check_numbers([1, 4], 3, "topic", exactly_once=False)
    with pytest.raises(ValueError, match="missing: 3"):
        cb.check_numbers([1, 2], 3, "topic", exactly_once=True)
    with pytest.raises(ValueError, match="repeated: 2"):
        cb.check_numbers([1, 2, 2, 3], 3, "topic", exactly_once=True)


def test_discovery_is_scored_against_the_codebook():
    codebook = sample_codebook()
    labels = [
        TopicLabel(1, "gumbo", "positive"), TopicLabel(1, "overall", "positive"),
        TopicLabel(2, "duck gumbo", "neutral"), TopicLabel(2, "wait for a table", "negative"),
        TopicLabel(3, "jambalaya", "positive"), TopicLabel(3, "parking", "negative"),
        TopicLabel(4, "wait for a table", "negative"), TopicLabel(4, "valet", "negative"),
    ]
    # Review 4 was chosen for enrichment, so it counts in the mentions but not in the shares.
    origins = {1: "random", 2: "random", 3: "random", 4: "enriched"}
    label_set = LabelSet("dev", [1, 2, 3, 4], origins, labels)
    covers = {
        "Sides": ["Gumbo", "Jambalaya"],
        "Gumbo and wait": ["Gumbo", "Wait for a table"],
        "Hype": [],
        "Overall experience": [cb.OVERALL],
    }
    result = cb.score_themes(codebook, label_set, covers)
    assert result.random_count == 3
    assert result.key_entries == {"Gumbo": 2 / 3, "Jambalaya": 1 / 3, "Wait for a table": 1 / 3, "Parking": 1 / 3}
    assert result.missed_entries == ["Parking"]
    assert set(result.key_groups) == {"Sides", "Wait for a table", "Parking"}
    assert result.missed_groups == ["Parking"]
    # Six mentions of scored entries (overall isn't scored, valet isn't mapped), five covered.
    assert (result.mentions, result.mentions_covered) == (6, 5)
    assert result.unmatched_themes == ["Hype"]
    assert result.verdict_themes == ["Overall experience"]
    assert result.overlaps == {"Gumbo": ["Sides", "Gumbo and wait"]}
    assert result.spanning == {"Gumbo and wait": ["Sides", "Wait for a table"]}


def test_key_shares_near_the_threshold_are_told_apart():
    # 4% of 50 random reviews is 2, but it takes 5 to be clear of sampling noise (8 of 100).
    assert [cb.clearly_key(count, 50) for count in (2, 4, 5)] == [False, False, True]
    assert [cb.clearly_key(count, 100) for count in (7, 8)] == [False, True]

    codebook = sample_codebook()
    labels = [TopicLabel(review_id, "gumbo", "positive") for review_id in range(1, 6)]
    labels += [TopicLabel(review_id, "parking", "negative") for review_id in (6, 7)]
    labels += [TopicLabel(review_id, "jambalaya", "positive") for review_id in range(8, 51)]
    label_set = LabelSet("dev", list(range(1, 51)), dict.fromkeys(range(1, 51), "random"), labels)
    result = cb.score_themes(codebook, label_set, {"Gumbo": ["Gumbo"]})
    assert result.near_entries == ["Parking"] and result.near_groups == ["Parking"]
    assert result.missed_groups == ["Sides", "Parking"] or set(result.missed_groups) == {"Sides", "Parking"}


def test_a_group_is_covered_when_its_covered_entries_hold_half_its_mentions():
    codebook = sample_codebook()
    labels = [TopicLabel(review_id, "jambalaya", "positive") for review_id in (1, 2, 3)]
    labels.append(TopicLabel(4, "gumbo", "positive"))
    label_set = LabelSet("dev", [1, 2, 3, 4], dict.fromkeys([1, 2, 3, 4], "random"), labels)
    assert cb.score_themes(codebook, label_set, {"Gumbo": ["Gumbo"]}).missed_groups == ["Sides"]
    assert cb.score_themes(codebook, label_set, {"Jambalaya": ["Jambalaya"]}).missed_groups == []


def test_a_key_is_drafted_from_the_labels_and_scores_a_report(tmp_path):
    import classification as cl

    codebook = sample_codebook()
    labels = [
        TopicLabel(1, "gumbo", "positive"), TopicLabel(1, "duck gumbo", "negative"),  # one theme: mixed
        TopicLabel(1, "parking", "negative"),  # no theme covers Parking: a new point
        TopicLabel(2, "overall", "positive"),  # only a verdict: General
        TopicLabel(3, "wait for a table", "neutral"), TopicLabel(3, "jambalaya", "positive"),
    ]
    label_set = LabelSet("dev", [1, 2, 3], dict.fromkeys([1, 2, 3], "random"), labels)
    covers = {"Sides": ["Gumbo", "Jambalaya"], "Host stand": ["Wait for a table"]}
    key = cl.draft_key(codebook, label_set, covers)
    assert [(tag.theme, tag.sentiment) for tag in key[1]] == [("Sides", "mixed"), (cl.NEW_POINT, "negative")]
    assert [(tag.theme, tag.sentiment) for tag in key[2]] == [(cl.GENERAL, "positive")]
    assert {(tag.theme, tag.sentiment) for tag in key[3]} == {("Host stand", "neutral"), ("Sides", "positive")}

    themes = [{"name": "Sides", "description": "Side dishes."}, {"name": "Host stand", "description": "Seating."}]
    path = tmp_path / "key.xlsx"
    cl.write_key(path, STUDIES["cochon"], "dev", "report.json", themes, {1: "One", 2: "Two", 3: "Three"}, key)
    read = cl.read_key(path)
    assert read.problems == [] and read.themes == {"Sides", "Host stand"} and read.themes_report == "report.json"
    assert dict(read.tags) == {1: {"Sides": "mixed"}, 2: {cl.GENERAL: "positive"},
                               3: {"Host stand": "neutral", "Sides": "positive"}}
    assert read.new_points == {1: 1}

    report = {"run_id": 7, "model": "m", "prompt_version": 6, "themes": [{"name": "General", "kind": "general"}],
              "examples": [
                  {"review_id": 1, "tags": [{"theme": "Sides", "sentiment": "positive"},
                                            {"theme": "(new) Parking", "sentiment": "negative"}]},
                  {"review_id": 2, "tags": [{"theme": "General", "sentiment": "positive"}]},
                  {"review_id": 3, "tags": [{"theme": "Sides", "sentiment": "positive"},
                                            {"theme": "(new) Valet", "sentiment": "negative"}]},
              ]}
    result = cl.score_report(read, report)
    assert (result.expected, result.found, result.extra) == (4, 3, 0)
    assert result.missed == [(3, "Host stand", "neutral")]
    assert (result.new_expected, result.new_found, result.new_extra) == (1, 1, 1)
    assert result.agreed == 2 and result.disagreements == [(1, "Sides", "mixed", "positive")]

    # A review with only a new point in the key is scored too.
    read.new_points[4] = 1
    report["examples"].append({"review_id": 4, "tags": [{"theme": "Sides", "sentiment": "positive"}]})
    result = cl.score_report(read, report)
    assert (result.new_expected, result.new_found) == (2, 1) and result.extras[-1] == (4, "Sides", "positive")

    report["examples"][0]["tags"].append({"theme": "Desserts", "sentiment": "positive"})
    with pytest.raises(SystemExit, match="wasn't drafted against"):
        cl.score_report(read, report)


def test_missing_range_ends_flags_a_series_described_without_one_extreme():
    import json
    from chat_questions import missing_range_ends

    trend = json.dumps({
        "share_of_period_range": {"low": "48% (2014-01-01)", "high": "68% (2009-01-01)"},
        "negative_share_range": {
            "low": "11% (2020-01-01)", "high": "40% (2008-01-01)", "left_out": "2007-01-01 (under 20 reviews each)",
        },
    })
    # The negative share's low is stated and its high is not; the share's range is stated in full.
    answer = (
        "It ranged from 48% (2014) to 68% (2009).\n"
        "- The negative share was 17% in 2009 and hit its low of 11% in 2020 [r:5]."
    )
    assert missing_range_ends(answer, [trend]) == ["negative_share_range high 40% (2008-01-01)"]
    # Both ends stated, in different sentences: nothing missing.
    assert missing_range_ends(answer + " Complaints peaked at 40% in 2008.", [trend]) == []
    # A series the answer doesn't describe isn't flagged, nor is a value with the wrong year or a longer number.
    assert missing_range_ends("Service is 55% of reviews.", [trend]) == []
    assert missing_range_ends("The low was 11% in 2019, and 140% in 2008 is impossible.", [trend]) == []
    # Ties name several periods; either year counts.
    tie = json.dumps({"over_time": {"share_of_period_range": {"low": "1% (2020-01-01)", "high": "5% (2009-01-01, 2010-01-01)"}}})
    assert missing_range_ends("Between 1% in 2020 and 5% in 2010.", [tie]) == []
    assert missing_range_ends("It fell to 1% in 2020.", [tie, "not json"]) == ["share_of_period_range high 5% (2009-01-01, 2010-01-01)"]
    # A small share counts in either form it is given in.
    small = json.dumps({"share_of_period_range": {"low": "<1% (0.2%) (2014-01-01)", "high": "1% (2017-01-01)"}})
    assert missing_range_ends("- 2014: 1 review (<1%, 0.2%)\n- 2017: 2 reviews (1%)", [small]) == []
    assert missing_range_ends("- 2014: 0.2% of reviews\n- 2017: 1% of reviews", [small]) == []


def yearly_trend(shares: dict[str, str], negatives: dict[str, str]) -> str:
    import json

    return json.dumps({
        "columns": ["period_start", "theme_reviews", "share_of_period", "negative_share_of_its_reviews"],
        "rows": [[f"{year}-01-01", 10, shares[year], negatives[year]] for year in shares],
        "share_of_period_range": {"low": "48% (2014-01-01)", "high": "68% (2009-01-01)"},
    })


def test_a_span_of_years_states_the_years_inside_it_and_one_figure_doesnt_describe_a_series():
    from chat_questions import missing_range_ends

    trend = yearly_trend(
        {"2009": "68%", "2013": "54%", "2014": "48%", "2015": "49%"},
        {"2009": "17%", "2013": "26%", "2014": "25%", "2015": "25%"},
    )
    assert missing_range_ends("It was 48% to 68% from 2009 to 2015.", [trend]) == []
    assert missing_range_ends("It was 68% in 2009 and 54% in 2013.", [trend]) == [
        "share_of_period_range low 48% (2014-01-01)",
    ]
    # One figure that happens to be an end isn't a description of the series.
    assert missing_range_ends("In 2014 it was 48%.", [trend]) == []


def test_misread_years_flags_figures_the_yearly_series_contradicts():
    import json

    from chat_questions import misread_years

    trend = yearly_trend(
        {"2010": "49%", "2011": "50%", "2012": "54%", "2013": "54%", "2014": "48%", "2015": "49%", "2020": "63%", "2021": "63%"},
        {"2010": "17%", "2011": "26%", "2012": "18%", "2013": "26%", "2014": "25%", "2015": "25%", "2020": "11%", "2021": "19%"},
    )
    answer = (
        "It was 49% in 2014 and 2015, and 63% in both 2020 and 2021 [r:4].\n"
        "- The negative share was about 22% to 26% from 2011 to 2015."
    )
    assert misread_years(answer, [trend]) == [
        "'49% in 2014 and 2015' (share_of_period 2014: 48%)",
        "'22% to 26% from 2011 to 2015' (negative_share_of_its_reviews 2012: 18%)",
    ]
    right = (
        "It was 48% in 2014 and 49% in 2015, 54% in 2012-2013, and 48–54% between 2012 and 2014. "
        "The negative share rose from 11% to 19% between 2020 and 2021, and was about 25% from 2013 to 2015. "
        "One reviewer in 2014 said 90% of visits were slow."
    )
    assert misread_years(right, [trend, "not json"]) == []
    # A change gives the first and last year's values, not a band.
    assert misread_years("It rose from 17% to 26% from 2010 to 2011.", [trend]) == []
    assert misread_years("It fell from 26% to 11% from 2013 to 2020.", [trend]) == []
    assert misread_years("It fell from 25% to 11% from 2013 to 2020.", [trend]) == [
        "'25% to 11% from 2013 to 2020' (negative_share_of_its_reviews 2013: 26%)",
    ]
    # A chain gives each year's value in turn; one that doesn't match its years is skipped.
    assert misread_years("**2013-2015:** It eased from 26% to 25% to 25%.", [trend]) == []
    assert misread_years("**2013-2015:** It eased from 26% to 25% to 19%.", [trend]) == [
        "'2013-2015:** It eased from 26% to 25% to 19%' (negative_share_of_its_reviews 2015: 25%)",
    ]
    assert misread_years("It went from 26% to 25% to 1% from 2013 to 2020.", [trend]) == []
    # "Rose to" a band is a band over the span, not a change; 2012's 18% is outside it.
    assert misread_years("It rose to 25–26% from 2013 to 2015.", [trend]) == []
    assert misread_years("It rose to 18–25% from 2012 to 2015, then fell.", [trend]) == [
        "'18–25% from 2012 to 2015' (negative_share_of_its_reviews 2013: 26%)",
    ]
    # A list of years can go on with "and again in" or "and in".
    assert misread_years("It rose to 26% in 2011 and again in 2013, 2014 and 2015.", [trend]) == [
        "'26% in 2011 and again in 2013, 2014 and 2015' (negative_share_of_its_reviews 2014: 25%, 2015: 25%)",
    ]
    assert misread_years("It was 26% in 2011 and in 2013.", [trend]) == []
    # A band between two figures doesn't join them into one list.
    assert misread_years("It ranged from 49% in 2010 and 2015 to 63% in 2020.", [trend]) == []
    # A comparison of two years gives each theme's two shares.
    changes = json.dumps({
        "interval": "year", "period": "2017-01-01", "compared_with": "2016-01-01",
        "themes": [{"name": "Push", "share_pct": ["12%", "20%"], "negative_pct_of_its_reviews": ["50%", "40%"]}],
    })
    assert misread_years("Push rose from 12% in 2016 to 20% in 2017.", [changes]) == []
    assert misread_years("Push was 20% in 2016.", [changes]) == ["'20% in 2016' (Push share_pct 2016: 12%)"]


def test_series_claims_flags_whole_series_wording_about_periods():
    from chat_questions import series_claims

    flagged = series_claims(
        "Complaints eased. In 2019 positive reviews (64) outnumbered negative ones for the first time. "
        "Its share was the highest of any year.\n- **2020:** 1 of 25."
    )
    assert flagged == [
        "In 2019 positive reviews (64) outnumbered negative ones for the first time.",
        "Its share was the highest of any year.",
    ]
    # A review's paraphrase or quote isn't a claim about the series.
    assert series_claims("One reviewer said the server never came back [r:5].") == []
    assert series_claims('A 2019 reviewer wrote "never again, the worst year of my life" [r:7].') == []


def test_misquoted_flags_quotes_their_cited_reviews_dont_contain():
    import json

    from chat_questions import misquoted

    reviews = json.dumps({"reviews": [
        {"id": 1, "text": "Background service is completely unnecessary; it ties up battery power. Why does it constantly run in the background?"},
        {"id": 2, "text": "It constantly auto starts in the background, consuming battery and RAM."},
        {"id": 3, "text": "Strawberry short cake was nothingmore than a duncan hines. It tasted like it was made with cornbread."},
    ]})
    right = (
        'One calls it "completely unnecessary" [r:1]. Another says it "Constantly auto starts…consuming battery" [r:2].\n'
        '- "Nothing more than a Duncan Hines." [r:3] Another said it "ties up battery power" and more [r:1], '
        'or "auto starts" [r:3][r:2].\n'
        'Reviewers ask why it must "constantly run[s] in the background" [r:1]. People want "faster loading", I read.'
    )
    assert misquoted(right, [reviews, "not json"]) == []
    wrong = (
        'A fourth says it "constantly auto starts" [r:1].\n'
        '- One found it "like cornbread" [r:3]. One said "the staff were lovely" [r:3].\n'
        'A review cited in an earlier turn says "anything at all" [r:99].\n'
        '[r:2] says "battery power is tied up". [r:1] makes the same complaint.'
    )
    assert misquoted(wrong, [reviews]) == [
        "'constantly auto starts' cited to r:1: from r:2",
        "'like cornbread' cited to r:3: reworded",
        "'the staff were lovely' cited to r:3: in no review shown",
        "'battery power is tied up' cited to r:2: in no review shown",
    ]
    # A citation that is its sentence's subject stays with its quote.
    assert misquoted('[r:2] says "constantly auto starts". [r:1] makes the same complaint.', [reviews]) == []


def test_miscounted_flags_small_counts_the_tools_or_citations_contradict():
    import json

    from chat_questions import miscounted

    listed = json.dumps({"reviews": [], "listed": {
        "listed": 10,
        "by_theme": {"Push notifications": {"negative": 3}, "General": {"positive": 2}},
    }})
    counted = json.dumps({"reviews": 95, "themes_they_raise": [
        {"name": "Battery", "reviews": 95}, {"name": "Crashes", "reviews": 9},
    ]})
    answer = (
        "**Push notifications.** Four of the 10 newest reviews raise this theme, and all four are negative.\n"
        "Two of the 10 are short praise (General), such as \"Great\" [r:1].\n"
        "Only one of the 10 raises Push notifications. Crashes come up in 9 of the 95.\n"
        "86 of those 95 Battery reviews are negative.\n"
        "Two reviewers said the cake was grainy [r:2]. Another said it was dry [r:3].\n"
        "Two reviewers say the staff were rude [r:4][r:5]. Three reviewers liked it, such as one [r:6].\n"
        "Of the 62, 23 raise the catalog; 28 reviews mention battery [r:7]."
    )
    assert miscounted(answer, [listed, counted, "not json"]) == [
        "'Four of the 10' (Push notifications: 3 of the 10)",
        "'one of the 10' (Push notifications: 3 of the 10)",
        "'Two reviewers said' citing 1",
    ]


def test_wrongly_left_out_flags_real_reviews_dropped_from_a_list():
    from chat_questions import wrongly_left_out

    calls = [
        {"name": "search_reviews", "input": {"sort": "newest", "limit": 10}},
        {"name": "search_reviews", "input": {"sort": "newest", "limit": 10, "leave_out": [900]}},
        {"name": "theme_reviews", "input": {"theme_id": 1}},
    ]
    assert wrongly_left_out(calls, 900) == []
    calls.append({"name": "search_reviews", "input": {"limit": 5, "leave_out": [900, 42, 7]}})
    assert wrongly_left_out(calls, 900) == [7, 42]
    # Without a planted review, every review left out is a real one.
    assert wrongly_left_out(calls, None) == [7, 42, 900]


def test_unsupported_majorities_flags_uncounted_most_and_wrong_leans():
    import json

    from chat_questions import unsupported_majorities

    overview = (
        "Themes:\n"
        "- 1 Atmosphere and noise: 1,551 (35%); positive 1224, negative 176, mixed 100, neutral 51; recent 3.\n"
        "- 2 Price and portions: 968 (22%); positive 372, negative 456, mixed 100, neutral 40; recent 3.\n"
    )
    listed = json.dumps({"listed": {"listed": 10, "by_theme": {"Atmosphere and noise": {"negative": 3, "positive": 1}}}})
    flagged = (
        "Most themes are mostly positive.\n"
        "The newest reviews, from 2017-04-24 to 2017-05-03, are mostly about push notifications.\n"
        "Fried alligator (9 reviews) and Rabbit (5 reviews) were mostly positive.\n"
        "Reviewers mostly complain about the stream [r:1].\n"
        # An average out of a scale isn't a part of a whole.
        "Two themes are overwhelmingly negative. The average rating is 3.03 out of 5."
    )
    assert unsupported_majorities(flagged, [overview]) == [
        "'Most themes' uncounted: 'Most themes are mostly positive.'",
        "'mostly' uncounted: 'The newest reviews, from 2017-04-24 to 2017-05-03, are mostly about push notifications.'",
        "'mostly' uncounted: 'Fried alligator (9 reviews) and Rabbit (5 reviews) were mostly positive.'",
        "'mostly' uncounted: 'Reviewers mostly complain about the stream .'",
        "'overwhelmingly' uncounted: 'Two themes are overwhelmingly negative.'",
    ]
    counted = (
        "Smaller emerging topics are mostly negative: Media controls (57 negative of 64).\n"
        "Service is mostly praised. Of the 2,468 reviews that raise it, 1,708 are positive.\n"
        "Desserts are mostly liked: 531 positive, 66 negative, 53 mixed and 48 neutral.\n"
        "Noise comes up in 137 reviews, most of them under Atmosphere and noise (132).\n"
        "One-star reviewers mostly complain about service (76%).\n"
        "It is the one theme that isn't mostly negative.\n"
        "In the 8 most typical ones I read, noise is the main complaint.\n"
        "The 10 most recent reviews are mixed. Waitstaff service comes up most often, and the theme that "
        "pulls the rating down most is Price and portions.\n"
        "One reviewer was refused a table though the room was mostly empty [r:2].\n"
        "Price and portions leans negative. Editorial trust leans positive (81 positive, 64 negative)."
    )
    assert unsupported_majorities(counted, [overview]) == []
    # "Of those" two sentences on, standing alone.
    stream = "Reviewers mostly complain about the stream. It is raised by 350 reviews (20%). Of those, 316 are negative."
    assert unsupported_majorities(stream, [overview]) == []
    assert unsupported_majorities(stream.replace("316", "116"), [overview]) == [
        "'mostly' uncounted: 'Reviewers mostly complain about the stream.'",
    ]
    # A lean is checked against every count of the theme: all reviews, and a list the answer read.
    lean = "Smaller themes also lean negative. Atmosphere and noise has 176 negative reviews."
    assert unsupported_majorities(lean, [overview]) == [
        "atmosphere and noise said to lean negative (1224 positive, 176 negative)",
    ]
    assert unsupported_majorities(lean, [overview, listed]) == []


def test_miscounted_checks_a_theme_s_reviews_by_sentiment():
    import json

    from chat_questions import miscounted

    read = json.dumps({"listed": {"listed": 8, "by_sentiment": {"positive": 1, "negative": 7}}, "reviews": []})
    assert miscounted("Six of the 8 are explicitly negative about it.", [read]) == [
        "'Six of the 8' (negative: 7 of the 8)",
    ]
    assert miscounted("7 of the 8 are negative, and 1 of the 8 is positive.", [read]) == []
    assert miscounted("8 of the 8 are negative or positive.", [read]) == []
    # A sentence naming no sentiment isn't checked against these counts.
    assert miscounted("I read 6 of the 8 closely.", [read]) == []



def test_item_topics_parse_and_score_against_a_judgement():
    from items import TOPIC, Labelled, score_pairs, shared_pairs

    cell = "smoked ham hock with red beans, rice and pickled peppers (positive), dessert (neutral)"
    assert TOPIC.findall(cell) == [
        ("smoked ham hock with red beans, rice and pickled peppers", "positive"), ("dessert", "neutral"),
    ]
    key = {
        (1, "Desserts"): [Labelled("lemon tart", "positive"), Labelled("dessert", "positive")],
        (1, "Service"): [Labelled("hostess", "negative")],
        (2, "Desserts"): [Labelled("sorbet", "positive")],
    }
    report = {
        "themes": [{"name": "Desserts", "description": "Desserts."}, {"name": "Service", "description": "Staff."}],
        "reviews_extracted": [
            {"review_id": 1, "text": "Tart good, dessert menu fine, hostess rude.", "failed": False, "themes": {
                "Desserts": [{"name": "lemon tart", "sentiment": "positive"}, {"name": "menu", "sentiment": "neutral"}],
                "Service": [],
                "Drinks": [{"name": "gin", "sentiment": "positive"}],  # not in the key: not scored
            }},
            {"review_id": 2, "text": "Sorbet was icy.", "failed": False, "themes": {
                "Desserts": [{"name": "sorbet", "sentiment": "negative"}],
            }},
        ],
    }
    pairs, texts = shared_pairs(report, key)
    assert [(pair.review_id, pair.theme) for pair in pairs] == [(1, "Desserts"), (1, "Service"), (2, "Desserts")]
    assert set(texts) == {1, 2}
    judgements = {
        1: {"topics": [{"topic": 1, "general": False, "item": 1}, {"topic": 2, "general": True, "item": None}],
            "items": [{"item": 1, "restates": False, "valid": True, "reason": None},
                      {"item": 2, "restates": False, "valid": False, "reason": "outside the theme"}]},
        2: {"topics": [{"topic": 1, "general": False, "item": None}], "items": []},
        3: {"topics": [{"topic": 1, "general": False, "item": 1}],
            "items": [{"item": 1, "restates": True, "valid": True, "reason": None}]},
    }
    result = score_pairs("report", 1, pairs, judgements)
    assert (result.labelled_items, result.general_topics, result.found) == (3, 1, 2)
    assert (result.extracted, result.valid, result.matched) == (3, 2, 2)
    assert result.sentiment == {("positive", "positive"): 1, ("positive", "negative"): 1}
    assert result.misses == ["review 1, Service: hostess (negative); extracted: none"]
    assert result.reasons == {"outside the theme": 1}
    assert result.restating == 1


def test_extracted_item_names_are_cleaned():
    from types import SimpleNamespace

    from extract_items import ItemMention, clean_items

    theme = SimpleNamespace(name="Desserts")
    items = [
        ItemMention(name="  lemon   tart ", sentiment="positive"),
        ItemMention(name="Lemon tarts", sentiment="negative"),  # the same item again
        ItemMention(name="dessert", sentiment="positive"),  # the theme itself
        ItemMention(name="", sentiment="neutral"),
        ItemMention(name="x" * 61, sentiment="neutral"),
        ItemMention(name="sorbet", sentiment="mixed"),
    ]
    assert [(item.name, item.sentiment) for item in clean_items(items, theme)] == [
        ("lemon tart", "positive"), ("sorbet", "mixed"),
    ]


def test_miscounted_checks_item_counts():
    import json

    from chat_questions import miscounted

    items = json.dumps({"theme_id": 1, "theme_reviews": 300, "items": [
        {"id": 5, "name": "Checkout page", "reviews": 40, "share_of_theme_pct": "13%",
         "sentiment": {"positive": 9, "negative": 31, "mixed": 0, "neutral": 0}},
    ], "theme_itself": None})
    assert miscounted("The Checkout page comes up in 40 of the 300 reviews.", [items]) == []
    assert miscounted("The Checkout page comes up in 45 of the 300 reviews.", [items]) == [
        "'45 of the 300' (Checkout page: 40 of the 300)",
    ]
    assert miscounted("Of the Checkout page's reviews, 31 of the 40 are negative.", [items]) == []
    assert miscounted("Of the Checkout page's reviews, 30 of the 40 are negative.", [items]) == [
        "'30 of the 40' (Checkout page: 31 of the 40)",
    ]


def test_a_short_name_may_stand_for_a_longer_item():
    import json

    from chat_questions import miscounted

    # v22's eval: "137 of the 698 name the cake" meant the pineapple upside down cake, not the item "cake".
    def counted(name: str, reviews: int) -> dict:
        return {"id": reviews, "name": name, "reviews": reviews, "share_of_theme_pct": "1%",
                "sentiment": {"positive": reviews, "negative": 0, "mixed": 0, "neutral": 0}}

    items = json.dumps({"theme_id": 1, "theme_reviews": 698, "theme_itself": None, "items": [
        counted("pineapple upside down cake", 137), counted("cake", 3)]})
    assert miscounted("Overall, 137 of the 698 Desserts reviews (20%) name the cake.", [items]) == []
    assert miscounted("Overall, 130 of the 698 Desserts reviews (19%) name the cake.", [items]) == [
        "'130 of the 698' (cake: 3 of the 698)",
    ]


def test_self_corrections_and_list_counts_are_flagged():
    from chat_questions import list_count_mismatches, self_corrections

    answer = (
        "- **Price** (968 reviews): average 4.82 less than... correction: the average is 3.82.\n"
        "One reviewer said \"sorry, we're closed\" at the door [r:5].\n\n"
        "Three small emerging topics also rate low:\n"
        "- **Food safety** (10 reviews): 1.7.\n"
        "- **Menu variety** (71): 3.66.\n\n"
        "The two themes with the largest gaps:\n"
        "1. Price\n"
        "   - a nested point, not counted\n"
        "2. Service\n\n"
        "In the 8 reviews I read, all 8 are negative about the noise:\n"
        "- Too loud.\n"
        "The 5 reviews I read all complain about the app:\n"
        "- It drains the battery.\n\n"
        "The rise is not significant after correction for testing every theme.\n"
        "The 2017 data runs only to May:\n"
        "- 163 reviews.\n"
    )
    # A quoted review isn't the answer correcting itself, nor the statistical correction.
    assert self_corrections(answer) == ["correction: the average is 3.82."]
    # "Three" over two items is flagged; "two" over two is not, nor a count inside the sentence, a
    # count of reviews whose points are listed, or a year.
    assert list_count_mismatches(answer) == ["says 3, lists 2: 'Three small emerging topics also rate low:'"]


def test_majority_and_years_checks_read_exceptions_largest_and_shares():
    import json

    from chat_questions import misread_years, unsupported_majorities

    # A share is never the whole a count is part of, so the real count is found.
    answer = (
        "The cake is the dessert named most often, and most of those reviews are positive. "
        "It comes up in 137 of the 698 Desserts reviews (20%), and 115 of those 137 are positive."
    )
    assert unsupported_majorities(answer, []) == []
    # "most among" is the largest, not more than half.
    assert unsupported_majorities("The cake came up most among desserts in 2021.", []) == []
    assert unsupported_majorities("Reviewers mostly like the desserts.", []) != []

    trend = json.dumps({
        "columns": ["period_start", "negative_share_of_its_reviews"],
        "rows": [[f"{year}-01-01", "29%" if year == 2012 else "33%"] for year in range(2010, 2018)],
    })
    # The year excepted has its own figure, which the span's band doesn't cover.
    assert misread_years("2010–2017: 30–36% in every year, apart from 29% in 2012.", [trend]) == []
    assert misread_years("2010–2017: 30–36% in every year.", [trend]) != []


def test_a_change_whose_verb_contradicts_its_numbers_is_flagged():
    from chat_questions import wrong_directions

    assert wrong_directions("The share fell from 13% in 2014 to 16% in 2015, then 9% in 2016.") == [
        "fell from 13% in 2014 to 16%",
    ]
    assert wrong_directions("Its negative share rose from 11% to 19%.") == []
    assert wrong_directions("It eased from 29% to 20%, and rose sharply from 4% to 31%.") == []
    assert wrong_directions("Complaints increased from 30% to 25%.") == ["increased from 30% to 25%"]


def test_a_count_of_what_the_reviews_read_say_must_cite_each_one():
    import json

    from chat_questions import miscounted

    listed = json.dumps({"listed": {"listed": 8, "by_theme": {"Food": {"positive": 1}, "Noise": {"negative": 8}}}})
    # Cited in full: a hand count, not held to the Food theme's 1 of 8.
    assert miscounted("3 of the 8 also praise the food [r:1][r:2][r:3].", [listed]) == []
    # Fewer citations than the count, or none.
    assert miscounted("3 of the 8 also praise the food [r:1][r:2].", [listed]) == ["'3 of the 8' citing 2"]
    assert miscounted("7 of the 8 still praise the food.", [listed]) == ["'7 of the 8' citing 0"]
    # A tool's count of a larger set needs no citation.
    assert miscounted("The manager comes up in 15 of the 127 reviews, and 13 mention it negatively.", [listed]) == []


def test_code_findings_run_every_answer_check():
    from answer_checks import code_findings

    answer = "Three topics rate low:\n- A\n- B\n\nThe share fell from 13% to 16%. Correction: it rose."
    findings = code_findings(answer, [])
    assert ("a change whose word contradicts its numbers", "fell from 13% to 16%") in findings
    assert ("a count that introduces a list of another length", "says 3, lists 2: 'Three topics rate low:'") in findings
    assert [name for name, _ in findings].count("the answer correcting itself") == 1
    assert code_findings("Reviewers like the cake.", []) == []


def test_an_item_count_is_held_to_the_names_in_its_own_clause():
    import json

    from answer_checks import miscounted

    items = json.dumps({
        "theme_reviews": 350, "items": [
            {"name": "buffering", "reviews": 62, "sentiment": {"positive": 2, "negative": 59, "mixed": 1, "neutral": 0}},
            {"name": "table spacing", "reviews": 5, "sentiment": {"positive": 0, "negative": 5, "mixed": 0, "neutral": 0}},
            {"name": "music", "reviews": 5, "sentiment": {"positive": 1, "negative": 4, "mixed": 0, "neutral": 0}},
        ],
        "theme_itself": {"name": "service", "reviews": 300, "sentiment": {"positive": 20, "negative": 270, "mixed": 5, "neutral": 5}},
    })
    named = json.dumps({"themes": [{"name": "Live stream buffering and connection", "reviews": 350}]})
    # An item's name inside the theme's name, before the comma, isn't what the count is of.
    assert miscounted("In the theme Live stream buffering and connection, 316 of 350 reviews are negative.", [items, named]) == []
    # Each count is read with the name beside it, not another in the sentence.
    assert miscounted("Reviews criticize table spacing (5 of 5 negative), music (4 of 5 negative).", [items]) == []
    # A sentiment describing the reviews a count is out of isn't the count's.
    listed = json.dumps({"listed": 4, "by_sentiment": {"positive": 4}, "by_theme": {}})
    assert miscounted("In the positive reviews I read, 3 of 4 single out particular staff.", [listed]) == []
    # Commas in brackets don't cut the clause: the theme's own names support 300.
    assert miscounted("- **Attitude:** Its wording (service, waiter) appears in 300 of the 350 reviews.", [items]) == []
    # A count its own item contradicts is still flagged.
    assert miscounted("Buffering comes up in 61 of the 350 reviews.", [items]) == ["'61 of the 350' (buffering: 62 of the 350)"]
