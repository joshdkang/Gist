"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

import { ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import { numberCitations, plainAnswer } from "@/lib/chat";
import { formatDate } from "@/lib/format";
import type { ChatCitation, ChatFeedback, ChatMessage } from "@/lib/types";

const PROSE =
  "leading-relaxed [&_li]:my-1 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5 [&_p]:my-2 [&_p:first-child]:mt-0 [&_strong]:font-semibold [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5";

/**
 * An answer's text: markdown as the answers use it (paragraphs, lists, bold, the odd table), with its
 * citations as numbered buttons. Raw HTML is never rendered (react-markdown's default), and links
 * other than citations are shown as plain text, since answers quote reviews and a review's text is
 * anyone's.
 */
export function AnswerText({
  content,
  streaming = false,
  onCite,
}: {
  content: string;
  streaming?: boolean;
  /** A citation was clicked: the cited review's id. */
  onCite?: (reviewId: number) => void;
}) {
  const { markdown } = numberCitations(content, "cite-", streaming);
  const components: Components = {
    a: ({ href, children }) => {
      const cited = href?.startsWith("#cite-") ? Number(href.slice("#cite-".length)) : null;
      if (cited === null) return <span>{children}</span>;
      return (
        <button
          type="button"
          onClick={() => onCite?.(cited)}
          aria-label={`Cited review ${String(children)}`}
          className="align-super text-xs font-semibold text-link hover:underline"
        >
          [{children}]
        </button>
      );
    },
    table: ({ children }) => (
      <div className="my-3 overflow-x-auto">
        <table className="text-sm">{children}</table>
      </div>
    ),
    th: ({ children }) => <th className="border-b border-line-strong px-2 py-1.5 text-left font-semibold">{children}</th>,
    td: ({ children }) => <td className="border-b border-line px-2 py-1.5">{children}</td>,
  };
  return (
    <div className={PROSE}>
      <Markdown remarkPlugins={[remarkGfm]} components={components} disallowedElements={["img"]} unwrapDisallowed>
        {markdown}
      </Markdown>
    </div>
  );
}

/** The reviews an answer cites, numbered as in its text, each with a link to it on All reviews. */
function Sources({
  entityId,
  cited,
  citations,
  open,
  onToggle,
  highlighted,
  onOpenReview,
}: {
  entityId: string;
  cited: number[];
  citations: ChatCitation[];
  open: boolean;
  onToggle: (open: boolean) => void;
  highlighted: number | null;
  onOpenReview: () => void;
}) {
  const byId = new Map(citations.map((citation) => [citation.id, citation]));
  const reviews = cited.map((id) => byId.get(id)).filter((review): review is ChatCitation => review !== undefined);
  const items = useRef(new Map<number, HTMLLIElement>());

  useEffect(() => {
    if (highlighted !== null) items.current.get(highlighted)?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, [highlighted]);

  if (reviews.length === 0) return null;
  return (
    <details
      className="mt-3 border-t border-line pt-2"
      open={open}
      onToggle={(event) => onToggle(event.currentTarget.open)}
    >
      <summary className="cursor-pointer py-1 text-sm text-muted">
        {reviews.length} {reviews.length === 1 ? "review" : "reviews"} cited
      </summary>
      <ol className="mt-1 flex flex-col gap-1.5 text-sm">
        {reviews.map((review) => (
          <li
            key={review.id}
            ref={(element) => {
              if (element) items.current.set(review.id, element);
              else items.current.delete(review.id);
            }}
            className={`rounded-lg px-2 py-1.5 ${highlighted === review.id ? "bg-subtle ring-1 ring-line-strong" : ""}`}
          >
            <span className="font-semibold">{cited.indexOf(review.id) + 1}.</span>{" "}
            {review.title && <span className="font-semibold">{review.title}. </span>}
            <span>{review.snippet}</span>
            <span className="text-muted">
              {review.rating !== null && ` · Rated ${review.rating}`}
              {review.review_date && ` · ${formatDate(review.review_date)}`}
              {" · "}
            </span>
            <Link
              href={`/entities/${entityId}/reviews?review=${review.id}`}
              onClick={onOpenReview}
              className="text-link hover:underline"
            >
              Open review
            </Link>
          </li>
        ))}
      </ol>
    </details>
  );
}

/** Copies the answer as plain text, with its cited reviews as footnotes. */
function CopyButton({ message }: { message: ChatMessage }) {
  const [label, setLabel] = useState("Copy");
  useEffect(() => {
    if (label === "Copy") return;
    const timer = setTimeout(() => setLabel("Copy"), 2000);
    return () => clearTimeout(timer);
  }, [label]);
  return (
    <button
      type="button"
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(plainAnswer(message.content, message.citations));
          setLabel("Copied");
        } catch {
          setLabel("Couldn't copy");
        }
      }}
      className="rounded-lg border border-line-strong px-2 py-0.5 text-sm text-muted"
    >
      <span aria-live="polite">{label}</span>
    </button>
  );
}

/** Copying an answer, and a thumbs up or down on it; a thumbs down asks, optionally, what was wrong. */
function Feedback({ entityId, message, onChange }: { entityId: string; message: ChatMessage; onChange: (message: ChatMessage) => void }) {
  const [asking, setAsking] = useState(false);
  const [comment, setComment] = useState(message.feedback_comment ?? "");
  const [error, setError] = useState<unknown>(null);

  async function send(rating: ChatFeedback | null, withComment: string | null = null) {
    setError(null);
    try {
      const saved = await api<{ feedback: ChatFeedback | null; feedback_comment: string | null }>(
        `/entities/${entityId}/chat/messages/${message.id}/feedback`,
        { method: "PUT", body: JSON.stringify({ rating, comment: withComment }) },
      );
      onChange({ ...message, feedback: saved.feedback, feedback_comment: saved.feedback_comment });
    } catch (caught) {
      setError(caught);
    }
  }

  const thumb = (rating: ChatFeedback, label: string, symbol: string) => (
    <button
      type="button"
      aria-label={label}
      aria-pressed={message.feedback === rating}
      title={label}
      onClick={() => {
        const next = message.feedback === rating ? null : rating;
        setAsking(next === "down");
        void send(next);
      }}
      className={`rounded-lg border px-2 py-0.5 text-sm ${
        message.feedback === rating ? "border-primary bg-primary text-on-primary" : "border-line-strong text-muted"
      }`}
    >
      {symbol}
    </button>
  );

  return (
    <div className="mt-2 flex flex-col gap-2">
      <div className="flex items-center gap-2">
        <CopyButton message={message} />
        {thumb("up", "Good answer", "👍")}
        {thumb("down", "Bad answer", "👎")}
        {message.feedback && !asking && <span className="text-xs text-muted">Thanks for the feedback.</span>}
      </div>
      {asking && (
        <form
          className="flex gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            setAsking(false);
            void send("down", comment.trim() || null);
          }}
        >
          <input
            value={comment}
            onChange={(event) => setComment(event.target.value)}
            maxLength={1000}
            placeholder="What was wrong? (optional)"
            aria-label="What was wrong with this answer"
            className="h-9 min-w-0 flex-1 rounded-lg border border-line-strong bg-surface px-2.5 text-sm"
          />
          {/* Its own classes rather than buttonSecondary's, whose h-11 would win over an added h-9. */}
          <button
            type="submit"
            className="inline-flex h-9 items-center rounded-lg border border-line-strong bg-surface px-3 text-sm text-fg"
          >
            Send
          </button>
        </form>
      )}
      <ErrorNote error={error} />
    </div>
  );
}

const STOPPED: Record<string, string> = {
  failed: "This answer didn't finish.",
  interrupted: "This answer was cut off.",
};

/** A saved answer: its text, the note when it didn't finish, its cited reviews, and feedback. */
export function SavedAnswer({
  entityId,
  message,
  notice,
  onChange,
  onOpenReview,
}: {
  entityId: string;
  message: ChatMessage;
  /** Why a live answer stopped, as the API said it; a reloaded one says only that it stopped. */
  notice?: string;
  onChange: (message: ChatMessage) => void;
  /** A cited review's link was followed. */
  onOpenReview: () => void;
}) {
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [highlighted, setHighlighted] = useState<number | null>(null);
  const { cited } = numberCitations(message.content, "cite-");
  return (
    <div>
      {message.content && (
        <AnswerText
          content={message.content}
          onCite={(reviewId) => {
            setSourcesOpen(true);
            setHighlighted(reviewId);
          }}
        />
      )}
      {message.status !== "complete" && (
        <p role="alert" className="mt-2 rounded-lg border border-warn-line bg-warn-bg px-3 py-2 text-sm">
          {notice ?? STOPPED[message.status]}
        </p>
      )}
      <Sources
        entityId={entityId}
        cited={cited}
        citations={message.citations}
        open={sourcesOpen}
        onToggle={setSourcesOpen}
        highlighted={highlighted}
        onOpenReview={onOpenReview}
      />
      {message.status === "complete" && <Feedback entityId={entityId} message={message} onChange={onChange} />}
    </div>
  );
}
