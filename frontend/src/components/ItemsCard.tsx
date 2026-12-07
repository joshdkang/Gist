"use client";

import { useQuery } from "@tanstack/react-query";
import { useRef, useState } from "react";

import { card, ErrorNote, Loading } from "@/components/ui";
import { api } from "@/lib/api";
import { formatNumber, SENTIMENTS } from "@/lib/format";
import { ITEM_ORDERS, itemFigure, type ItemOrder, rankItems } from "@/lib/items";
import { appendSearch, type Search } from "@/lib/periodFilter";
import { appendRatingFilter } from "@/lib/ratingFilter";
import type { ItemSummary, RatingFilter, SentimentCounts, ThemeItems } from "@/lib/types";

/** Items shown before "Show all": two columns of five. */
const TOP = 10;

const capitalize = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

/** The list in blocks of TOP, each shown as two columns. */
const blocks = (items: ItemSummary[]) =>
  Array.from({ length: Math.ceil(items.length / TOP) }, (_, index) => items.slice(index * TOP, (index + 1) * TOP));

/** One item's reviews by their sentiment about it, as shares of a full-length bar. */
function ItemBar({ counts }: { counts: SentimentCounts }) {
  return (
    <span className="flex h-2 w-full overflow-hidden rounded-[2px]" aria-hidden="true">
      {SENTIMENTS.map(({ key, bar }) =>
        counts[key] ? <span key={key} className={`${bar} h-full`} style={{ width: `${(counts[key] / counts.total) * 100}%` }} /> : null,
      )}
    </span>
  );
}

/**
 * The items within a theme: the things its reviews name ("lemon tart", "check-in"), each counted
 * once per review with the review's sentiment about it, ranked in two columns that read down the
 * first, then the second. Selecting one makes the page show that item's trend and reviews. Counts
 * follow the page's rating filter and search, as the trend does. Hidden while none of the theme's
 * reviews has been read for items (rare emerging topics, or extraction not run yet).
 */
export function ItemsCard({
  entityId,
  themeId,
  ratingFilter,
  search,
  selected,
  onSelect,
  className = "",
}: {
  entityId: string;
  themeId: number;
  ratingFilter: RatingFilter | null;
  search: Search | null;
  selected: number | null;
  onSelect: (item: ItemSummary | null) => void;
  className?: string;
}) {
  const [order, setOrder] = useState<ItemOrder>("reviews");
  const [find, setFind] = useState("");
  // "Show all" keeps the list the height the top 10 took and scrolls it, so the card doesn't grow.
  const [listHeight, setListHeight] = useState<number | null>(null);
  const showAll = listHeight !== null;
  const list = useRef<HTMLDivElement>(null);
  const params = appendSearch(appendRatingFilter(new URLSearchParams(), ratingFilter), search);
  const items = useQuery({
    queryKey: ["theme-items", entityId, themeId, ratingFilter, search],
    queryFn: () => api<ThemeItems>(`/entities/${entityId}/themes/${themeId}/items?${params}`),
    placeholderData: (previous) => previous,
  });

  if (items.error) return <section className={`${card} px-5 py-4 ${className}`}><ErrorNote error={items.error} /></section>;
  if (items.isPending) return <section className={`${card} px-5 py-4 ${className}`}><Loading label="Loading items…" /></section>;
  const data = items.data;
  if (data.extracted_reviews === 0) return null;

  const ranked = rankItems(data.items, order);
  const wanted = find.trim().toLowerCase();
  const matching = wanted ? ranked.filter((item) => item.name.toLowerCase().includes(wanted)) : ranked;
  const shown = showAll || wanted ? matching : matching.slice(0, TOP);
  const caption = ITEM_ORDERS.find((option) => option.key === order)!.caption;
  const itself = data.theme_itself;
  const [firstName, ...otherNames] = data.theme_itself_names.map((name) => name.name);

  return (
    <section aria-label="Items" className={`${card} flex flex-col ${className}`}>
      <div className="flex flex-col gap-2.5 border-b border-line px-5 pt-4 pb-3">
        <div>
          <h2 className="text-lg font-semibold">Items</h2>
          <p className="text-[13px] text-muted">
            The things these reviews name, each counted once per review.{" "}
            {formatNumber(data.reviews_with_items)} of {formatNumber(data.theme_reviews)} reviews name at least one.
            {data.extracted_reviews < data.theme_reviews &&
              ` Items have been read for ${formatNumber(data.extracted_reviews)} of them so far.`}{" "}
            Select one to see its trend and its reviews.
          </p>
        </div>
        <div className="grid grid-cols-2 gap-2.5">
          <label className="flex flex-col gap-1 text-[13px] text-muted">
            Rank by
            <select
              value={order}
              onChange={(event) => setOrder(event.target.value as ItemOrder)}
              className="h-9 rounded-lg border border-line-strong bg-surface px-2 text-sm text-fg"
            >
              {ITEM_ORDERS.map((option) => (
                <option key={option.key} value={option.key}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
          <label className="flex flex-col gap-1 text-[13px] text-muted">
            Find
            <input
              type="search"
              value={find}
              onChange={(event) => setFind(event.target.value)}
              placeholder="An item's name"
              className="h-9 w-full rounded-lg border border-line-strong bg-surface px-2.5 text-sm text-fg"
            />
          </label>
        </div>
      </div>
      <p className="px-5 pt-2.5 text-[13px] text-muted">{caption}</p>
      {/* Blocks of ten, each two columns reading down the first, then the second (1-5 beside 6-10,
          then 11-15 beside 16-20), so a long list keeps its order as it scrolls. */}
      <div
        ref={list}
        className={`flex flex-1 flex-col gap-y-0.5 px-2.5 pt-2 pb-1 ${showAll && !wanted ? "overflow-y-auto" : ""}`}
        style={showAll && !wanted ? { height: listHeight ?? undefined, flex: "none" } : undefined}
      >
        {blocks(shown).map((block) => (
          <div
            key={block[0].id}
            className="grid grid-flow-col grid-cols-2 gap-x-2.5 gap-y-0.5"
            style={{ gridTemplateRows: `repeat(${Math.ceil(block.length / 2)}, auto)` }}
          >
            {block.map((item) => {
              const isSelected = item.id === selected;
              return (
                <button
                  key={item.id}
                  type="button"
                  aria-pressed={isSelected}
                  onClick={() => onSelect(isSelected ? null : item)}
                  className={`flex min-w-0 flex-col gap-1.5 rounded-lg border px-2 py-2 text-left hover:bg-subtle ${
                    isSelected ? "border-primary bg-subtle" : "border-transparent"
                  }`}
                >
                  <span className="flex w-full items-baseline gap-1.5">
                    <span className="w-5 shrink-0 text-right text-xs text-muted">{ranked.indexOf(item) + 1}</span>
                    <span className="min-w-0 flex-1 truncate font-medium" title={item.name}>
                      {capitalize(item.name)}
                    </span>
                    <span className="text-sm whitespace-nowrap tabular-nums">{itemFigure(item, order, data.theme_reviews)}</span>
                  </span>
                  <span className="flex w-full pl-[26px]">
                    <ItemBar counts={item.sentiment} />
                  </span>
                </button>
              );
            })}
          </div>
        ))}
      </div>
      {shown.length === 0 && (
        <p className="px-5 pb-2 text-sm text-muted">{wanted ? `No item matches “${find.trim()}”.` : "No items named yet."}</p>
      )}
      {(itself || matching.length > TOP) && (
        <div className="flex items-center justify-between gap-4 border-t border-subtle px-5 pt-3 pb-4">
          {itself ? (
            <p
              className="text-[13px] text-muted"
              title="Grouping marked these names as naming the theme itself. They are listed here rather than ranked, since the mark can be wrong for a theme with two subjects."
            >
              Named as the theme itself, so not ranked: <strong className="text-fg">{firstName}</strong>
              {otherNames.length > 0 && `, ${otherNames.slice(0, 5).join(", ")}`}
              {otherNames.length > 5 && ` and ${otherNames.length - 5} more`}. {formatNumber(itself.review_count)}{" "}
              {itself.review_count === 1 ? "review" : "reviews"}.
            </p>
          ) : (
            <span />
          )}
          {matching.length > TOP && !wanted && (
            <button
              type="button"
              onClick={() => setListHeight(showAll ? null : (list.current?.offsetHeight ?? 400))}
              className="h-9 shrink-0 rounded-lg border border-line-strong bg-surface px-3.5 text-sm"
            >
              {showAll ? `Show the top ${TOP}` : `Show all ${formatNumber(matching.length)} items`}
            </button>
          )}
        </div>
      )}
    </section>
  );
}
