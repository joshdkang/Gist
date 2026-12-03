import { describe, expect, it } from "vitest";

import { numberCitations, parseEvents, plainAnswer } from "@/lib/chat";

describe("parseEvents", () => {
  it("returns complete events and keeps the incomplete rest", () => {
    const { events, rest } = parseEvents(
      'event: conversation\ndata: {"id": 7}\n\nevent: text\ndata: {"delta": "Hel"}\n\nevent: te',
    );
    expect(events).toEqual([
      { event: "conversation", data: { id: 7 } },
      { event: "text", data: { delta: "Hel" } },
    ]);
    expect(rest).toBe("event: te");
  });

  it("joins an event split across chunks", () => {
    const first = parseEvents('event: tool\ndata: {"name": "theme_changes", ');
    expect(first.events).toEqual([]);
    const second = parseEvents(first.rest + '"label": "Comparing periods"}\n\n');
    expect(second.events).toEqual([{ event: "tool", data: { name: "theme_changes", label: "Comparing periods" } }]);
    expect(second.rest).toBe("");
  });

  it("reads Windows line endings", () => {
    expect(parseEvents("event: discard\r\ndata: {}\r\n\r\n").events).toEqual([{ event: "discard", data: {} }]);
  });
});

describe("numberCitations", () => {
  it("numbers citations by first appearance and reuses a number", () => {
    const { markdown, cited } = numberCitations("Slow [r:30][r:12]. Rude [r:30].", "a4-");
    expect(markdown).toBe("Slow [1](#a4-30)[2](#a4-12). Rude [1](#a4-30).");
    expect(cited).toEqual([30, 12]);
  });

  it("hides a citation cut off at the end while streaming", () => {
    expect(numberCitations("Slow [r:5", "a-", true).markdown).toBe("Slow ");
    expect(numberCitations("Slow [", "a-", true).markdown).toBe("Slow ");
    expect(numberCitations("Slow [r:5", "a-", false).markdown).toBe("Slow [r:5");
  });
});

describe("plainAnswer", () => {
  const review = { id: 30, title: "Long wait", snippet: "We waited an hour.", rating: 2, review_date: "2021-06-01T00:00:00Z" };

  it("drops the markdown and lists the cited reviews as footnotes", () => {
    expect(plainAnswer("**Waiting** is the complaint [r:30].\n- Slow [r:30]", [review])).toBe(
      "Waiting is the complaint [1].\n• Slow [1]\n\nReviews cited:\n[1] Long wait. We waited an hour. (Rated 2, Jun 1, 2021)",
    );
  });

  it("writes a table as tab-separated rows, and no footnotes without citations", () => {
    expect(plainAnswer("| Year | Share |\n|---|---:|\n| 2020 | **5%** |", [])).toBe("Year\tShare\n2020\t5%");
  });
});
