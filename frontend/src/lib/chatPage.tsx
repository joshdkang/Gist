"use client";

import { createContext, type RefObject, useContext, useEffect, useRef } from "react";

import type { PeriodsFilter, Search } from "@/lib/periodFilter";
import type { ChatPage, RatingFilter } from "@/lib/types";

/**
 * What is on screen, for the chat window to send with a question. Each page of an entity says what it
 * shows (`useChatPage`) rather than the window reading the URL, because some choices aren't in it: the
 * periods picked on a theme's trend, its sentiment chip, the two periods compared.
 */
const ChatPageContext = createContext<RefObject<ChatPage | null> | null>(null);

export function ChatPageProvider({ children }: { children: React.ReactNode }) {
  const page = useRef<ChatPage | null>(null);
  return <ChatPageContext.Provider value={page}>{children}</ChatPageContext.Provider>;
}

/** Says what this page shows, while it is shown. A ref, not state: only asking a question reads it. */
export function useChatPage(page: ChatPage | null) {
  const current = useContext(ChatPageContext);
  useEffect(() => {
    if (!current) return;
    current.current = page;
    return () => {
      if (current.current === page) current.current = null;
    };
  });
}

/** The function the chat window calls when a question is asked. */
export function useOnScreen(): () => ChatPage | null {
  const current = useContext(ChatPageContext);
  return () => current?.current ?? null;
}

// The API's limits on what a page may carry; past them the rest is dropped rather than the question refused.
const MAX_PERIODS = 400;
const MAX_SEARCH = 500;

/** The shared filters in a ChatPage's terms. */
export function pageFilters(
  ratingFilter: RatingFilter | null,
  periodsFilter: PeriodsFilter | null,
  search: Search | null,
): Partial<ChatPage> {
  return {
    ...(ratingFilter && { rating: ratingFilter.labels, rating_scale: ratingFilter.scale }),
    ...(periodsFilter && { interval: periodsFilter.interval, period: periodsFilter.starts.slice(0, MAX_PERIODS) }),
    ...(search && { q: search.text.slice(0, MAX_SEARCH), search_mode: search.mode }),
  };
}
