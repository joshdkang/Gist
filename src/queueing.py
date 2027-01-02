"""Queue the analysis an upload needs.

Every job is the same kind, `analyze`: when the worker runs it, it looks at the entity and does
whatever is needed (see worker.py). So an upload only has to make sure one job is waiting. A job
that is still waiting will see the reviews of every upload made before it starts, so a later upload
reuses it instead of queueing another. A job that has started has already looked at the entity, so
an upload while one is running queues a new job behind it.

An entity has at most one waiting and one running run, enforced by partial unique indexes. That is
what makes reuse safe when two uploads arrive together: the second insert fails and the endpoint
returns the first upload's run.
"""
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, exists, func, not_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from discover_themes import MIN_SAMPLE_SIZE, discovery_saved, has_established_themes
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
    Theme,
    ThemeKind,
)
from tracking import FAILED_STEP_COOLDOWN, UNSAVED_OUTCOMES, recent_failure

ACTIVE_STATUSES = (RunStatus.QUEUED, RunStatus.RUNNING)
# Automatic retries in a row after a job that left work (queue_retry). Each waits out the failure
# cooldown, so a failure that doesn't clear is tried for about three hours and then left to the owner.
MAX_AUTOMATIC_RETRIES = 3


def is_analysis_run():
    """A worker job, or a script's classify run or discovery that saved its result; never a cancelled run.

    The scripts also make runs that change nothing (a classify dry run, a discovery that only wrote
    a report, a consolidation proposal) and runs of their own for consolidation. Those are not
    what a user thinks of as the entity's latest analysis. A worker job always counts: it saves as
    it goes, so a failure still tells the user something.
    """
    unsaved_step = exists().where(RunStep.run_id == AnalysisRun.id, RunStep.outcome.in_(UNSAVED_OUTCOMES))
    return and_(
        # A cancelled run never started, so it says nothing about the entity.
        AnalysisRun.status != RunStatus.CANCELLED,
        or_(
            AnalysisRun.type == RunType.ANALYZE,
            # A script's item extraction adds detail below the themes; it isn't an analysis of the entity.
            and_(AnalysisRun.type.not_in([RunType.CONSOLIDATE, RunType.ITEMS]), not_(unsaved_step)),
        ),
    )


@dataclass
class QueueOutcome:
    run: AnalysisRun | None
    reused: bool = False
    message: str | None = None


async def count_runs_today(session: AsyncSession, user_id: uuid.UUID) -> int:
    """Runs this user requested in the last 24 hours, whatever their outcome.

    A cancelled run counts too: it cost nothing, but leaving it out would let a user queue and
    cancel without end, and the simpler rule is easier to explain. Automatic retries don't count:
    the user didn't ask for them, and MAX_AUTOMATIC_RETRIES already bounds them per run asked for."""
    return await session.scalar(
        select(func.count())
        .select_from(AnalysisRun)
        .where(
            AnalysisRun.requested_by == user_id,
            AnalysisRun.retry_number == 0,
            AnalysisRun.created_at > func.now() - timedelta(days=1),
        )
    )


def is_unclassified():
    """A review waiting for analysis: it has no tags. Every classified review has at least one row
    in review_themes, so this is also the worker's test for whether to classify."""
    return ~exists().where(ReviewTheme.review_id == Review.id)


async def count_unclassified_reviews(session: AsyncSession, entity_id: int) -> int:
    """The entity's reviews waiting for analysis."""
    return await session.scalar(
        select(func.count()).select_from(Review).where(Review.entity_id == entity_id, is_unclassified())
    )


async def has_active_run(session: AsyncSession, entity_id: int) -> bool:
    return await session.scalar(
        select(
            exists().where(AnalysisRun.entity_id == entity_id, AnalysisRun.status.in_(ACTIVE_STATUSES))
        )
    )


async def find_queued_run(session: AsyncSession, entity_id: int) -> AnalysisRun | None:
    return await session.scalar(
        select(AnalysisRun).where(AnalysisRun.entity_id == entity_id, AnalysisRun.status == RunStatus.QUEUED)
    )


QUEUED_INDEX = "uq_analysis_runs_entity_queued"  # at most one waiting run per entity


def is_queued_conflict(error: IntegrityError) -> bool:
    """The insert broke the one-waiting-run index, rather than something else such as a deleted entity."""
    return QUEUED_INDEX in str(error.orig)


async def queue_run(
    session: AsyncSession, entity_id: int, user_id: uuid.UUID | None, *, retry: bool = True
) -> QueueOutcome:
    """Insert a queued job, or return the one already waiting if another upload got there first."""
    try:
        async with session.begin_nested():
            run = AnalysisRun(
                entity_id=entity_id, requested_by=user_id, type=RunType.ANALYZE, status=RunStatus.QUEUED
            )
            session.add(run)
            await session.flush()
    except IntegrityError as error:
        # Only a clash with another waiting run is expected. Anything else (the entity deleted
        # during the upload, say) would fail the same way every time, so it is raised.
        if not is_queued_conflict(error):
            raise
        waiting = await find_queued_run(session, entity_id)
        if waiting is None:
            # It was claimed in between; queue ours behind it, once. A second clash is raised.
            if not retry:
                raise
            return await queue_run(session, entity_id, user_id, retry=False)
        return QueueOutcome(waiting, reused=True, message="Analysis was already queued for this entity.")
    return QueueOutcome(run)


async def queue_analysis(
    session: AsyncSession, entity: Entity, user_id: uuid.UUID | None, reviews_inserted: int
) -> QueueOutcome:
    """Make sure a job is waiting to analyze the upload, and commit. Returns what happened and why."""
    if reviews_inserted == 0:
        return QueueOutcome(None, message="No new reviews were added, so there is nothing to analyze.")

    has_themes = await session.scalar(
        select(
            select(Theme.id)
            .where(Theme.entity_id == entity.id, Theme.kind == ThemeKind.ESTABLISHED)
            .exists()
        )
    )
    if not has_themes:
        review_count = await session.scalar(
            select(func.count()).select_from(Review).where(Review.entity_id == entity.id)
        )
        if review_count < MIN_SAMPLE_SIZE:
            return QueueOutcome(
                None,
                message=f"Themes can be discovered once the entity has {MIN_SAMPLE_SIZE} reviews; it has {review_count}.",
            )

    waiting = await find_queued_run(session, entity.id)
    if waiting is not None and waiting.retry_number:
        # An automatic retry is waiting out a cooldown. The new reviews needn't wait with it: it
        # becomes this upload's run, claimable now (the worker still skips a step that failed
        # within the hour, and the chain of retries starts again from this run).
        waiting.not_before = None
        waiting.retry_number = 0
        waiting.requested_by = user_id
    outcome = (
        QueueOutcome(waiting, reused=True, message="Analysis was already queued for this entity.")
        if waiting is not None
        else await queue_run(session, entity.id, user_id)
    )
    await session.commit()
    return outcome


async def queue_reanalysis(session: AsyncSession, entity: Entity, user_id: uuid.UUID) -> QueueOutcome:
    """Queue an analysis without an upload ("Analyze again"), for reviews a run left unanalyzed (it
    failed, or was cancelled). Commits. Returns no run, with the reason, when a run would do nothing:
    - no review is waiting (every review has tags);
    - themes were never discovered and the entity has fewer than MIN_SAMPLE_SIZE reviews;
    - the step the run needs (discover, or else classify) failed within FAILED_STEP_COOLDOWN, so
      the worker would skip it, and the run would do nothing but use one of the day's runs.
    These are the worker's own tests (worker.analyze), so a run queued here has work it will do.
    A run already waiting is reused, as an upload does.
    """
    waiting = await count_unclassified_reviews(session, entity.id)
    if waiting == 0:
        return QueueOutcome(None, message="Every review has been analyzed, so there is nothing to analyze again.")
    queued = await find_queued_run(session, entity.id)
    if queued is not None:
        if queued.not_before is not None and queued.not_before > datetime.now(UTC):
            # An automatic retry: starting it sooner would only skip the step that failed.
            message = f"An automatic retry is already queued for {queued.not_before:%H:%M} UTC."
        else:
            message = "Analysis is already queued for this entity."
        return QueueOutcome(queued, reused=True, message=message)

    needs_discovery = not await has_established_themes(session, entity.id) and not await discovery_saved(
        session, entity.id
    )
    if needs_discovery:
        review_count = await session.scalar(
            select(func.count()).select_from(Review).where(Review.entity_id == entity.id)
        )
        if review_count < MIN_SAMPLE_SIZE:
            return QueueOutcome(
                None,
                message=f"Themes can be discovered once the entity has {MIN_SAMPLE_SIZE} reviews; it has {review_count}.",
            )
    step = StepKind.DISCOVER if needs_discovery else StepKind.CLASSIFY
    failed = await recent_failure(session, entity.id, step)
    if failed is not None:
        retry_at = failed.completed_at + FAILED_STEP_COOLDOWN
        return QueueOutcome(
            None,
            message=(
                f"The {step.value} step failed at {failed.completed_at:%H:%M} UTC; "
                f"it can be tried again after {retry_at:%H:%M} UTC."
            ),
        )

    outcome = await queue_run(session, entity.id, user_id)
    await session.commit()
    return outcome


async def retry_due(session: AsyncSession, run: AnalysisRun, failed: bool) -> tuple[bool, datetime | None]:
    """Whether a finished worker job left work a retry could do, and the earliest time it could.

    Work is left when the job failed, when one of its steps failed or was skipped (during an
    earlier failure's cooldown), or when reviews are still without tags on an entity that can be
    analyzed (the run's cap left some over). Not for reviews an entity under MIN_SAMPLE_SIZE is
    waiting with on purpose. The time is when the cooldown of every step that failed ends, since
    the worker skips a step before then; a job that failed outside any step waits the cooldown too.
    """
    troubled = (
        await session.scalars(
            select(RunStep.kind)
            .where(RunStep.run_id == run.id, RunStep.status.in_((StepStatus.FAILED, StepStatus.SKIPPED)))
            .distinct()
        )
    ).all()
    retry_at: datetime | None = None
    for kind in troubled:
        failure = await recent_failure(session, run.entity_id, kind)
        if failure is not None:
            ends = failure.completed_at + FAILED_STEP_COOLDOWN
            retry_at = ends if retry_at is None else max(retry_at, ends)
    if failed and retry_at is None:
        retry_at = datetime.now(UTC) + FAILED_STEP_COOLDOWN
    if failed or troubled:
        return True, retry_at

    if await count_unclassified_reviews(session, run.entity_id) == 0:
        return False, None
    analyzable = await has_established_themes(session, run.entity_id) or await discovery_saved(
        session, run.entity_id
    )
    if not analyzable:
        review_count = await session.scalar(
            select(func.count()).select_from(Review).where(Review.entity_id == run.entity_id)
        )
        analyzable = review_count >= MIN_SAMPLE_SIZE
    return analyzable, None


async def queue_retry(session: AsyncSession, run: AnalysisRun, failed: bool) -> str | None:
    """After a worker job, queue an automatic retry if it left work. Returns a note for the run.

    The retry is an ordinary `analyze` job that no worker claims before `not_before` (the end of
    the failure cooldown), so a temporary failure (an outage, a rate limit) clears without the owner
    doing anything. At most MAX_AUTOMATIC_RETRIES in a row: after that the owner decides (Analyze
    again, or discard). Nothing is queued when a run is already waiting, since it will do the same
    work. Doesn't commit: the caller commits it with the run's own outcome.
    """
    if run.type != RunType.ANALYZE:
        return None
    due, retry_at = await retry_due(session, run, failed)
    if not due:
        return None
    if run.retry_number >= MAX_AUTOMATIC_RETRIES:
        return (
            f"Work is left, but this was automatic retry {run.retry_number} of {MAX_AUTOMATIC_RETRIES}, "
            "so no more are queued."
        )
    if await find_queued_run(session, run.entity_id) is not None:
        return None
    number = run.retry_number + 1
    try:
        async with session.begin_nested():
            session.add(
                AnalysisRun(
                    entity_id=run.entity_id, requested_by=run.requested_by, type=RunType.ANALYZE,
                    status=RunStatus.QUEUED, retry_number=number, not_before=retry_at,
                )
            )
            await session.flush()
    except IntegrityError as error:
        if not is_queued_conflict(error):
            raise
        return None  # an upload queued one in between; it covers the work
    when = f" for {retry_at:%H:%M} UTC" if retry_at is not None else ""
    return f"Queued automatic retry {number} of {MAX_AUTOMATIC_RETRIES}{when}."
