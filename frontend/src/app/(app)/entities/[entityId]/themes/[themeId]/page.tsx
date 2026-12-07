"use client";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useParams } from "next/navigation";
import { useMemo, useState } from "react";

import { ExportButton, smallButtonClass } from "@/components/ExportButton";
import { capitalize, FilterChip } from "@/components/FilterBar";
import { ItemsCard } from "@/components/ItemsCard";
import { RatingsCard } from "@/components/RatingsCard";
import { Highlighted, SearchBox, searchTerms } from "@/components/SearchBox";
import { SentimentBar, SentimentBreakdown } from "@/components/SentimentBar";
import { periodName, TrendChart, type TrendMode } from "@/components/TrendChart";
import { BackLink, buttonSecondary, card, ErrorNote, INTERVALS, Loading, Page, Toggle } from "@/components/ui";
import { ApiError, api } from "@/lib/api";
import { formatDate, formatNumber, formatPercent, SENTIMENTS, sentimentStyle } from "@/lib/format";
import { pageFilters, useChatPage } from "@/lib/chatPage";
import { useLayout } from "@/lib/layout";
import { useEntity, useThemes } from "@/lib/queries";
import {
  appendPeriodsFilter,
  appendSearch,
  describeFilters,
  describePeriodsFilter,
  describeSearch,
  filterQuery,
  readSearch, type Search
} from "@/lib/periodFilter";
import { appendThemeChoices } from "@/lib/reviewFilters";
import { appendRatingFilter, describeRatingFilter, readRatingFilter } from "@/lib/ratingFilter";
import type {
  ItemSummary,
  ItemTrend,
  RatingFilter,
  RatingSummary,
  Sentiment,
  SentimentCounts,
  ReviewItem,
  ThemeReview,
  ThemeSummary,
  ThemeTrend,
  TrendInterval,
} from "@/lib/types";
import { useUrlParams } from "@/lib/useUrlParams";

const PAGE_SIZE = 20;
const MODES: { key: TrendMode; label: string }[] = [
  { key: "count", label: "Reviews" },
  { key: "share", label: "% of reviews" },
  { key: "mix", label: "Sentiment mix" },
];
const MODE_HINTS: Record<TrendMode, string> = {
  count: "The theme's reviews in each period.",
  share: "The share of each period's reviews that raise the theme, so a busy period doesn't look like a surge.",
  mix: "How the theme's reviews in each period felt, each bar adding up to 100%.",
};
// With an item chosen, the trend is the item's, and a share is of the theme's reviews.
const ITEM_MODES: { key: TrendMode; label: string }[] = [
  { key: "count", label: "Reviews" },
  { key: "share", label: "% of the theme's reviews" },
  { key: "mix", label: "Sentiment mix" },
];
const ITEM_MODE_HINTS: Record<TrendMode, string> = {
  count: "The reviews naming the item in each period, by their sentiment about it.",
  share: "The share of each period's reviews of this theme that name the item.",
  mix: "How the reviews naming the item felt about it in each period, each bar adding up to 100%.",
};

function ReviewCard({
  review,
  row = false,
  terms = [],
  itemId = null,
}: {
  review: ThemeReview;
  row?: boolean;
  terms?: string[];
  /** The item chosen on the page, marked among the review's items. */
  itemId?: number | null;
}) {
  const [expanded, setExpanded] = useState(false);
  // With an item chosen, the label is the review's sentiment about it, which the chips filter on.
  const aboutItem = itemId === null ? undefined : review.items?.find((item) => item.id === itemId);
  const sentiment = aboutItem ? aboutItem.sentiment : review.sentiment;
  const style = sentiment ? sentimentStyle(sentiment) : null;
  const long = review.text.length > 600;
  return (
    <article
      className={`flex flex-col gap-2 ${row ? "border-b border-subtle px-5 py-4" : "rounded-[10px] border border-line px-4 py-3.5"}`}
    >
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[13px]">
        {style && (
          <span className={`flex items-center gap-1.5 font-semibold ${style.text}`}>
            <span className={`size-2.5 rounded-full ${style.bar}`} aria-hidden="true" />
            {style.label}
            {aboutItem && <span className="font-normal text-muted">about {aboutItem.name}</span>}
          </span>
        )}
        {review.rating !== null && <span>Rating {Number(review.rating)}</span>}
        {review.review_date && <span className="text-muted">{formatDate(review.review_date)}</span>}
      </div>
      {review.title && (
        <p className="font-semibold">
          <Highlighted text={review.title} terms={terms} />
        </p>
      )}
      <p className={`whitespace-pre-line ${expanded ? "" : "line-clamp-6"}`}>
        <Highlighted text={review.text} terms={terms} />
      </p>
      {long && (
        <button type="button" onClick={() => setExpanded(!expanded)} className="self-start text-sm text-link hover:underline">
          {expanded ? "Show less" : "Show more"}
        </button>
      )}
      <ReviewItems items={review.items ?? []} itemId={itemId} />
    </article>
  );
}

/** The items a review names under the theme, each with a dot for its sentiment about it. */
function ReviewItems({ items, itemId }: { items: ReviewItem[]; itemId: number | null }) {
  // A name that only names the theme itself ("dessert menu" under Desserts) says nothing more.
  const named = items.filter((item) => !item.theme_itself);
  if (named.length === 0) return null;
  return (
    <ul aria-label="Items" className="flex flex-wrap items-center gap-1.5 text-[13px]">
      <li className="text-muted">Items:</li>
      {named.map((item) => {
        const style = sentimentStyle(item.sentiment);
        return (
          <li
            key={item.id}
            title={`${style.label} about ${item.name}`}
            className={`flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 ${
              item.id === itemId ? "border-primary font-semibold" : "border-line"
            }`}
          >
            <span className={`size-2 rounded-full ${style.bar}`} aria-hidden="true" />
            {item.name}
            <span className="sr-only">({item.sentiment})</span>
          </li>
        );
      })}
    </ul>
  );
}

/** Trend periods chosen on the chart, with their reviews counted by sentiment. */
interface PeriodFilter {
  interval: TrendInterval;
  starts: string[];
  counts: SentimentCounts;
}

function Reviews({
  entityId,
  theme,
  item,
  onClearItem,
  periods,
  onClearPeriods,
  ratingFilter,
  onClearRating,
  search,
  onSearch,
  onClearUrlFilters,
  desktop,
}: {
  entityId: string;
  theme: ThemeSummary;
  /** The item chosen in the Items card: only reviews naming it, and the sentiment chips are about it. */
  item: ItemSummary | null;
  onClearItem: () => void;
  periods: PeriodFilter | null;
  onClearPeriods: () => void;
  ratingFilter: RatingFilter | null;
  onClearRating: () => void;
  search: Search | null;
  onSearch: (search: Search | null) => void;
  /** The rating filter and the search together, in one change to the URL. */
  onClearUrlFilters: () => void;
  desktop: boolean;
}) {
  const [filter, setFilter] = useState<Sentiment | "all">("all");
  // By relevance: on the theme's topic, varied, and in proportion to its sentiments (the API falls
  // back to newest when the entity's reviews aren't embedded).
  const [order, setOrder] = useState<"relevance" | "newest">("relevance");
  // With an item chosen, the sentiment chips are about the item, so a sentiment goes with it, not the theme.
  const chosen = filter === "all" ? [] : [filter];
  useChatPage({
    view: "theme",
    themes: [{ id: theme.id, sentiments: item ? [] : chosen }],
    ...(item && { items: [{ id: item.id, sentiments: chosen }] }),
    ...pageFilters(ratingFilter, periods, search),
  });
  const params = appendSearch(appendRatingFilter(new URLSearchParams({ limit: String(PAGE_SIZE) }), ratingFilter), search);
  const terms = searchTerms(search);
  if (item) params.set("item", String(item.id));
  if (filter !== "all") params.set(item ? "item_sentiment" : "sentiment", filter);
  params.set("order", order);
  if (periods) {
    params.set("interval", periods.interval);
    for (const start of periods.starts) params.append("period", start);
  }
  const reviews = useInfiniteQuery({
    queryKey: ["theme-reviews", entityId, theme.id, item?.id, filter, order, periods?.interval, periods?.starts, ratingFilter, search],
    queryFn: ({ pageParam }) =>
      api<ThemeReview[]>(`/entities/${entityId}/themes/${theme.id}/reviews?${params}&offset=${pageParam}`),
    initialPageParam: 0,
    getNextPageParam: (last, pages) => (last.length < PAGE_SIZE ? undefined : pages.length * PAGE_SIZE),
  });
  const shown = reviews.data?.pages.flat() ?? [];
  // The counts behind the chips: the chosen periods' bars, or the whole theme, or with an item chosen
  // its reviews by their sentiment about it (the trend is then the item's, so its bars count the same).
  const counts = periods?.counts ?? item?.sentiment ?? theme.sentiment;
  const total = filter === "all" ? counts.total : counts[filter];
  const filters: { key: Sentiment | "all"; label: string; count: number }[] = [
    { key: "all", label: "All", count: counts.total },
    ...SENTIMENTS.map(({ key, label }) => ({ key, label, count: counts[key] })),
  ];
  // The export takes the list's filters, without paging.
  const exportParams = new URLSearchParams(params);
  exportParams.delete("limit");
  exportParams.delete("order"); // the export lists newest first
  exportParams.set("theme_id", String(theme.id));
  const periodNames = periods
    ? [...periods.starts].sort().map((start) => periodName(start, periods.interval))
    : [];
  const orderLabel = order === "relevance" ? "by relevance" : "newest first";
  const naming = item ? ` naming ${item.name}` : "";
  const orderSelect = (
    <select
      value={order}
      onChange={(event) => setOrder(event.target.value as "relevance" | "newest")}
      aria-label="Order the reviews"
      title="Relevance: on the theme's topic, varied, and in proportion to its sentiments"
      className="h-8 rounded-lg border border-line-strong bg-surface px-2 text-sm"
    >
      <option value="relevance">Relevance</option>
      <option value="newest">Newest</option>
    </select>
  );
  const chips = (
    <div
      role="group"
      aria-label="Filter by sentiment"
      title={item ? `The reviews' sentiment about ${item.name}` : undefined}
      className="flex flex-wrap items-center gap-1.5"
    >
      {item && <span className="text-sm text-muted">About {item.name}:</span>}
      {filters.map((option) => (
        <button
          key={option.key}
          type="button"
          aria-pressed={filter === option.key}
          onClick={() => setFilter(option.key)}
          className={`rounded-full border px-3 py-1.5 text-sm ${
            filter === option.key ? "border-primary bg-primary text-on-primary" : "border-line-strong bg-surface"
          }`}
        >
          {option.label} <span className="opacity-80">{formatNumber(option.count)}</span>
        </button>
      ))}
    </div>
  );
  // The same reviews on the All reviews page: this theme ticked with the sentiment chosen here, and
  // the periods, ratings and search, where its other themes can be explored.
  const allReviewsParams = appendThemeChoices(
    appendSearch(appendRatingFilter(appendPeriodsFilter(new URLSearchParams(), periods), ratingFilter), search),
    new Map([[theme.id, filter === "all" ? [] : [filter]]]),
    "any",
  );
  // All reviews has no item filter, so with an item chosen the link would lose it: it is left out.
  const allReviewsLink = !item && (
    <Link
      href={`/entities/${entityId}/reviews?${allReviewsParams}`}
      className={smallButtonClass}
      title="These reviews on the All reviews page, with all their themes"
    >
      Open in All reviews
    </Link>
  );
  const exportButton = total > 0 && (
    <ExportButton
      path={`/entities/${entityId}/exports/reviews.csv?${exportParams}`}
      label={`Export ${formatNumber(total)} ${total === 1 ? "review" : "reviews"}`}
    />
  );
  const footer = shown.length > 0 && (
    <div className={`flex flex-wrap items-center justify-between gap-3 ${desktop ? "px-5 py-3.5" : ""}`}>
      <span className="text-sm text-muted">
        Showing {formatNumber(shown.length)} of {formatNumber(total)}{naming}, {orderLabel}
      </span>
      {reviews.hasNextPage && (
        <button
          type="button"
          onClick={() => reviews.fetchNextPage()}
          disabled={reviews.isFetchingNextPage}
          className={`${buttonSecondary} h-10`}
        >
          {reviews.isFetchingNextPage ? "Loading…" : "Load more"}
        </button>
      )}
    </div>
  );

  if (desktop) {
    const anyFilter = Boolean(item || periods || ratingFilter || search || filter !== "all");
    const what = filter === "all" ? "reviews" : `${filter} reviews`;
    return (
      <section className={`${card} min-w-0`}>
        {/* While any filter is on (periods, ratings, a search or a sentiment), the heading and its chips stay at the top
            of the window as the reviews scroll, so the filter stays in view (as the entity page's filter bar does). */}
        <div
          className={`flex flex-col gap-3 border-b border-line px-5 py-4 ${
            anyFilter ? "sticky top-0 z-10 rounded-t-xl bg-surface" : ""
          }`}
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 className="text-lg font-semibold">Reviews</h2>
              <p className="text-sm text-muted">
                {formatNumber(total)} {total === 1 ? what.replace(/s$/, "") : what}
                {naming}, {orderLabel}
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <SearchBox value={search} onSearch={onSearch} placeholder="Search these reviews" className="w-64" />
              {allReviewsLink}
              {exportButton}
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {chips}
            {orderSelect}
            {(item || periods || ratingFilter || search) && <span className="mx-1 h-5 w-px bg-line" aria-hidden="true" />}
            {item && <FilterChip label={`Names ${item.name}`} onRemove={onClearItem} />}
            {periods && (
              <FilterChip
                label={capitalize(describePeriodsFilter({ interval: periods.interval, starts: periods.starts }))}
                onRemove={onClearPeriods}
              />
            )}
            {ratingFilter && <FilterChip label={capitalize(describeRatingFilter(ratingFilter))} onRemove={onClearRating} />}
            {search && <FilterChip label={capitalize(describeSearch(search))} onRemove={() => onSearch(null)} />}
            {anyFilter && (
              <button
                type="button"
                onClick={() => {
                  setFilter("all");
                  onClearItem();
                  onClearPeriods();
                  onClearUrlFilters();
                }}
                className="px-1 py-1 text-sm text-link hover:underline"
              >
                Clear all
              </button>
            )}
          </div>
        </div>
        <ErrorNote error={reviews.error} />
        {reviews.isPending && <div className="px-5"><Loading label="Loading reviews…" /></div>}
        {reviews.isSuccess && shown.length === 0 && <p className="px-5 py-4 text-muted">No reviews match these filters.</p>}
        {shown.map((review) => (
          <ReviewCard key={review.id} review={review} row terms={terms} itemId={item?.id ?? null} />
        ))}
        {footer}
      </section>
    );
  }

  return (
    <section className={`${card} flex flex-col gap-4 px-5 py-4`}>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-3">
          <h2 className="font-semibold">Reviews</h2>
          {allReviewsLink}
          {exportButton}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {chips}
          {orderSelect}
        </div>
      </div>
      <SearchBox value={search} onSearch={onSearch} placeholder="Search these reviews" className="w-full sm:max-w-sm" />
      {item && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-subtle px-3 py-2 text-sm">
          <span>Naming {item.name}</span>
          <button type="button" onClick={onClearItem} className="text-link hover:underline">
            Show every item
          </button>
        </div>
      )}
      {periods && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-subtle px-3 py-2 text-sm">
          <span>
            From {periodNames.length > 4 ? `${periodNames.length} periods` : periodNames.join(", ")}
          </span>
          <button type="button" onClick={onClearPeriods} className="text-link hover:underline">
            Show all periods
          </button>
        </div>
      )}
      <ErrorNote error={reviews.error} />
      {reviews.isPending && <Loading label="Loading reviews…" />}
      {reviews.isSuccess && shown.length === 0 && <p className="text-muted">No reviews match these filters.</p>}
      {shown.map((review) => (
        <ReviewCard key={review.id} review={review} terms={terms} itemId={item?.id ?? null} />
      ))}
      {footer}
    </section>
  );
}

function Trend({
  trend,
  interval,
  onIntervalChange,
  selected,
  onToggle,
  item,
  onClearItem,
  desktop,
  fill = false,
}: {
  desktop: boolean;
  trend: ReturnType<typeof useTrend>;
  interval: TrendInterval;
  onIntervalChange: (interval: TrendInterval) => void;
  selected: string[];
  onToggle: (periodStart: string) => void;
  /** With an item chosen, the trend is the item's. */
  item: ItemSummary | null;
  onClearItem: () => void;
  /** Grow to the height of the row it is in (desktop, beside the Items card). */
  fill?: boolean;
}) {
  const [mode, setMode] = useState<TrendMode>("count");
  const hints = item ? ITEM_MODE_HINTS : MODE_HINTS;
  return (
    <section className={`${card} flex flex-col gap-4 px-5 py-4 ${fill ? "flex-1" : ""}`}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className={desktop ? "min-w-[260px] flex-1" : "max-w-md"}>
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className={desktop ? "text-lg font-semibold" : "font-semibold"}>Reviews over time</h2>
            {item && (
              <span className="inline-flex items-center gap-1 rounded-full bg-primary py-0.5 pr-1 pl-3 text-[13px] text-on-primary">
                {item.name}
                <button
                  type="button"
                  aria-label={`Show the whole theme, not only ${item.name}`}
                  onClick={onClearItem}
                  className="flex size-6 items-center justify-center rounded-full hover:bg-white/20"
                >
                  ×
                </button>
              </span>
            )}
          </div>
          <p className={desktop ? "text-sm text-muted" : "text-[13px] text-muted"}>
            {hints[mode]} Select bars to list their reviews{desktop ? " below" : ""}.
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Toggle label="Show" options={item ? ITEM_MODES : MODES} value={mode} onChange={setMode} />
          <Toggle label="Interval" options={INTERVALS} value={interval} onChange={onIntervalChange} />
        </div>
      </div>
      <ErrorNote error={trend.error} />
      {trend.isPending && <Loading label="Loading trend…" />}
      {trend.data && (
        <TrendChart
          trend={trend.data}
          interval={interval}
          mode={mode}
          selected={selected}
          onToggle={onToggle}
          itemName={item?.name}
          fill={fill}
        />
      )}
    </section>
  );
}

/** The theme's trend, or with an item chosen the item's (its reviews by their sentiment about it). */
function useTrend(
  entityId: string,
  themeId: number | undefined,
  interval: TrendInterval,
  ratingFilter: RatingFilter | null,
  search: Search | null,
  itemId: number | null,
) {
  const params = appendSearch(appendRatingFilter(new URLSearchParams({ interval }), ratingFilter), search);
  const path = itemId === null ? "trend" : `items/${itemId}/trend`;
  return useQuery({
    queryKey: ["trend", entityId, themeId, itemId, interval, ratingFilter, search],
    queryFn: () => api<ThemeTrend | ItemTrend>(`/entities/${entityId}/themes/${themeId}/${path}?${params}`),
    placeholderData: (previous) => previous,
    enabled: themeId !== undefined,
  });
}

/** The sentiment counts of the chosen periods, added up from their bars. */
function sumPeriods(trend: ThemeTrend, starts: string[]): SentimentCounts {
  const sum: SentimentCounts = { positive: 0, negative: 0, mixed: 0, neutral: 0, total: 0 };
  for (const point of trend.points) {
    if (!starts.includes(point.period_start)) continue;
    for (const key of Object.keys(sum) as (keyof SentimentCounts)[]) sum[key] += point.sentiment[key];
  }
  return sum;
}

export default function ThemePage() {
  const { entityId, themeId } = useParams<{ entityId: string; themeId: string }>();
  const [searchParams, replaceParams] = useUrlParams();
  // A link can carry the entity page's rating filter, and the period comparison's interval and
  // periods (`interval`, repeated `period`), so the page opens on what was being looked at.
  const ratingFilter = useMemo(() => readRatingFilter(searchParams), [searchParams]);
  // And the entity page's search (`q`), which searches this theme's reviews for the same words.
  const search = useMemo(() => readSearch(searchParams), [searchParams]);
  const entity = useEntity(entityId);
  const themes = useThemes(entityId, ratingFilter, null, search);
  const desktop = useLayout() === "desktop";
  // A merged candidate's id resolves to the theme it merged into; the trend says which one that is.
  const resolved = useQuery({
    queryKey: ["trend", entityId, Number(themeId), "year"],
    queryFn: () => api<ThemeTrend>(`/entities/${entityId}/themes/${themeId}/trend?interval=year`),
  });

  const all = [...(themes.data?.themes ?? []), ...(themes.data?.candidates ?? [])];
  const theme = all.find((item) => item.id === (resolved.data?.theme_id ?? Number(themeId)));
  const [interval, setTrendInterval] = useState<TrendInterval>(() => {
    const asked = searchParams.get("interval");
    return INTERVALS.find((option) => option.key === asked)?.key ?? "year";
  });
  const [selectedPeriods, setSelectedPeriods] = useState<string[]>(() => searchParams.getAll("period"));
  // The item chosen in the Items card: the trend becomes the item's and the reviews those naming it.
  const [item, setItem] = useState<ItemSummary | null>(null);
  const trend = useTrend(entityId, theme?.id, interval, ratingFilter, search, item?.id ?? null);
  // The trend shown may be the previous interval's (or item's) while the new one loads; only filter on a match.
  const trendMatches = trend.data?.interval === interval && !trend.isPlaceholderData;
  // A period with no reviews (a comparison with an empty period) has no bar, so it isn't a choice.
  const chosen = trend.data
    ? selectedPeriods.filter((start) => trend.data.points.some((point) => point.period_start === start))
    : [];
  const periods: PeriodFilter | null =
    chosen.length > 0 && trend.data && trendMatches
      ? { interval, starts: chosen, counts: sumPeriods(trend.data, chosen) }
      : null;

  // The theme's own ratings: their bars choose the filter, which lives in the URL like the entity page's.
  const themeRatings = useQuery({
    queryKey: ["theme-rating-summary", entityId, theme?.id],
    queryFn: () => api<RatingSummary>(`/entities/${entityId}/themes/${theme?.id}/ratings`),
    enabled: theme !== undefined,
  });

  // The rating filter and the search live in the URL; changing one keeps the other.
  function changeRatingFilter(filter: RatingFilter | null) {
    replaceParams(filterQuery(filter, null, search));
  }

  function changeSearch(next: Search | null) {
    replaceParams(filterQuery(ratingFilter, null, next));
  }

  function clearUrlFilters() {
    replaceParams("");
  }

  function clearRatingFilter() {
    changeRatingFilter(null);
  }

  function changeInterval(next: TrendInterval) {
    setTrendInterval(next);
    setSelectedPeriods([]);  // a year's start is not a month's; the choice doesn't carry over
  }

  function togglePeriod(start: string) {
    setSelectedPeriods((current) =>
      current.includes(start) ? current.filter((item) => item !== start) : [...current, start],
    );
  }
  const total = themes.data?.classified_reviews ?? 0;
  const ratingsCard = themeRatings.data && themeRatings.data.scales.length > 0 && (
    <RatingsCard
      ratings={themeRatings.data}
      filter={ratingFilter}
      onFilterChange={changeRatingFilter}
      title="Ratings of these reviews"
      stacked
      hints={{
        idle: "Select a rating to see only those reviews.",
        active: "The counts, the trend and the reviews cover only the selected ratings.",
      }}
    />
  );
  // Back to the entity page with this page's filters: its ratings, the periods chosen on the trend
  // and the search.
  const backHref = `/entities/${entityId}${filterQuery(
    ratingFilter,
    selectedPeriods.length > 0 ? { interval, starts: selectedPeriods } : null,
    search,
  )}`;
  const error = entity.error ?? resolved.error ?? themes.error;

  if (error instanceof ApiError && error.status === 404) {
    return (
      <Page>
        <BackLink href={`/entities/${entityId}`}>Back</BackLink>
        <p className="mt-4">This theme doesn&apos;t exist, or you don&apos;t have access to it.</p>
      </Page>
    );
  }
  if (error) return <Page><ErrorNote error={error} /></Page>;
  if (!entity.data || !themes.data || !resolved.data) return <Page><Loading /></Page>;
  if (!theme && (ratingFilter || search)) {
    return (
      <Page>
        <BackLink href={backHref}>{entity.data.name}</BackLink>
        <p className="mt-4">
          No reviews {describeFilters(ratingFilter, null, search)} raise this theme.{" "}
          <button type="button" onClick={clearUrlFilters} className="text-link hover:underline">
            Show all reviews
          </button>
        </p>
      </Page>
    );
  }
  if (!theme) {
    return (
      <Page>
        <BackLink href={backHref}>{entity.data.name}</BackLink>
        <p className="mt-4 text-muted">
          This topic has too few reviews to be listed yet. It appears once 10 reviews raise it.
        </p>
      </Page>
    );
  }

  const reviewsList = (
    <Reviews
      // A sentiment chosen means the theme's, or the item's once one is chosen: a new item starts over.
      key={item?.id ?? "theme"}
      entityId={entityId}
      theme={theme}
      item={item}
      onClearItem={() => setItem(null)}
      periods={periods}
      onClearPeriods={() => setSelectedPeriods([])}
      ratingFilter={ratingFilter}
      onClearRating={clearRatingFilter}
      search={search}
      onSearch={changeSearch}
      onClearUrlFilters={clearUrlFilters}
      desktop={desktop}
    />
  );

  const sentimentCard = (
    <section className={`${card} flex flex-col gap-3 px-5 py-4`}>
      <h2 className="font-semibold">Sentiment</h2>
      <SentimentBar counts={theme.sentiment} height="h-3.5" />
      <SentimentBreakdown counts={theme.sentiment} />
    </section>
  );
  const itemsCard = (
    <ItemsCard
      entityId={entityId}
      themeId={theme.id}
      ratingFilter={ratingFilter}
      search={search}
      selected={item?.id ?? null}
      onSelect={setItem}
      className={desktop ? "min-w-0 flex-[1_1_420px]" : ""}
    />
  );
  const trendCard = (fill: boolean) => (
    <Trend
      desktop={desktop}
      trend={trend}
      interval={interval}
      onIntervalChange={changeInterval}
      selected={selectedPeriods}
      onToggle={togglePeriod}
      item={item}
      onClearItem={() => setItem(null)}
      fill={fill}
    />
  );

  return (
    <Page>
      <div className="flex flex-col gap-6">
        <div className="flex flex-col gap-1.5">
          <BackLink href={backHref}>{entity.data.name}</BackLink>
          {theme.kind === "candidate" && (
            <span className="self-start rounded-full bg-subtle px-2.5 py-0.5 text-xs font-semibold text-muted">
              Emerging topic
            </span>
          )}
          <h1 className="font-display text-[30px] leading-tight font-semibold">{theme.name}</h1>
          <p className="max-w-[760px] text-muted">{theme.description}</p>
          <div className="mt-1.5 flex flex-wrap gap-x-5 gap-y-2 text-sm">
            <span>
              <strong>{formatNumber(theme.review_count)}</strong> reviews
            </span>
            <span>
              <strong>{formatPercent(theme.review_count, total)}</strong> of{" "}
              {ratingFilter || search ? `reviews ${describeFilters(ratingFilter, null, search)}` : "classified reviews"}
            </span>
            <span>
              <strong>{formatNumber(theme.recent_count)}</strong> in the last {themes.data.recent_days} days
            </span>
          </div>
        </div>
        {/* Mobile: ratings, sentiment, trend, reviews, stacked. Desktop: sentiment and the trend across
            the page, then the ratings in a column that stays in view beside the reviews. */}
        {!desktop && ratingsCard}
        {desktop ? (
          // Sentiment and the trend beside the Items card; the trend's bars grow to the row's height.
          // Without items (none read yet), the two take the whole width.
          <div className="flex flex-wrap items-stretch gap-6">
            <div className="flex min-w-0 flex-[1.6_1_460px] flex-col gap-6">
              {sentimentCard}
              {trendCard(true)}
            </div>
            {itemsCard}
          </div>
        ) : (
          <>
            {sentimentCard}
            {itemsCard}
            {trendCard(false)}
          </>
        )}
        {desktop && ratingsCard ? (
          <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,340px)_minmax(0,1fr)]">
            <div className="lg:sticky lg:top-4">{ratingsCard}</div>
            {reviewsList}
          </div>
        ) : (
          reviewsList
        )}
      </div>
    </Page>
  );
}
