import { authorizedFetch } from "@/lib/api";
import type { ChatCitation } from "@/lib/types";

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
  onEvent: (event: ChatEvent) => void,
  signal: AbortSignal,
): Promise<void> {
  const response = await authorizedFetch(`/entities/${entityId}/chat`, {
    method: "POST",
    body: JSON.stringify({ question, conversation_id: conversationId }),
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
