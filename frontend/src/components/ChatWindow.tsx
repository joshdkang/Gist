"use client";

import { useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { AnswerText, SavedAnswer } from "@/components/ChatAnswer";
import { ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import { type ChatEvent, streamAnswer } from "@/lib/chat";
import { useOnScreen } from "@/lib/chatPage";
import type { ChatConversation, ChatMessage } from "@/lib/types";

const MAX_QUESTION = 2000;

const STARTERS = [
  "What do reviewers talk about most?",
  "What are the biggest complaints?",
  "What changed in the latest quarter?",
  "Which topics go with lower ratings?",
];

/** The answer being written: its text so far, and the tool running while there is none. */
interface Pending {
  question: string;
  text: string;
  tool: string | null;
}

/** A message in the window: as saved, plus why a live answer stopped. */
interface Shown {
  message: ChatMessage;
  notice?: string;
}

function localMessage(id: number, role: ChatMessage["role"], content: string, status: ChatMessage["status"] = "complete"): ChatMessage {
  return {
    id, role, content, status, citations: [], feedback: null, feedback_comment: null,
    created_at: new Date().toISOString(),
  };
}

function ChatIcon() {
  return (
    <svg aria-hidden="true" viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth="2">
      <path strokeLinecap="round" strokeLinejoin="round" d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12Z" />
    </svg>
  );
}

/**
 * The chat assistant as a window over the page, opened from a button in the bottom right corner, as
 * help windows on shopping sites are. It lives in the entity's layout, so the conversation (and an
 * answer still being written) carries on from page to page within the entity; closing it only hides
 * it. On a phone it fills the screen.
 */
export function ChatWindow({ entityId, entityName }: { entityId: string; entityName: string }) {
  const [open, setOpen] = useState(false);
  // Mounted on first opening and kept after, so closing doesn't stop an answer or lose the conversation.
  const [started, setStarted] = useState(false);
  const launcher = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const close = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        launcher.current?.focus();
      }
    };
    window.addEventListener("keydown", close);
    return () => window.removeEventListener("keydown", close);
  }, [open]);

  return (
    <div className="print:hidden">
      {!open && (
        <button
          ref={launcher}
          type="button"
          aria-expanded={false}
          aria-controls="chat-window"
          onClick={() => {
            setStarted(true);
            setOpen(true);
          }}
          className="fixed right-4 bottom-4 z-40 inline-flex h-12 items-center gap-2 rounded-full bg-primary px-5 font-semibold text-on-primary shadow-lg sm:right-6 sm:bottom-6"
        >
          <ChatIcon />
          Ask about these reviews
        </button>
      )}
      {started && (
        <section
          id="chat-window"
          aria-label={`Ask about ${entityName}`}
          className={`fixed inset-0 z-50 ${open ? "flex" : "hidden"} flex-col bg-surface sm:inset-auto sm:right-6 sm:bottom-6 sm:h-[min(860px,calc(100dvh-3rem))] sm:w-[440px] sm:rounded-2xl sm:border sm:border-line sm:shadow-2xl`}
        >
          <Conversation
            entityId={entityId}
            entityName={entityName}
            onClose={() => {
              setOpen(false);
              launcher.current?.focus();
            }}
            open={open}
          />
        </section>
      )}
    </div>
  );
}

function Conversation({
  entityId,
  entityName,
  open,
  onClose,
}: {
  entityId: string;
  entityName: string;
  open: boolean;
  onClose: () => void;
}) {
  // The user's latest conversation about this entity, to carry on with. Read once: after that the
  // window holds the conversation itself, and nothing is cached for the next visit to the entity,
  // which reads it again with the answers given since.
  const latest = useQuery({
    queryKey: ["chat", entityId],
    queryFn: () => api<ChatConversation | null>(`/entities/${entityId}/chat`),
    staleTime: Infinity,
    gcTime: 0,
    refetchOnWindowFocus: false,
  });

  const onScreen = useOnScreen();
  const [conversationId, setConversationId] = useState<number | null>(null);
  const [shown, setShown] = useState<Shown[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [pending, setPending] = useState<Pending | null>(null);
  const [draft, setDraft] = useState("");
  const [error, setError] = useState<unknown>(null);
  const abort = useRef<AbortController | null>(null);
  const scroller = useRef<HTMLDivElement | null>(null);
  const input = useRef<HTMLTextAreaElement | null>(null);
  // Questions asked here have no id of their own until reloaded; they count down from -1.
  const nextLocalId = useRef(-1);

  useEffect(() => {
    if (loaded || latest.isPending) return;
    if (latest.data) {
      setConversationId(latest.data.id);
      setShown(latest.data.messages.map((message) => ({ message })));
    }
    setLoaded(true);
  }, [latest.data, latest.isPending, loaded]);

  // Leaving the entity stops the answer; the API saves what it had as interrupted.
  useEffect(() => () => abort.current?.abort(), []);

  useEffect(() => {
    if (open) input.current?.focus();
  }, [open]);

  // Keep the newest message in view as it grows, unless the user has scrolled up to read.
  const nearBottom = useRef(true);
  useEffect(() => {
    const element = scroller.current;
    if (element && nearBottom.current) element.scrollTop = element.scrollHeight;
  }, [shown, pending, loaded]);

  async function ask(question: string) {
    question = question.trim();
    if (!question || pending) return;
    setError(null);
    setDraft("");
    nearBottom.current = true;
    setPending({ question, text: "", tool: null });

    const controller = new AbortController();
    abort.current = controller;
    let text = "";
    let finished = false;

    function finish(answer: ChatMessage, notice?: string) {
      finished = true;
      const asked = localMessage(nextLocalId.current--, "user", question);
      setShown((current) => [...current, { message: asked }, { message: answer, notice }]);
      setPending(null);
    }

    const lost = () =>
      finish(
        localMessage(nextLocalId.current--, "assistant", text, "interrupted"),
        "The connection to the assistant was lost. Try asking again.",
      );

    function onEvent(event: ChatEvent) {
      switch (event.event) {
        case "conversation":
          setConversationId(event.data.id);
          break;
        case "tool":
          setPending((current) => current && { ...current, tool: event.data.label });
          break;
        case "text":
          text += event.data.delta;
          setPending((current) => current && { ...current, text });
          break;
        case "discard":
          text = "";
          setPending((current) => current && { ...current, text });
          break;
        case "done":
          finish({
            ...localMessage(event.data.message_id, "assistant", event.data.content),
            citations: event.data.citations,
          });
          break;
        case "error":
          finish(localMessage(event.data.message_id, "assistant", text, "failed"), event.data.message);
          break;
      }
    }

    try {
      await streamAnswer(entityId, question, conversationId, onScreen(), onEvent, controller.signal);
      // The stream ended without saying how: the API went away mid-answer.
      if (!finished) lost();
    } catch (caught) {
      if (controller.signal.aborted) return;
      if (text) {
        lost();
      } else {
        // Refused before it started (a limit, or the API unreachable): the question wasn't kept, so
        // it goes back in the box to ask again.
        setPending(null);
        setDraft(question);
        setError(caught);
      }
    }
  }

  function replace(updated: ChatMessage) {
    setShown((current) => current.map((item) => (item.message.id === updated.id ? { ...item, message: updated } : item)));
  }

  const empty = shown.length === 0 && !pending;
  return (
    <>
      <header className="flex items-center gap-2 border-b border-line px-4 py-3">
        <div className="min-w-0 flex-1">
          <h2 className="truncate font-semibold">Ask about {entityName}</h2>
          <p className="text-xs text-muted">Answers from the reviews, citing them. 10 questions a day.</p>
        </div>
        {!empty && (
          <button
            type="button"
            onClick={() => {
              setConversationId(null);
              setShown([]);
              setError(null);
            }}
            disabled={pending !== null}
            className="rounded-lg px-2 py-1 text-sm text-link hover:underline disabled:opacity-50"
          >
            New conversation
          </button>
        )}
        <button
          type="button"
          onClick={onClose}
          aria-label="Close the chat"
          className="rounded-lg px-2 py-1 text-xl leading-none text-muted hover:bg-subtle"
        >
          ×
        </button>
      </header>

      <div
        ref={scroller}
        onScroll={(event) => {
          const element = event.currentTarget;
          nearBottom.current = element.scrollHeight - element.scrollTop - element.clientHeight < 80;
        }}
        className="flex-1 overflow-y-auto px-4 py-4"
      >
        <ErrorNote error={latest.error} />
        {!loaded ? (
          <p className="text-muted" role="status">
            Loading…
          </p>
        ) : empty ? (
          <div className="flex flex-col gap-3">
            <p className="text-sm text-muted">
              Ask anything about what reviewers say: the main topics, complaints, changes over time, or a
              particular subject. Answers come from Gist&apos;s analysis and can be wrong, so check the numbers that
              matter on the pages.
            </p>
            <div className="flex flex-col items-start gap-2">
              {STARTERS.map((starter) => (
                <button
                  key={starter}
                  type="button"
                  onClick={() => void ask(starter)}
                  className="rounded-full border border-line-strong px-3 py-1.5 text-left text-sm hover:bg-subtle"
                >
                  {starter}
                </button>
              ))}
            </div>
          </div>
        ) : (
          <ol className="flex flex-col gap-3" aria-label="Conversation">
            {shown.map(({ message, notice }) =>
              message.role === "user" ? (
                <li key={message.id} className="ml-8 self-end rounded-2xl bg-subtle px-3.5 py-2 whitespace-pre-wrap">
                  {message.content}
                </li>
              ) : (
                <li key={message.id} className="rounded-2xl border border-line px-3.5 py-3">
                  <SavedAnswer
                    entityId={entityId}
                    message={message}
                    notice={notice}
                    onChange={replace}
                    // On a phone the window covers the page the link opens.
                    onOpenReview={() => {
                      if (!window.matchMedia("(min-width: 640px)").matches) onClose();
                    }}
                  />
                </li>
              ),
            )}
            {pending && (
              <>
                <li className="ml-8 self-end rounded-2xl bg-subtle px-3.5 py-2 whitespace-pre-wrap">{pending.question}</li>
                <li className="rounded-2xl border border-line px-3.5 py-3" aria-live="polite" aria-busy="true">
                  {pending.text ? (
                    <AnswerText content={pending.text} streaming />
                  ) : (
                    <p className="text-muted" role="status">
                      {pending.tool ? `${pending.tool}…` : "Thinking…"}
                    </p>
                  )}
                </li>
              </>
            )}
          </ol>
        )}
      </div>

      <div className="border-t border-line px-3 py-3">
        <ErrorNote error={error} />
        <form
          className="mt-0 flex items-end gap-2"
          onSubmit={(event) => {
            event.preventDefault();
            void ask(draft);
          }}
        >
          <textarea
            ref={input}
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              // Enter asks; Shift+Enter starts a new line.
              if (event.key === "Enter" && !event.shiftKey) {
                event.preventDefault();
                void ask(draft);
              }
            }}
            maxLength={MAX_QUESTION}
            rows={1}
            placeholder={empty ? "Ask a question about these reviews" : "Ask a follow-up question"}
            aria-label="Your question"
            // One line, as tall as the Ask button with its text centred; it grows as a question wraps.
            className="box-border max-h-40 min-h-11 flex-1 resize-none rounded-lg border border-line-strong bg-surface px-3 py-[9px] leading-6 text-fg [field-sizing:content]"
          />
          <button
            type="submit"
            disabled={pending !== null || !draft.trim()}
            aria-label={pending ? "Answering" : "Ask"}
            className="inline-flex h-11 items-center rounded-lg bg-primary px-4 font-semibold text-on-primary disabled:cursor-not-allowed disabled:opacity-50"
          >
            {pending ? "…" : "Ask"}
          </button>
        </form>
      </div>
    </>
  );
}
