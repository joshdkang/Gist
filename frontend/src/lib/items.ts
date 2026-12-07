import { formatPercent } from "@/lib/format";
import type { ItemSummary } from "@/lib/types";

/**
 * How the Items card ranks a theme's items, as the chat's `theme_items` tool can: by the reviews
 * that name each, by the reviews with one sentiment about it, or by the share of its own reviews
 * that are negative.
 */
export type ItemOrder = "reviews" | "positive" | "negative" | "mixed" | "negative_share";

export const ITEM_ORDERS: { key: ItemOrder; label: string; caption: string }[] = [
  { key: "reviews", label: "Most named", caption: "Reviews naming each item (share of the theme's reviews)." },
  { key: "positive", label: "Most positive", caption: "Reviews positive about each item, of all the reviews naming it." },
  { key: "negative", label: "Most negative", caption: "Reviews negative about each item, of all the reviews naming it." },
  { key: "mixed", label: "Most mixed", caption: "Reviews mixed about each item, of all the reviews naming it." },
  {
    key: "negative_share",
    label: "Highest share negative",
    caption: "The share of each item's reviews negative about it. Only items 10 or more reviews name: a share of a handful says little.",
  },
];

/** A share of an item's own reviews needs this many reviews behind it to rank (as in the chat's tool). */
export const MIN_ITEM_REVIEWS_FOR_SHARE = 10;

/** The items in the order chosen; ties go to the more named item, then the name. */
export function rankItems(items: ItemSummary[], order: ItemOrder): ItemSummary[] {
  const byName = (a: ItemSummary, b: ItemSummary) => b.review_count - a.review_count || a.name.localeCompare(b.name);
  if (order === "reviews") return [...items].sort(byName);
  if (order === "negative_share") {
    const share = (item: ItemSummary) => item.sentiment.negative / item.review_count;
    return items
      .filter((item) => item.review_count >= MIN_ITEM_REVIEWS_FOR_SHARE)
      .sort((a, b) => share(b) - share(a) || byName(a, b));
  }
  return [...items].sort((a, b) => b.sentiment[order] - a.sentiment[order] || byName(a, b));
}

/** The figure an item's row shows for the order, count first with what it is out of. */
export function itemFigure(item: ItemSummary, order: ItemOrder, themeReviews: number): string {
  if (order === "reviews") return `${item.review_count.toLocaleString("en-US")} (${formatPercent(item.review_count, themeReviews)})`;
  if (order === "negative_share") {
    return `${formatPercent(item.sentiment.negative, item.review_count)} (${item.sentiment.negative} of ${item.review_count})`;
  }
  return `${item.sentiment[order]} of ${item.review_count}`;
}
