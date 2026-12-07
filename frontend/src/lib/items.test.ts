import { describe, expect, it } from "vitest";

import { itemFigure, rankItems } from "@/lib/items";
import type { ItemSummary } from "@/lib/types";

function item(name: string, positive: number, negative: number, mixed = 0, neutral = 0): ItemSummary {
  const total = positive + negative + mixed + neutral;
  return { id: name.length, name, review_count: total, share: 0, sentiment: { positive, negative, mixed, neutral, total } };
}

const cake = item("cake", 115, 10, 6, 6); // 137
const pie = item("pie", 8, 3); // 11
const sorbet = item("sorbet", 4, 4); // 8: too few for a share
const tart = item("tart", 8, 3); // 11, ties with pie

describe("rankItems", () => {
  it("ranks by reviews, then by name on a tie", () => {
    expect(rankItems([pie, sorbet, tart, cake], "reviews").map((each) => each.name)).toEqual(["cake", "pie", "tart", "sorbet"]);
  });

  it("ranks by one sentiment's count", () => {
    expect(rankItems([pie, sorbet, cake], "negative").map((each) => each.name)).toEqual(["cake", "sorbet", "pie"]);
  });

  it("ranks by negative share only items named often enough", () => {
    expect(rankItems([cake, pie, sorbet], "negative_share").map((each) => each.name)).toEqual(["pie", "cake"]);
  });
});

describe("itemFigure", () => {
  it("gives the count first, with what it is out of", () => {
    expect(itemFigure(cake, "reviews", 698)).toBe("137 (20%)");
    expect(itemFigure(cake, "positive", 698)).toBe("115 of 137");
    expect(itemFigure(pie, "negative_share", 698)).toBe("27% (3 of 11)");
  });
});
