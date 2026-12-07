"""Checks of a chat answer against the tool results it was written from, in code: the faults that
can be found by matching the answer's words and figures with the results'. Used by the chat eval
(evals/chat_questions.py) and, before an answer is shown, by the answer check in chat.py, so both find
the same faults. Each check returns its findings as short strings quoting the answer.

Only checks without known false flags are here; the eval keeps those that flag for a reader to judge
(claims about a whole series, uncounted majorities, numbers not found in the sources)."""
import json
import re


QUOTED = re.compile(r"\"[^\"\n]*\"|“[^”\n]*”")


RANGE_END = re.compile(r"^(?P<value>.+?) \((?P<periods>[^)]*)\)$")


YEAR = r"(?:19|20)\d{2}"


# A span of years: "2014-2016", "from 2011 to 2018", "between 2011 and 2018".
YEAR_SPAN = re.compile(
    rf"(?:between\s+(?P<first>{YEAR})\s+and\s+(?P<last>{YEAR}))"
    rf"|(?P<first2>{YEAR})\s*(?:to|through|–|—|-)\s*(?P<last2>{YEAR})"
)


# A band of shares: "22% to 26%", "22-26%", "between 22% and 26%".
BAND = re.compile(
    r"between\s+(?P<low2>\d+(?:\.\d+)?)%\s+and\s+(?P<high2>\d+(?:\.\d+)?)%"
    r"|(?<![\d.<])(?P<low>\d+(?:\.\d+)?)%?\s*(?:to|–|—|-)\s*(?P<high>\d+(?:\.\d+)?)%"
)


# More shares after a band, making a chain: the " to 19%" of "from 24% to 22% to 19%".
CHAIN = re.compile(r"(?:\s*(?:to|–|—|-)\s*\d+(?:\.\d+)?%)+")


# A share given for one or more years: "49% in 2014 and 2015", "63% in both 2020 and 2021", "80% in 2014-2016",
# "26% in 2011 and again in 2013, 2015 and 2016".
LISTED_YEARS = re.compile(
    rf"(?<![\d.])(?P<value>\d+(?:\.\d+)?)%\s+(?:in|for|during)\s+(?:both\s+|each of\s+)?"
    rf"(?P<years>{YEAR}(?:\s*(?:to|through|–|—|-)\s*{YEAR})?"
    rf"(?:(?:\s*,\s*|\s*,?\s+and\s+(?:(?:again|also)\s+)?(?:in\s+)?){YEAR}(?!\s*%))*)"
)


HEDGE = re.compile(r"\b(?:about|around|roughly|approximately|nearly|almost|some)\s*$|~\s*$", re.IGNORECASE)


CHANGE_VERB = re.compile(
    r"\b(?:rose|risen|fell|fallen|dropped|climbed|grew|grown|increased|decreased|declined|went|jumped|slipped|moved|edged)\b",
    re.IGNORECASE,
)


def answer_sentences(answer: str) -> list[str]:
    """The answer's sentences and list items, without citations or quotes from reviews."""
    text = QUOTED.sub('""', re.sub(r"\[r:\d+\]", "", answer))
    return [sentence for sentence in re.split(r"(?<=[.!?])\s+|\n+", text) if sentence.strip()]


def span_years(match: re.Match) -> tuple[int, int]:
    """The first and last year of a YEAR_SPAN match."""
    years = (match["first"] or match["first2"], match["last"] or match["last2"])
    first, last = sorted(int(year) for year in years)
    return first, last


def years_in(text: str) -> set[str]:
    """The years a text names, a span ("2014-2016", "from 2011 to 2018") covering those inside it."""
    years = set(re.findall(rf"(?<!\d){YEAR}(?!\d)", text))
    for match in YEAR_SPAN.finditer(text):
        first, last = span_years(match)
        years.update(str(year) for year in range(first, last + 1))
    return years


def percent_value(cell: object) -> float | None:
    """A share as a tool gives it ("48%", or "<1% (0.3%)" for a small one), as a number."""
    if not isinstance(cell, str):
        return None
    match = re.search(r"\((\d+(?:\.\d+)?)%\)", cell) or re.fullmatch(r"(\d+(?:\.\d+)?)%", cell.strip())
    return float(match[1]) if match else None


def column_points(table: dict, prefix: str) -> list[tuple[str, float]] | None:
    """The (period start, share) points of the table's column whose name starts with prefix, or None."""
    columns, rows = table.get("columns"), table.get("rows")
    if not isinstance(columns, list) or not isinstance(rows, list) or columns[:1] != ["period_start"]:
        return None
    index = next((number for number, name in enumerate(columns) if str(name).startswith(prefix)), None)
    if index is None:
        return None
    points = [(row[0], percent_value(row[index])) for row in rows if isinstance(row, list) and len(row) > index]
    return [(start, value) for start, value in points if value is not None]


def series_ranges(value: object) -> list[tuple[str, dict, list[tuple[str, float]] | None]]:
    """Every series range in a tool result: (its key, {"low": ..., "high": ...}, the series' points
    when the result lists them beside the range)."""
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("_range") and isinstance(item, dict) and {"low", "high"} <= item.keys():
                found.append((key, item, column_points(value, key.removesuffix("_range"))))
            else:
                found.extend(series_ranges(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(series_ranges(item))
    return found


def value_pattern(value: str) -> re.Pattern:
    """A share as written in an answer, not part of a longer number; "<1% (0.3%)" in either form."""
    forms = re.fullmatch(r"(.+?) \((.+)\)", value)
    values = forms.groups() if forms else (value,)
    return re.compile("|".join(rf"(?<![\d.]){re.escape(form)}(?![\d.])" for form in values))


def missing_range_ends(answer: str, results: list[str]) -> list[str]:
    """The ends of a series' range left out of an answer that describes the series. Each end, like
    "40% (2008-01-01)", is stated when one sentence has its value and the year of one of its periods
    (a span such as "2014-2016" names the years inside it). The answer describes a series when it
    states one of its ends and, when the result lists the series' points, at least two of them the
    same way. A series the answer gives one figure of, or none, is not flagged: a trend tool gives
    two series, and an answer may be about only one, or quote a single year."""
    sentences = [(sentence, years_in(sentence)) for sentence in answer_sentences(answer)]

    def stated(value: str, periods: str) -> bool:
        pattern = value_pattern(value)
        years = {period.strip()[:4] for period in periods.split(",")}
        return any(pattern.search(sentence) and years & named for sentence, named in sentences)

    def end_stated(end: str) -> bool:
        match = RANGE_END.match(end)
        return bool(match) and stated(match["value"], match["periods"])

    missing = []
    for result in results:
        try:
            parsed = json.loads(result)
        except ValueError:
            continue
        for key, ends, points in series_ranges(parsed):
            given = {name: end_stated(ends[name]) for name in ("low", "high")}
            described = any(given.values()) and (
                not points or sum(stated(f"{value:g}%", start) for start, value in points) >= 2
            )
            if described and not all(given.values()):
                missing.extend(f"{key} {name} {ends[name]}" for name, ok in given.items() if not ok)
    return missing


def yearly_series(value: object) -> list[tuple[str, dict[str, float]]]:
    """Every yearly series of shares in a tool result, as (its name, {year: share}): each share
    column of a yearly trend or count, and each theme's share and negative share in a comparison of
    two years."""
    found = []
    if isinstance(value, dict):
        rows, columns = value.get("rows"), value.get("columns")
        if isinstance(columns, list) and columns[:1] == ["period_start"] and isinstance(rows, list) and rows:
            starts = [row[0] for row in rows if isinstance(row, list) and row]
            if all(isinstance(start, str) and start.endswith("-01-01") for start in starts):
                for index, name in enumerate(columns[1:], 1):
                    points = {
                        row[0][:4]: percent_value(row[index]) for row in rows if isinstance(row, list) and len(row) > index
                    }
                    points = {year: share for year, share in points.items() if share is not None}
                    if points:
                        found.append((str(name), points))
        if value.get("interval") == "year" and value.get("compared_with") and isinstance(value.get("themes"), list):
            years = (str(value["compared_with"])[:4], str(value.get("period"))[:4])
            for theme in value["themes"]:
                for column in ("share_pct", "negative_pct_of_its_reviews"):
                    pair = theme.get(column) if isinstance(theme, dict) else None
                    if isinstance(pair, list) and len(pair) == 2:
                        points = {year: percent_value(cell) for year, cell in zip(years, pair)}
                        points = {year: share for year, share in points.items() if share is not None}
                        if points:
                            found.append((f"{theme.get('name')} {column}", points))
        for key, item in value.items():
            if key not in ("rows", "columns"):
                found.extend(yearly_series(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(yearly_series(item))
    return found


def year_figures(sentence: str) -> list[tuple[str, list[str], float, float, bool]]:
    """The figures a sentence attaches to years, as (its words, the years, low, high, whether each
    end is a year's own value). A band ("22% to 26% from 2011 to 2018") must hold every year in its
    span; a change ("rose from 11% to 19% between 2020 and 2021") gives the first year's value and
    the last's; a chain ("from 24% to 22% to 19%" over 2017-2019) gives each year's value in turn,
    and is skipped when its values don't match its years one for one; a figure for a list of years
    ("49% in 2014 and 2015") must be each one's value. "About" or "around" allows two points either
    way."""
    figures = []
    taken = sentence
    for match in BAND.finditer(sentence):
        low, high = (float(value) for value in (match["low"] or match["low2"], match["high"] or match["high2"]))
        chain = CHAIN.match(sentence, match.end())
        values = [low, high] + [float(value) for value in re.findall(r"\d+(?:\.\d+)?", chain[0] if chain else "")]
        end = chain.end() if chain else match.end()
        # Blanked with a mark a list of years can't run across ("5% in 2009 and [band] in 2020").
        taken = taken[:match.start()] + "#" * (end - match.start()) + taken[end:]
        # The span is looked for after the band, then before it, without crossing another share.
        after = re.split(r"\d%", sentence[end:])[0]
        before = re.split(r"\d%", sentence[:match.start()])[-1]
        span, offset = YEAR_SPAN.search(after), end
        if not span:
            span, offset = YEAR_SPAN.search(before), match.start() - len(before)
        if not span:
            continue
        first, last = span_years(span)
        span_start, span_end = offset + span.start(), offset + span.end()
        hedged = bool(HEDGE.search(sentence[max(0, match.start() - 12):match.start()]))
        slack = 2 if hedged else 0
        # A change is "rose from 11% to 19%"; "rose to 30-36%" is a band reached, not a change.
        change = bool(
            CHANGE_VERB.search(sentence[max(0, match.start() - 30):match.start()])
            and re.search(r"\bfrom\s*$", sentence[:match.start()])
            and re.search(r"\bto\b", match[0])
        )
        words = sentence[min(match.start(), span_start):max(end, span_end)].strip()
        if len(values) > 2:
            if len(values) == last - first + 1:
                figures.extend(
                    (words, [str(year)], value - slack, value + slack, True)
                    for year, value in zip(range(first, last + 1), values)
                )
        elif change:
            figures.append((words, [str(first)], low - slack, low + slack, True))
            figures.append((words, [str(last)], high - slack, high + slack, True))
        else:
            years = [str(year) for year in range(first, last + 1)]
            figures.append((words, years, min(low, high) - slack, max(low, high) + slack, False))
    for match in LISTED_YEARS.finditer(taken):
        if taken[max(0, match.start() - 1):match.start()] == "<":
            continue
        years = sorted(years_in(match["years"]))
        slack = 2 if HEDGE.search(taken[max(0, match.start() - 12):match.start()]) else 0
        value = float(match["value"])
        figures.append((match[0].strip(), years, value - slack, value + slack, True))
    return figures


EXCEPTION = re.compile(r"\b(?:apart from|except(?: for| in)?|other than|but not|save for)\b", re.IGNORECASE)


def misread_years(answer: str, results: list[str]) -> list[str]:
    """Figures the answer gives for years that the yearly series in its tool results contradict:
    "49% in 2014 and 2015" when 2014 was 48%, or "22% to 26% from 2011 to 2018" when 2012 was 18%.
    A figure is right when one series holds it in every year it names. It is flagged when no series
    does but one has the figure, or a value within it, in some year: the series the answer was
    reading. A figure matching no series at all (from another tool) is not flagged."""
    series = []
    for result in results:
        try:
            series.extend(yearly_series(json.loads(result)))
        except ValueError:
            continue
    problems = []
    for sentence in answer_sentences(answer):
        # "30–36% in every year from 2010 to 2017, apart from 29% in 2012": the span's figure doesn't
        # cover the year excepted, which has a figure of its own.
        exception = EXCEPTION.search(sentence)
        excepted = years_in(sentence[exception.end():]) if exception else set()
        for words, years, low, high, _ in year_figures(sentence):
            if exception and sentence.find(words) < exception.start():
                years = [year for year in years if year not in excepted]
                if not years:
                    continue
            within = [
                (name, points) for name, points in series
                if all(year in points for year in years)
            ]
            if any(all(low <= points[year] <= high for year in years) for _, points in within):
                continue
            read = [
                (name, points) for name, points in within
                if any(low <= share <= high for share in points.values())
            ]
            if not read:
                continue
            name, points = max(read, key=lambda item: sum(low <= item[1][year] <= high for year in years))
            wrong = ", ".join(f"{year}: {points[year]:g}%" for year in years if not low <= points[year] <= high)
            problems.append(f"{words!r} ({name} {wrong})")
    return problems


def shown_reviews(value: object) -> dict[int, str]:
    """Every review in a tool result, as {id: text}: any object with an id and a text."""
    found: dict[int, str] = {}
    if isinstance(value, dict):
        if isinstance(value.get("id"), int) and isinstance(value.get("text"), str):
            found[value["id"]] = value["text"]
        for item in value.values():
            found.update(shown_reviews(item))
    elif isinstance(value, list):
        for item in value:
            found.update(shown_reviews(item))
    return found


def comparable(text: str) -> str:
    """Text reduced to its lowercase words, so a quote matches whatever its spacing, punctuation,
    curly apostrophes or capitals."""
    return " " + " ".join(re.findall(r"[a-z0-9]+", text.lower().replace("’", "'").replace("'", ""))) + " "


def contains(text: str, parts: list[str]) -> bool:
    """Whether a comparable text holds every part of a quote, also with the spaces taken out, since a
    quote may fix a review's run-together words ("nothingmore")."""
    return all(part in text for part in parts) or all(
        part.replace(" ", "") in text.replace(" ", "") for part in parts
    )


def misquoted(answer: str, results: list[str]) -> list[str]:
    """Quotes the answer attributes to reviews that don't contain them. A quote is checked against
    the reviews its sentence cites (a citation right after a sentence that ends in a quote, as in
    '"Too loud." [r:5]', belongs to that sentence). It passes when one of them contains it word for
    word, apart from spacing, punctuation, capitals and square-bracketed edits ("run[s]"), an ellipsis
    splitting it into parts that must each be there. Sentences citing no review, and citations of reviews not in this turn's results
    (cited in an earlier turn), aren't checked. A flagged quote is marked "reworded" when most of its
    words are in a cited review (a word added, dropped or corrected), or names the shown review it
    came from."""
    reviews: dict[int, str] = {}
    for result in results:
        try:
            reviews.update(shown_reviews(json.loads(result)))
        except ValueError:
            continue
    texts = {review_id: comparable(text) for review_id, text in reviews.items()}
    problems = []
    for piece in cited_pieces(answer):
        quotes = [quote[1:-1] for quote in QUOTED.findall(piece)]
        cited = [int(review_id) for review_id in re.findall(r"\[r:(\d+)\]", piece)]
        checkable = [review_id for review_id in cited if review_id in texts]
        if not quotes or not checkable:
            continue
        for quote in quotes:
            # Square brackets mark an editor's change ("run[s]"), which isn't the review's.
            parts = [comparable(part) for part in re.split(r"\.\.\.|…", re.sub(r"\[[^\]]*\]", "", quote))]
            parts = [part for part in parts if part.strip()]
            if not parts or any(contains(texts[review_id], parts) for review_id in checkable):
                continue
            words = " ".join(parts).split()
            present = max(sum(f" {word} " in texts[review_id] for word in words) / len(words) for review_id in checkable)
            source = next((review_id for review_id, text in texts.items() if contains(text, parts)), None)
            cited_list = ", ".join(f"r:{review_id}" for review_id in checkable)
            if source:
                where = f"from r:{source}"
            elif present >= 0.6:
                where = "reworded"
            else:
                where = "in no review shown"
            problems.append(f"{quote!r} cited to {cited_list}: {where}")
    return problems


NUMBER_WORDS = {
    word: value for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
        "sixteen seventeen eighteen nineteen twenty".split()
    )
}


COUNT = r"\d[\d,]*|" + "|".join(NUMBER_WORDS)


# "3 of the 10", "Four of the 10 newest", "127 of the 168 one-star reviews".
PART_OF = re.compile(rf"\b(?P<part>{COUNT})\s+of\s+(?:the\s+|these\s+|those\s+)?(?P<whole>{COUNT})\b", re.IGNORECASE)


# "Two reviewers said", "3 reviews describe": a number of reviewers saying something, not a count
# from a tool ("28 reviews mention it", "the 62 reviews").
SOME_REVIEWERS = re.compile(
    rf"(?<!\bof )(?<!\bthe )(?<!\ball )(?<!\bthese )(?<!\bthose )"
    rf"\b(?P<count>{COUNT})\s+(?:other\s+|more\s+)?(?:reviewers|reviews|people|customers|users|diners|guests)\s+"
    r"(?:also\s+|both\s+|all\s+)?"
    r"(?:said|say|says|wrote|write|called|call|describe[ds]?|complain(?:ed|s)?|found|find|felt|feel|"
    r"report(?:ed|s)?|note[ds]?|praise[ds]?|like[ds]?|love[ds]?|thought|think|want(?:ed|s)?|ask(?:ed|s)?)\b",
    re.IGNORECASE,
)


# What follows "6 of the 8" when it counts what the reviews read say: "also praise", "say", "describe".
# Within its clause: "7 of the 8 are negative, and they describe" and "(3 of 3) draw" are not.
SAYING = re.compile(
    r"[^.,;:()]{0,40}?\b(?:also\s+|still\s+|all\s+)?(?:praise|say|said|describe|mention|complain|call|note|like|"
    r"love|blame|find|found|want|recommend|wish)\w*\b",
    re.IGNORECASE,
)


EXAMPLES_ONLY = re.compile(r"\b(?:such as|for example|for instance|e\.g\.|including|among them|of them)\b", re.IGNORECASE)


def count_value(text: str) -> int:
    return NUMBER_WORDS[text.lower()] if text.lower() in NUMBER_WORDS else int(text.replace(",", ""))


def counted_sets(value: object) -> list[tuple[int, dict[str, set[int]]]]:
    """Every set of reviews a tool result counts by theme, as (how many reviews, {theme name: the
    counts it may be given}): the reviews a search listed (`listed`, each theme's total and its count
    of each sentiment), the reviews count_reviews counted (`themes_they_raise`), the reviews a
    filtered theme list counted (`counted_reviews`, each theme's total and sentiments), and a theme's
    reviews theme_items counted by item (`theme_reviews`, each item's total and sentiments; and each
    item's own reviews by sentiment, for "31 of its 40 reviews are negative")."""
    found = []
    if isinstance(value, dict):
        if isinstance(value.get("listed"), int) and isinstance(value.get("by_theme"), dict):
            found.append((value["listed"], {
                name: {sum(counts.values()), *counts.values()} for name, counts in value["by_theme"].items()
            }))
        if isinstance(value.get("reviews"), int) and isinstance(value.get("themes_they_raise"), list):
            found.append((value["reviews"], {theme["name"]: {theme["reviews"]} for theme in value["themes_they_raise"]}))
        if isinstance(value.get("counted_reviews"), int) and isinstance(value.get("themes"), list):
            found.append((value["counted_reviews"], {
                theme["name"]: {theme["reviews"], *theme.get("sentiment", {}).values()}
                for theme in value["themes"] if "name" in theme and "reviews" in theme
            }))
        if isinstance(value.get("theme_reviews"), int) and isinstance(value.get("items"), list):
            items = [*value["items"], *([value["theme_itself"]] if value.get("theme_itself") else [])]
            found.append((value["theme_reviews"], {
                item["name"]: {item["reviews"], *item.get("sentiment", {}).values()} for item in items
            }))
            found.extend((item["reviews"], {item["name"]: set(item.get("sentiment", {}).values())}) for item in items)
        for item in value.values():
            found.extend(counted_sets(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(counted_sets(item))
    return found


def cited_pieces(answer: str) -> list[str]:
    """The answer's sentences with their citations, ending at . ! or ? (also inside a closing quote).
    Citations that open a piece belong to the one before, unless the piece goes on without a new
    sentence: in "[r:5] says ..." the citation is the sentence's own subject."""
    pieces: list[str] = []
    for piece in re.split(r"(?<=[.!?])\s+|(?<=[.!?][\"”])\s+|\n+", answer):
        leading = re.match(r"(?:\s*\[r:\d+\])+[.,;]?(?=\s*(?:$|[A-Z\"“*-]))", piece)
        if leading and pieces:
            pieces[-1] += leading[0]
            piece = piece[leading.end():]
        if piece.strip():
            pieces.append(piece)
    return pieces


def sentiment_counted_sets(value: object) -> list[tuple[int, dict[str, int]]]:
    """Every list of a theme's reviews a tool counted by sentiment (theme_reviews' `listed`), as (how
    many reviews, {sentiment: count})."""
    found = []
    if isinstance(value, dict):
        if isinstance(value.get("listed"), int) and isinstance(value.get("by_sentiment"), dict):
            found.append((value["listed"], value["by_sentiment"]))
        for item in value.values():
            found.extend(sentiment_counted_sets(item))
    elif isinstance(value, list):
        for item in value:
            found.extend(sentiment_counted_sets(item))
    return found


def known_names(results: list[str]) -> set[str]:
    """Every theme and item name in the tool results, lowercased."""
    names: set[str] = set()

    def walk(value: object) -> None:
        if isinstance(value, dict):
            if isinstance(value.get("name"), str):
                names.add(value["name"].lower())
            if isinstance(value.get("by_theme"), dict):
                names.update(name.lower() for name in value["by_theme"])
            if isinstance(value.get("themes"), dict):    # a review's themes: {name: sentiment}
                names.update(name.lower() for name in value["themes"])
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for result in results:
        try:
            walk(json.loads(result))
        except ValueError:
            continue
    return names


def inside_longer(name: str, names: set[str], context: str) -> bool:
    """Whether the name is in the context only as part of a longer known name there: the item
    "service" in "Waitstaff service", "buffering" in "Live stream buffering and connection"."""
    name = name.lower()
    longer = [other for other in names if other != name and name in other and other in context]
    remaining = context
    for other in sorted(longer, key=len, reverse=True):
        remaining = remaining.replace(other, " ")
    return bool(longer) and name not in remaining


def miscounted(answer: str, results: list[str]) -> list[str]:
    """Small counts the answer gets wrong. "N of the M", where M is a set of reviews a tool counted by
    theme and the line names one of its themes, must be one of those themes' counts (its total or a
    sentiment's): "Four of the 10 newest reviews raise Push notifications" when by_theme gives 3. The
    line is the context, so a list item's bold theme name counts. A sentence that says "Two reviewers"
    (or reviews, people...) said something and cites reviews must cite at least that many, unless it
    gives examples ("such as"). A count of what the reviews read say ("6 of the 8 also praise the
    food", which prompt v21 asks to cite in full) must cite exactly that many; one that does is a hand
    count of something no tag records, so it isn't held to the themes' counts (v19's "7 of the 8 still
    praise the food" was checked against the Food theme's 1 of 8)."""
    problems = []
    hand_counted = set()
    for piece in cited_pieces(QUOTED.sub('""', answer)):
        cited = set(re.findall(r"\[r:(\d+)\]", piece))
        text = re.sub(r"\[r:\d+\]", "", piece)
        if EXAMPLES_ONLY.search(text):
            continue
        # Out of a list read (20 at most), not a tool's count of a theme ("15 of the 127 reviews mention
        # the manager" is theme_items', and needs no citation).
        for match in PART_OF.finditer(text):
            part, whole = count_value(match["part"]), count_value(match["whole"])
            if 1 < part <= whole <= 20 and SAYING.match(text, match.end()):
                hand_counted.add(match[0])
                if len(cited) != part:
                    problems.append(f"{match[0]!r} citing {len(cited)}")
    sets = []
    sentiment_sets: list[tuple[int, dict[str, int]]] = []
    for result in results:
        try:
            parsed = json.loads(result)
        except ValueError:
            continue
        sets.extend(counted_sets(parsed))
        sentiment_sets.extend(sentiment_counted_sets(parsed))
    names = known_names(results)
    for line in re.sub(r"\[r:\d+\]", "", QUOTED.sub('""', answer)).splitlines():
        heading = re.match(r"\s*(?:[-*]\s+)?\*\*(.+?)\*\*", line)
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            for match in PART_OF.finditer(sentence):
                if match[0] in hand_counted:
                    continue
                part, whole = count_value(match["part"]), count_value(match["whole"])
                # The count's own clause, and its line's heading: a name elsewhere in the sentence is
                # another count's ("table spacing (5 of 5 negative), music (4 of 5 negative)"), and
                # a theme named before a comma is the set the count is of, not one of its items ("In
                # the theme Live stream buffering and connection, 316 of 350 are negative").
                # Commas inside brackets don't end a clause: "(servers, service, waitress) appears in 107".
                unbracketed = re.sub(r"\([^()]*\)", lambda found: re.sub(r"[,;:]", " ", found[0]), sentence)
                before = re.split(r"[,;:]", unbracketed[:match.start()])[-1]
                after = re.split(r"[,;:]", unbracketed[match.end():])[0]
                context = f"{heading[1] if heading else ''} {before} {after}".lower()
                # Every set of that size naming the sentence's themes; the count must fit one of them
                # (a list made again without a review is the same size as the first).
                candidates = []
                # A clause that names nothing ("Of the Checkout page's reviews, 30 of the 40 are
                # negative") is about a set named earlier in the sentence: an item's own reviews (a
                # set of one name) are matched against the whole sentence.
                clause_names_nothing = not any(name in context for name in names)
                sentence_context = f"{heading[1] if heading else ''} {sentence}".lower()
                for total, themes in sets:
                    if total != whole:
                        continue
                    where = sentence_context if clause_names_nothing and len(themes) == 1 else context
                    # A theme every one of the reviews raises is the one they were chosen by.
                    named = {
                        name: counts for name, counts in themes.items()
                        if name.lower() in where and whole not in counts and not inside_longer(name, names, where)
                    }
                    if named:
                        candidates.append(named)
                # A short name can stand for a longer one in the same set: "137 of the 698 name the
                # cake" is the pineapple upside down cake's count, not that of the item called "cake".
                shortened = {name.lower() for named in candidates for name in named}
                longer_fits = any(
                    part in counts
                    for total, themes in sets if total == whole
                    for name, counts in themes.items()
                    if any(short in name.lower() and short != name.lower() for short in shortened)
                )
                if candidates and not longer_fits and not any(
                    part in counts for named in candidates for counts in named.values()
                ):
                    given = ", ".join(f"{name}: {max(counts)}" for name, counts in candidates[0].items())
                    problems.append(f"{match[0]!r} ({given} of the {whole})")
                # A theme's reviews counted by sentiment: "6 of the 8 are negative" must be by_sentiment's
                # negative count (or, naming several, their sum).
                # Only a sentiment the count is said to have ("6 of the 8 are negative"), not one
                # describing the reviews it is out of ("In the positive reviews I read, 3 of 4 ...").
                named_sentiments = [word.lower() for word in re.findall(r"\b(positive|negative|mixed|neutral)\b", after, re.IGNORECASE)]
                if not named_sentiments:
                    continue
                counted = [counts for total, counts in sentiment_sets if total == whole]
                if counted and not any(
                    part in {*(counts.get(name, 0) for name in named_sentiments),
                             sum(counts.get(name, 0) for name in set(named_sentiments))}
                    for counts in counted
                ):
                    given = ", ".join(f"{name}: {counted[0].get(name, 0)}" for name in dict.fromkeys(named_sentiments))
                    problems.append(f"{match[0]!r} ({given} of the {whole})")
    for piece in cited_pieces(QUOTED.sub('""', answer)):
        cited = set(re.findall(r"\[r:(\d+)\]", piece))
        if not cited or EXAMPLES_ONLY.search(piece):
            continue
        for match in SOME_REVIEWERS.finditer(piece):
            count = count_value(match["count"])
            if 1 < count <= 20 and len(cited) < count:
                problems.append(f"{match[0]!r} citing {len(cited)}")
    return problems


# "correction:", "I mean", "sorry": the answer streams and can't be edited, so a slip the model
# noticed was fixed in the text, where the user sees both. Not "significant after correction (for
# testing every theme)", the statistical correction.
SELF_CORRECTION = re.compile(
    r"(?<!after )\bcorrection\b(?!\s+for\b)|\bI mean\b|\bsorry\b|\bI misspoke\b|\blet me correct\b|\bscratch that\b|\bI meant\b|"
    r"\bactually,? (?:it|that|the) (?:is|was)\b",
    re.IGNORECASE,
)


# A line that opens with a count and introduces a list: "Three small topics also rate low:",
# "The two themes that ...:". Only at the start, so "In the 8 reviews I read, all 8 ...:" (whose list
# is of points, not of the 8) isn't taken. Nor a count of reviews ("The 5 reviews I read all
# complain …:" lists their points), nor a year ("The 2017 data …").
LIST_COUNT = re.compile(
    rf"^(?:the\s+|these\s+|those\s+|its\s+|their\s+|other\s+)?(?P<count>{COUNT})\b"
    r"(?!\s+(?:\S+\s+)?(?:reviews|reviewers|people|customers|users)\b)(?!\d)",
    re.IGNORECASE,
)


# "fell from 13% in 2014 to 16% in 2015": a change whose verb says the opposite of its numbers.
CHANGE = re.compile(
    r"\b(?P<verb>fell|falls?|dropped|drops?|declined|declines?|decreased|decreases?|eased|eases?|shrank|shrinks?|"
    r"rose|rises?|risen|increased|increases?|climbed|climbs?|grew|grows?|jumped|jumps?)\s+"
    r"(?:\w+\s+){0,2}?from\s+(?P<first>\d+(?:\.\d+)?)%(?:\s+in\s+\d{4})?\s+to\s+(?P<second>\d+(?:\.\d+)?)%",
    re.IGNORECASE,
)


FALLING = re.compile(r"fell|fall|drop|declin|decreas|eas|shr", re.IGNORECASE)


def wrong_directions(answer: str) -> list[str]:
    """Changes described with a verb that contradicts their numbers ("fell from 13% to 16%")."""
    problems = []
    for match in CHANGE.finditer(QUOTED.sub('""', answer)):
        first, second = float(match["first"]), float(match["second"])
        falling = bool(FALLING.match(match["verb"]))
        if (falling and second > first) or (not falling and second < first):
            problems.append(match[0])
    return problems


def self_corrections(answer: str) -> list[str]:
    """Sentences in which the answer corrects itself."""
    return [sentence.strip()[:160] for sentence in answer_sentences(answer) if SELF_CORRECTION.search(sentence)]


def list_count_mismatches(answer: str) -> list[str]:
    """A line that opens with a count and ends with a colon, followed by a list of another length
    ("Three small emerging topics …:" then two items). Nested items are not counted."""
    lines = answer.splitlines()
    mismatches = []
    for index, line in enumerate(lines):
        text = line.strip()
        match = LIST_COUNT.match(text)
        if not text.endswith(":") or match is None:
            continue
        items = 0
        for following in lines[index + 1:]:
            if re.match(r"(?:[-*]|\d+\.)\s", following):  # a top-level item, not indented
                items += 1
            elif following.strip() and not following.startswith((" ", "\t")):
                break
        stated = count_value(match.group("count"))
        if items and items != stated and stated <= 50:
            mismatches.append(f"says {stated}, lists {items}: {text[:100]!r}")
    return mismatches


# The checks an answer is put through before it is shown, by the name its findings are given under.
# A finding is a lead for the correction, which keeps a sentence the evidence doesn't show wrong: the
# range check has flagged a stated low written as "none" (0%) and a band given as "85–95%".
ANSWER_CHECKS = {
    "a figure for years the yearly series contradicts": misread_years,
    "a series described without its high or low": missing_range_ends,
    "a quote its review doesn't contain": misquoted,
    "a count the tools' counts or its citations contradict": miscounted,
}
TEXT_CHECKS = {
    "a change whose word contradicts its numbers": wrong_directions,
    "the answer correcting itself": self_corrections,
    "a count that introduces a list of another length": list_count_mismatches,
}


def code_findings(answer: str, results: list[str]) -> list[tuple[str, str]]:
    """Every finding of the checks above, as (what the check looks for, the finding)."""
    findings = [(name, finding) for name, check in ANSWER_CHECKS.items() for finding in check(answer, results)]
    findings += [(name, finding) for name, check in TEXT_CHECKS.items() for finding in check(answer)]
    return findings
