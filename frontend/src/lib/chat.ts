import { authorizedFetch } from "@/lib/api";
import { formatDate } from "@/lib/format";
import type { ChatCitation, ChatPage } from "@/lib/types";

/**
 * The events of an answer's stream (src/routers/chat.py):
 * - conversation: the conversation's id, first
 * - tool: a tool started, with a label to show ("Comparing periods")
 * - text: the next piece of the answer
 * - discard: the text so far was written before a tool call; clear it
 * - done: the answer is saved; `content` is the saved text and `citations` the reviews it cites
 * - error: the answer stopped; `message` says why
 */
export type ChatEvent =
  | { event: "conversation"; data: { id: number } }
  | { event: "tool"; data: { name: string; label: string } }
  | { event: "text"; data: { delta: string } }
  | { event: "discard"; data: Record<string, never> }
  | { event: "done"; data: { message_id: number; content: string; citations: ChatCitation[] } }
  | { event: "error"; data: { message: string; message_id: number } };

/**
 * Splits server-sent events out of what has arrived so far. An event ends with a blank line; whatever
 * follows the last one is incomplete and is returned as `rest`, to be prefixed to the next chunk.
 */
export function parseEvents(buffer: string): { events: ChatEvent[]; rest: string } {
  const chunks = buffer.replace(/\r\n/g, "\n").split("\n\n");
  const rest = chunks.pop() ?? "";
  const events: ChatEvent[] = [];
  for (const chunk of chunks) {
    let name = "";
    let data = "";
    for (const line of chunk.split("\n")) {
      if (line.startsWith("event: ")) name = line.slice("event: ".length);
      else if (line.startsWith("data: ")) data += line.slice("data: ".length);
    }
    if (name && data) events.push({ event: name, data: JSON.parse(data) } as ChatEvent);
  }
  return { events, rest };
}

/**
 * Asks a question and calls `onEvent` for each event as it arrives. Limits (429, 503) and other
 * refusals come before the stream starts and are thrown as ApiErrors with the API's message.
 */
export async function streamAnswer(
  entityId: string,
  question: string,
  conversationId: number | null,
  page: ChatPage | null,
  onEvent: (event: ChatEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const response = await authorizedFetch(`/entities/${entityId}/chat`, {
    method: "POST",
    body: JSON.stringify({ question, conversation_id: conversationId, page }),
    signal,
  });
  const reader = response.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    const parsed = parseEvents(buffer + value);
    buffer = parsed.rest;
    parsed.events.forEach(onEvent);
  }
}

const CITATION = /\[r:(\d+)\]/g;

/**
 * An answer's markdown with each [r:ID] citation turned into a numbered link to `#{anchor}{ID}`
 * ([1](#a12-5530)), numbered by first appearance, and the cited IDs in that order. The anchor prefix
 * is the answer's own, since two answers can cite one review. While an answer streams, a citation
 * cut off at the end ("[r:56") is hidden until the rest arrives.
 */
export function numberCitations(
  content: string,
  anchor: string,
  streaming = false,
): { markdown: string; cited: number[] } {
  const cited: number[] = [];
  const text = streaming ? content.replace(/\[(?:r(?::\d*)?)?$/, "") : content;
  const markdown = text.replace(CITATION, (_, id: string) => {
    const reviewId = Number(id);
    if (!cited.includes(reviewId)) cited.push(reviewId);
    return `[${cited.indexOf(reviewId) + 1}](#${anchor}${reviewId})`;
  });
  return { markdown, cited };
}

/** "[1] Long wait. We waited an hour… (Rated 2, Jun 1, 2021)": a cited review as a footnote. */
function footnote(number: number, review: ChatCitation): string {
  const details = [
    review.rating !== null && `Rated ${review.rating}`,
    review.review_date && formatDate(review.review_date),
  ].filter(Boolean);
  return `[${number}] ${review.title ? `${review.title}. ` : ""}${review.snippet}${details.length ? ` (${details.join(", ")})` : ""}`;
}

/**
 * An answer as plain text to paste into an email or a slide: the markdown's marks dropped, table cells
 * separated by tabs, and the cited reviews as numbered footnotes.
 */
export function plainAnswer(content: string, citations: ChatCitation[]): string {
  const { cited } = numberCitations(content, "");
  const byId = new Map(citations.map((citation) => [citation.id, citation]));
  const text = content
    .replace(CITATION, (_, id: string) => (byId.has(Number(id)) ? `[${cited.indexOf(Number(id)) + 1}]` : ""))
    .split("\n")
    .filter((line) => !/^\s*\|[\s:|-]+\|\s*$/.test(line)) // a table's rule under its header
    .map((line) => {
      const row = /^\s*\|(.*)\|\s*$/.exec(line);
      const plain = row ? row[1].split("|").map((cell) => cell.trim()).join("\t") : line.replace(/^(\s*)[-*] /, "$1• ");
      return plain.replace(/\*\*(.+?)\*\*/g, "$1");
    })
    .join("\n")
    .trim();
  const notes = cited.flatMap((id, index) => {
    const review = byId.get(id);
    return review ? [footnote(index + 1, review)] : [];
  });
  return notes.length ? `${text}\n\nReviews cited:\n${notes.join("\n")}` : text;
}
