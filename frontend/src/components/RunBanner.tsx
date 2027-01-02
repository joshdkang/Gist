"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";

import { buttonSecondary, ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import { formatNumber } from "@/lib/format";
import { isActive } from "@/lib/queries";
import type { RunDetail, Step, StepKind } from "@/lib/types";

const STEP_NAMES: Record<StepKind, string> = {
  embed: "Embed",
  discover: "Discover",
  classify: "Classify",
  confirm: "Confirm",
  consolidate: "Consolidate",
  promote: "Promote",
  items: "Items",
  "group items": "Group items",
};

function describeStep(step: Step): string {
  switch (step.kind) {
    case "embed":
      return "Preparing reviews for search by meaning";
    case "discover":
      return "Discovering themes from a sample of reviews";
    case "classify":
      return `Classifying reviews: ${formatNumber(step.reviews_processed)} done so far`;
    case "confirm":
      return "Checking the new themes against every review";
    case "consolidate":
      return "Merging overlapping emerging topics";
    case "promote":
      return "Promoting emerging topics that reached 4% of reviews";
    case "items":
      return "Finding the items each review names within its themes";
    case "group items":
      return "Grouping item names that mean the same item";
  }
}

const STATUS_MARK = { running: "●", succeeded: "✓", failed: "✕", skipped: "–", interrupted: "↻" } as const;

/** Fetch the entity and the entity list again, so the banner and the list show the new run. */
function useRefreshEntity(entityId: number) {
  const queryClient = useQueryClient();
  return () => {
    queryClient.invalidateQueries({ queryKey: ["entity", String(entityId)] });
    queryClient.invalidateQueries({ queryKey: ["entities"] });
  };
}

/**
 * The owner's "Analyze again" after a failed run: queues a run for the reviews it left unanalyzed.
 * The API refuses (409) a run that would do nothing, such as within the hour after a step failed,
 * and the banner shows its reason.
 */
function AnalyzeAgainButton({ entityId }: { entityId: number }) {
  const refresh = useRefreshEntity(entityId);
  const analyze = useMutation({
    mutationFn: () => api(`/entities/${entityId}/runs`, { method: "POST" }),
    onSuccess: refresh,
  });
  return (
    <div className="mt-3 flex flex-col gap-2">
      <div>
        <button type="button" onClick={() => analyze.mutate()} disabled={analyze.isPending} className={buttonSecondary}>
          Analyze again
        </button>
      </div>
      <ErrorNote error={analyze.error} />
    </div>
  );
}

/**
 * The owner's Cancel for a queued run. A run that has started can't be cancelled; if the worker
 * claims it first, the API says so (409) and the banner shows it running at the next poll.
 */
function CancelButton({ entityId, runId }: { entityId: number; runId: number }) {
  const refresh = useRefreshEntity(entityId);
  const cancel = useMutation({
    mutationFn: () => api(`/entities/${entityId}/runs/${runId}/cancel`, { method: "POST" }),
    onSettled: refresh,
  });
  return (
    <div className="flex flex-col gap-2">
      <div>
        <button type="button" onClick={() => cancel.mutate()} disabled={cancel.isPending} className={buttonSecondary}>
          Cancel analysis
        </button>
      </div>
      <p className="text-[13px] text-muted">
        The reviews you uploaded stay, and are analyzed with your next upload.
      </p>
      <ErrorNote error={cancel.error} />
    </div>
  );
}

/**
 * Shows a queued or running analysis, which step it is on, and a failed run's error. The owner can
 * cancel a run that is still queued, and analyze again after a failed one.
 */
export function RunBanner({
  run,
  entityId,
  isOwner = false,
}: {
  run: RunDetail | null;
  entityId: number;
  isOwner?: boolean;
}) {
  if (!run) return null;
  if (run.status === "failed") {
    return (
      <section className="rounded-xl border border-warn-line bg-warn-bg px-5 py-4">
        <p className="font-semibold">The last analysis failed.</p>
        {run.error && <p className="mt-1 text-sm">{run.error}</p>}
        <p className="mt-1 text-sm text-muted">
          The results below are from before it.{" "}
          {isOwner ? "Analyze again, or upload more reviews, to try again." : "A new upload tries again."}
        </p>
        {isOwner && <AnalyzeAgainButton entityId={entityId} />}
      </section>
    );
  }
  if (!isActive(run)) return null;

  const current = run.steps.findLast((step) => step.status === "running");
  const headline =
    run.status === "queued"
      ? "Analysis queued. It starts when a worker is free."
      : current
        ? describeStep(current)
        : "Analysis running: checking what this entity needs";

  return (
    <section
      aria-live="polite"
      className="flex flex-col gap-3 rounded-xl border border-info-line bg-info-bg px-5 py-4"
    >
      <p className="font-semibold">{headline}</p>
      {run.steps.length > 0 && (
        <ol className="flex flex-wrap gap-2 text-[13px]">
          {run.steps.map((step) => (
            <li
              key={step.id}
              className={`rounded-full border bg-surface px-2.5 py-0.5 ${
                step.status === "running" ? "border-pos font-semibold" : "border-info-line text-muted"
              }`}
            >
              {STATUS_MARK[step.status]} {STEP_NAMES[step.kind]} · {step.status}
            </li>
          ))}
        </ol>
      )}
      <p className="text-[13px] text-muted">
        Results below are from the last finished run and update when this one ends. You can leave this page.
      </p>
      {isOwner && run.status === "queued" && <CancelButton entityId={entityId} runId={run.id} />}
    </section>
  );
}
