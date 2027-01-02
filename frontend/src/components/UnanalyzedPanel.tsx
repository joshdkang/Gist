"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";

import { buttonSecondary, card, ErrorNote } from "@/components/ui";
import { api } from "@/lib/api";
import { formatDate, formatNumber, formatPercent } from "@/lib/format";
import { isActive, useImports } from "@/lib/queries";
import type { EntityDetail, Import } from "@/lib/types";

// The API's MIN_SAMPLE_SIZE (discover_themes.py): below it, an entity never analyzed waits for
// reviews on purpose.
export const MIN_REVIEWS_TO_DISCOVER = 125;

const buttonDestructive =
  "inline-flex h-11 items-center justify-center rounded-lg bg-[#c2410c] px-4 font-semibold text-white disabled:opacity-50";

/** After an action, fetch everything again: the entity, its run, its uploads and its review counts. */
function useRefreshAll() {
  const queryClient = useQueryClient();
  return () => queryClient.invalidateQueries();
}

function AnalyzeAgain({ entityId }: { entityId: number }) {
  const refresh = useRefreshAll();
  const analyze = useMutation({
    mutationFn: () => api(`/entities/${entityId}/runs`, { method: "POST" }),
    onSuccess: refresh,
  });
  return (
    <div className="flex flex-col gap-2">
      <div>
        <button type="button" onClick={() => analyze.mutate()} disabled={analyze.isPending} className={buttonSecondary}>
          Analyze again
        </button>
      </div>
      <ErrorNote error={analyze.error} />
    </div>
  );
}

/** One upload with reviews not analyzed, and its Discard, which asks before it deletes. */
function UploadRow({ entityId, upload }: { entityId: number; upload: Import }) {
  const [confirming, setConfirming] = useState(false);
  const refresh = useRefreshAll();
  const discard = useMutation({
    mutationFn: () => api(`/entities/${entityId}/imports/${upload.id}/unanalyzed`, { method: "DELETE" }),
    onSuccess: refresh,
  });
  const count = formatNumber(upload.rows_unanalyzed);
  return (
    <li className="flex flex-col gap-2 border-t border-line py-3 first:border-t-0">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <p>
          <span className="font-medium">{upload.filename ?? "Upload"}</span>{" "}
          <span className="text-muted">· uploaded {formatDate(upload.created_at)} · {count} not analyzed</span>
        </p>
        {!confirming && (
          <button type="button" onClick={() => setConfirming(true)} className={buttonSecondary}>
            Discard
          </button>
        )}
      </div>
      {confirming && (
        <div className="flex flex-wrap items-center gap-3">
          <p className="text-sm">
            Delete these {count} reviews? Reviews from this upload that were analyzed stay. You can upload the file
            again later.
          </p>
          <button
            type="button"
            onClick={() => discard.mutate()}
            disabled={discard.isPending}
            className={buttonDestructive}
          >
            Discard {count}
          </button>
          <button type="button" onClick={() => setConfirming(false)} className={buttonSecondary}>
            Keep them
          </button>
        </div>
      )}
      <ErrorNote error={discard.error} />
    </li>
  );
}

/**
 * The reviews left unanalyzed, by upload, and whether the panel shows them. Shared with the entity
 * page's "not analyzed yet" card, which steps aside when the panel says it better. Both calls read
 * the same cached query.
 */
export function useUnanalyzedReviews(entity: EntityDetail) {
  const uploads = useImports(String(entity.id), entity.latest_run);
  const waiting = (uploads.data ?? []).filter((upload) => upload.rows_unanalyzed > 0);
  const unanalyzed = waiting.reduce((sum, upload) => sum + upload.rows_unanalyzed, 0);
  const analyzable =
    entity.theme_count > 0 ||
    entity.latest_run?.status === "failed" ||
    entity.review_count >= MIN_REVIEWS_TO_DISCOVER;
  return { waiting, unanalyzed, shown: unanalyzed > 0 && !isActive(entity.latest_run) && analyzable };
}

/**
 * Reviews waiting for analysis that no run is going to analyze: left by a run that failed or was
 * cancelled. Everyone sees how many there are, since the results cover only the others; the owner
 * can analyze them again, or discard them upload by upload. Hidden while a run is queued or running
 * (the run banner shows it), and for an entity never analyzed that is still under 125 reviews,
 * which waits on purpose.
 */
export function UnanalyzedPanel({ entity }: { entity: EntityDetail }) {
  const { waiting, unanalyzed, shown } = useUnanalyzedReviews(entity);
  if (!shown) return null;

  const analyzed = entity.review_count - unanalyzed;
  return (
    <section className={`${card} flex flex-col gap-3 px-5 py-4`}>
      <p className="font-semibold">
        {formatNumber(unanalyzed)} of {formatNumber(entity.review_count)} reviews (
        {formatPercent(unanalyzed, entity.review_count)}) are not analyzed yet.
      </p>
      <p className="text-sm text-muted">
        {entity.theme_count > 0
          ? `The themes, counts and trends below cover the other ${formatNumber(analyzed)}. `
          : ""}
        An analysis that didn&apos;t finish, or was cancelled, left them.
        {entity.is_owner && " Analyze them again, or discard the ones you don't need. They count toward the 5,000 reviews an entity can have waiting, so a new upload may not fit until then."}
      </p>
      {entity.is_owner && (
        <>
          <AnalyzeAgain entityId={entity.id} />
          <ul className="flex flex-col">
            {waiting.map((upload) => (
              <UploadRow key={upload.id} entityId={entity.id} upload={upload} />
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
