"""The background worker: claims queued runs and analyzes the entity each one is for.

    python worker.py [--once]

Every job is the same kind, `analyze`. When it runs, it looks at the entity's state and does
whatever is needed, in order, one recorded step each (see run_steps):

0. embed: if any review or theme name has no embedding and Voyage is configured (embeddings.py). Nothing after it
   needs the vectors, so a failed embed is noted and the job carries on;
1. discover: if themes were never discovered for the entity (needs at least MIN_SAMPLE_SIZE, 125, reviews);
2. classify: if any review has no tags;
3. confirm: once every review is tagged, demote the discovered themes too few reviews raise;
4. consolidate: if enough new candidate themes have piled up;
5. promote: if any candidate is raised by enough reviews;
6. items: once the themes are settled (none provisional), if any review's pair with a theme that gets
   items has not been extracted (extract_items.py);
7. group items: for each theme never grouped, or with MIN_NEW_NAMES item names no grouping has seen
   (group_items.py).

The item steps come last because they read the settled themes: a demoted theme, a merged candidate and
a newly promoted one are all taken as they now stand. The theme results don't depend on them, so a
failed item step is noted and the job still succeeds, as with embed.

Because the job reads the state when it runs, it never acts on a stale decision: an upload only has to
make sure a job is waiting (queueing.py), and a job that was interrupted does the same inspection
again and carries on from there. The API never calls the model, so requests never wait on it.

An entity has at most one running and one waiting run, so a claim skips an entity that is already
being worked on. A step that failed is not tried again for an hour, so a step that keeps failing
doesn't cost money on every upload; the job records it as skipped and does the steps after it.
"""
import argparse
import asyncio
import logging
import sys
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from anthropic import AsyncAnthropic
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

import classify_reviews as classify
import extract_items
import group_items
from config import settings
from consolidate_themes import (
    ApplySummary,
    apply_consolidation,
    describe_and_promote,
    run_consolidation,
    trigger_status,
)
from confirm_themes import confirm_provisional_themes, has_provisional_themes
from database import async_session_maker, engine
from describe_themes import REFINE_MODEL
from discover_themes import (
    MIN_SAMPLE_SIZE,
    discovery_saved,
    has_established_themes,
    run_discovery,
    save_discovered_themes,
)
from embeddings import configured_embedder, embed_missing, needs_embedding
from models import (
    AnalysisRun,
    Entity,
    Review,
    ReviewTheme,
    RunStatus,
    RunStep,
    RunType,
    StepKind,
    StepStatus,
)
from tracking import STALE_AFTER, begin_step, start_heartbeat, stop_heartbeat

logger = logging.getLogger("worker")

POLL_SECONDS = 5
FAILED_STEP_COOLDOWN = timedelta(hours=1)
# Claims of one run. Its worker stopping is no failure of the job, so the job is queued again and
# its interrupted step redone at once; but a job that stops its worker every time (out of memory,
# say) must not go round forever, paying for model work each time.
MAX_RUN_ATTEMPTS = 3


class JobFailed(Exception):
    """A step of the job failed; the step has recorded why."""


async def claim_next_run(db: AsyncSession) -> AnalysisRun | None:
    """Take the oldest queued run whose entity has no run going, and mark it running.

    SKIP LOCKED lets several workers claim at once without waiting for each other or taking the
    same row. The unique index on running runs is the backstop: if two workers race to start runs
    for one entity, the second one's claim is refused and it moves on.
    """
    running = aliased(AnalysisRun)
    run = await db.scalar(
        select(AnalysisRun)
        .where(
            AnalysisRun.status == RunStatus.QUEUED,
            ~exists().where(running.entity_id == AnalysisRun.entity_id, running.status == RunStatus.RUNNING),
        )
        .order_by(AnalysisRun.created_at, AnalysisRun.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if run is None:
        await db.rollback()
        return None
    now = datetime.now(UTC)
    run.status = RunStatus.RUNNING
    run.attempts += 1  # safe as a read and write: the row is locked
    run.started_at = now
    run.heartbeat_at = func.now()  # the database's clock, like every beat and the stale check
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return None
    return run


async def recover_stale_runs(db: AsyncSession) -> int:
    """Deal with running runs whose worker stopped (their heartbeat has gone stale).

    A worker job goes back in the queue, because running it again does the same inspection and
    carries on. If the entity has a run waiting by then, that one will cover the work, so the stale
    run is just marked failed. A script's run is marked failed, since a script can't be re-run for it.
    """
    now = datetime.now(UTC)
    # Computed in the database: heartbeats are written with its clock, and a worker whose own clock
    # ran fast would otherwise take live runs for stale ones and queue them again.
    cutoff = func.now() - STALE_AFTER
    stale = list(
        await db.scalars(
            select(AnalysisRun)
            .where(
                AnalysisRun.status == RunStatus.RUNNING,
                or_(
                    AnalysisRun.heartbeat_at < cutoff,
                    (AnalysisRun.heartbeat_at.is_(None)) & (AnalysisRun.started_at < cutoff),
                ),
            )
            .with_for_update(skip_locked=True)
        )
    )
    for run in stale:
        # Interrupted, not failed: the step did nothing wrong, so the job queued again must not sit
        # out the failure cooldown (recent_failure) and skip it.
        await db.execute(
            update(RunStep)
            .where(RunStep.run_id == run.id, RunStep.status == StepStatus.RUNNING)
            .values(status=StepStatus.INTERRUPTED, error="The worker stopped.", completed_at=now)
        )
        has_waiting_run = await db.scalar(
            select(exists().where(AnalysisRun.entity_id == run.entity_id, AnalysisRun.status == RunStatus.QUEUED))
        )
        if run.type == RunType.ANALYZE and not has_waiting_run and run.attempts < MAX_RUN_ATTEMPTS:
            run.status = RunStatus.QUEUED
            run.started_at = None
            run.heartbeat_at = None
            logger.warning("Run %s lost its worker; queued again.", run.id)
        else:
            run.status = RunStatus.FAILED
            run.error = (
                f"The worker stopped {run.attempts} times during this run, so it was not queued again."
                if run.type == RunType.ANALYZE and run.attempts >= MAX_RUN_ATTEMPTS
                else "The worker stopped before the run finished."
            )
            run.completed_at = now
            logger.warning("Run %s lost its worker; marked failed.", run.id)
    await db.commit()
    return len(stale)


async def recent_failure(db: AsyncSession, entity_id: int, kind: StepKind) -> RunStep | None:
    """The entity's latest step of this kind, if it failed less than the cooldown ago.

    Only steps that finished on their own count: a step interrupted by a stopped worker is passed
    over, so the step before it decides.
    """
    latest = await db.scalar(
        select(RunStep)
        .join(AnalysisRun, AnalysisRun.id == RunStep.run_id)
        .where(
            AnalysisRun.entity_id == entity_id,
            RunStep.kind == kind,
            RunStep.status.in_((StepStatus.SUCCEEDED, StepStatus.FAILED)),
        )
        .order_by(RunStep.id.desc())
        .limit(1)
    )
    if (
        latest is not None
        and latest.status == StepStatus.FAILED
        and latest.completed_at is not None
        and latest.completed_at > datetime.now(UTC) - FAILED_STEP_COOLDOWN
    ):
        return latest
    return None


async def mark_step_failed(db: AsyncSession, run_id: int, kind: StepKind, error: BaseException) -> None:
    """A step that finished its model work can still fail afterwards (saving or applying the result)."""
    await db.rollback()
    await db.execute(
        update(RunStep)
        .where(RunStep.run_id == run_id, RunStep.kind == kind, RunStep.status == StepStatus.SUCCEEDED)
        .values(status=StepStatus.FAILED, outcome=None, error=str(error))
    )
    await db.commit()


async def attempt(
    db: AsyncSession, run: AnalysisRun, kind: StepKind, step: Callable[[], Awaitable[None]]
) -> list[str]:
    """Run one step unless it failed within the cooldown. Returns notes for the run.

    Raises JobFailed when the step fails: the steps after it depend on it, or would only fail the
    same way. A skipped step doesn't stop the job.
    """
    earlier = await recent_failure(db, run.entity_id, kind)
    if earlier is not None:
        retry_at = earlier.completed_at + FAILED_STEP_COOLDOWN
        note = f"Skipped {kind.value}: it failed at {earlier.completed_at:%H:%M} UTC; trying again after {retry_at:%H:%M}."
        db.add(RunStep(run_id=run.id, kind=kind, status=StepStatus.SKIPPED, error=note))
        await db.commit()
        return [note]
    try:
        await step()
    except Exception as error:
        await db.rollback()
        await db.refresh(run)
        raise JobFailed(f"{kind.value} failed: {error}") from error
    return []


async def count_unclassified_reviews(db: AsyncSession, entity_id: int) -> int:
    return await db.scalar(
        select(func.count())
        .select_from(Review)
        .where(
            Review.entity_id == entity_id,
            ~exists().where(ReviewTheme.review_id == Review.id),
        )
    )


async def analyze(db: AsyncSession, client: AsyncAnthropic, run: AnalysisRun) -> list[str]:
    """Look at the entity and do whatever it needs. Returns notes for the run; raises JobFailed."""
    entity_id = run.entity_id
    entity = await db.get(Entity, entity_id)
    notes: list[str] = []

    async def embed_step() -> None:
        tracked = await begin_step(db, entity_id, StepKind.EMBED, embedder.model, run)
        try:
            embedded, tokens = await embed_missing(db, embedder, entity_id)
        except Exception as error:
            await tracked.fail(db, error)
            raise
        await tracked.succeed(db, reviews_processed=embedded, input_tokens=tokens, outcome="saved")

    async def discover_step() -> None:
        await db.refresh(entity)
        _, result, _ = await run_discovery(db, client, entity, run=run)
        try:
            await save_discovered_themes(db, entity_id, run.id, result)
        except Exception as error:
            await mark_step_failed(db, run.id, StepKind.DISCOVER, error)
            raise

    async def classify_step() -> None:
        await db.refresh(entity)
        await classify.run_classification(db, client, entity, run=run, embedder=configured_embedder())

    async def confirm_step() -> None:
        tracked = await begin_step(db, entity_id, StepKind.CONFIRM, None, run)
        try:
            summary = await confirm_provisional_themes(db, entity_id)
        except Exception as error:
            await tracked.fail(db, error)
            raise
        await tracked.succeed(
            db,
            outcome="demoted" if summary.demoted else "confirmed",
            warnings=summary.describe() or None,
        )

    async def consolidate_step() -> None:
        await db.refresh(entity)
        outcome = await run_consolidation(db, client, entity, run=run)
        try:
            await apply_consolidation(db, run.id, outcome.result)
        except Exception as error:
            await mark_step_failed(db, run.id, StepKind.CONSOLIDATE, error)
            raise

    async def promote_step() -> None:
        tracked = await begin_step(db, entity_id, StepKind.PROMOTE, REFINE_MODEL, run)
        summary = ApplySummary()
        try:
            await describe_and_promote(db, client, entity_id, summary, True)
        except Exception as error:
            await tracked.fail(db, error, input_tokens=summary.input_tokens, output_tokens=summary.output_tokens)
            raise
        await tracked.succeed(
            db,
            input_tokens=summary.input_tokens,
            output_tokens=summary.output_tokens,
            outcome="promoted" if summary.promoted else "nothing promoted",
            warnings=f"Promoted {', '.join(summary.promoted)}." if summary.promoted else None,
        )

    embedder = configured_embedder()
    if embedder is not None and await needs_embedding(db, entity_id, embedder.model):
        try:
            notes += await attempt(db, run, StepKind.EMBED, embed_step)
        except JobFailed as failure:  # search by meaning waits; the analysis doesn't need the vectors
            notes.append(str(failure))

    # Not "has no themes": confirming can demote every theme, and discovering again would only
    # repeat the same sample-based guess and spend the same money.
    if not await has_established_themes(db, entity_id) and not await discovery_saved(db, entity_id):
        review_count = await db.scalar(
            select(func.count()).select_from(Review).where(Review.entity_id == entity_id)
        )
        if review_count < MIN_SAMPLE_SIZE:
            return [f"Waiting for {MIN_SAMPLE_SIZE} reviews to find themes; the entity has {review_count}."]
        notes += await attempt(db, run, StepKind.DISCOVER, discover_step)
        if not await has_established_themes(db, entity_id):
            return notes  # discovery was skipped; nothing below can run without themes

    if await count_unclassified_reviews(db, entity_id):
        notes += await attempt(db, run, StepKind.CLASSIFY, classify_step)

    # Only once every review is tagged: a count taken halfway would demote themes unfairly.
    if await has_provisional_themes(db, entity_id) and not await count_unclassified_reviews(db, entity_id):
        notes += await attempt(db, run, StepKind.CONFIRM, confirm_step)

    status = await trigger_status(db, entity_id)
    if status.should_consolidate:
        notes += await attempt(db, run, StepKind.CONSOLIDATE, consolidate_step)
        status = await trigger_status(db, entity_id)
    if status.should_promote:
        notes += await attempt(db, run, StepKind.PROMOTE, promote_step)

    # Not while themes are provisional: confirming may still demote them.
    if not await has_provisional_themes(db, entity_id):
        notes += await analyze_items(db, client, run)
    return notes


async def analyze_items(db: AsyncSession, client: AsyncAnthropic, run: AnalysisRun) -> list[str]:
    """Extract the items of the pairs not done yet, then group the names of the themes that are due.
    A failure is a note, not the job's failure: the theme results are complete without items."""
    entity_id = run.entity_id
    entity = await db.get(Entity, entity_id)
    notes: list[str] = []

    async def items_step() -> None:
        await db.refresh(entity)
        await extract_items.run_extraction(db, client, entity, run=run)

    async def group_step() -> None:
        await db.refresh(entity)
        await group_items.run_grouping(db, client, entity, due, min_new=group_items.MIN_NEW_NAMES, run=run)

    if await extract_items.has_pending(db, entity_id):
        try:
            notes += await attempt(db, run, StepKind.ITEMS, items_step)
        except JobFailed as failure:
            notes.append(str(failure))
    # Grouping goes ahead after a failed extraction: the chunks saved before it have names to group.
    themes = await extract_items.item_themes(db, entity_id)
    due = await group_items.themes_due(db, list(themes), group_items.MIN_NEW_NAMES) if themes else []
    if due:
        try:
            notes += await attempt(db, run, StepKind.GROUP_ITEMS, group_step)
        except JobFailed as failure:
            notes.append(str(failure))
    return notes


async def process_run(db: AsyncSession, client: AsyncAnthropic, run: AnalysisRun) -> None:
    """Analyze the entity for a claimed run and record how it ended."""
    heartbeat = start_heartbeat(run.id)
    run_id = run.id
    try:
        notes = await analyze(db, client, run)
        status, error, run_notes = RunStatus.SUCCEEDED, None, "; ".join(notes) or None
    except JobFailed as failure:
        status, error, run_notes = RunStatus.FAILED, str(failure), None
    except Exception as failure:  # a bug or an outage outside any step
        logger.exception("Run %s failed", run_id)
        await db.rollback()
        status, error, run_notes = RunStatus.FAILED, f"Unexpected error: {failure}", None
    finally:
        await stop_heartbeat(heartbeat)
    await db.refresh(run)
    run.status = status
    run.error = error
    run.notes = run_notes
    run.completed_at = datetime.now(UTC)
    await db.commit()


async def run_worker(client: AsyncAnthropic, *, once: bool = False, poll_seconds: float = POLL_SECONDS) -> None:
    """Claim and process runs until stopped. With `once`, stop when the queue is empty.

    An error outside a run (a dropped database connection, or an upload queueing a run between
    recovery's check and its commit) is logged and the loop carries on after the usual wait, so one
    bad moment doesn't stop the worker. A run that was being processed is left running, and its
    heartbeat going stale gets it recovered. With `once` the error is raised, so a script sees it.
    """
    while True:
        try:
            async with async_session_maker() as db:
                await recover_stale_runs(db)
                run = await claim_next_run(db)
                if run is not None:
                    logger.info("Run %s: analyzing entity %s", run.id, run.entity_id)
                    await process_run(db, client, run)
                    continue
        except Exception:
            if once:
                raise
            logger.exception("The worker loop failed; trying again in %s seconds", poll_seconds)
        if once:
            return
        await asyncio.sleep(poll_seconds)


async def main(once: bool) -> None:
    # The SDK waits (honoring the retry-after header, else backing off up to 8 seconds) and retries a
    # 429 or a server error. The default of 2 retries gave up after about 2 seconds, which is shorter
    # than the rate limit's window, so a step could fail on a limit that clears in seconds.
    client = AsyncAnthropic(api_key=settings.anthropic_api_key.get_secret_value(), max_retries=8)
    try:
        await run_worker(client, once=once)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Process queued analysis runs.")
    parser.add_argument("--once", action="store_true", help="stop when the queue is empty")
    args = parser.parse_args()
    try:
        asyncio.run(main(args.once))
    except KeyboardInterrupt:
        pass
