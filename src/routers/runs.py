"""Analysis job status for an entity, so a frontend can poll a run it just queued, and cancelling a
queued run."""
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from access import get_owned_entity, get_readable_entity
from database import get_db
from models import AnalysisRun, Entity, RunStatus, RunStep
from schemas import RunDetail, RunOut, StepOut

router = APIRouter(prefix="/entities/{entity_id}/runs", tags=["runs"])


async def run_detail(db: AsyncSession, run: AnalysisRun) -> RunDetail:
    steps = await db.scalars(select(RunStep).where(RunStep.run_id == run.id).order_by(RunStep.id))
    return RunDetail(
        **RunOut.model_validate(run).model_dump(),
        steps=[StepOut.model_validate(step) for step in steps],
    )


@router.get("", response_model=list[RunOut])
async def list_runs(
    run_status: RunStatus | None = Query(None, alias="status"),
    limit: int = Query(20, ge=1, le=100),
    entity: Entity = Depends(get_readable_entity),
    db: AsyncSession = Depends(get_db),
):
    """The entity's runs, newest first."""
    query = select(AnalysisRun).where(AnalysisRun.entity_id == entity.id)
    if run_status is not None:
        query = query.where(AnalysisRun.status == run_status)
    runs = await db.scalars(query.order_by(AnalysisRun.id.desc()).limit(limit))
    return list(runs)


@router.get("/{run_id}", response_model=RunDetail)
async def read_run(
    run_id: int,
    entity: Entity = Depends(get_readable_entity),
    db: AsyncSession = Depends(get_db),
):
    run = await db.get(AnalysisRun, run_id)
    if run is None or run.entity_id != entity.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found.")
    return await run_detail(db, run)


@router.post("/{run_id}/cancel", response_model=RunOut)
async def cancel_run(
    run_id: int,
    entity: Entity = Depends(get_owned_entity),
    db: AsyncSession = Depends(get_db),
):
    """Cancel a queued run, for the owner. A run that has started can't be cancelled: it finishes or
    fails, because stopping it halfway would leave a step's work half saved.

    The reviews it would have analyzed stay, waiting for the next analysis (queued by the next
    upload). The check and the change are one UPDATE, so a worker claiming the run at the same
    moment either gets it first (this is a 409) or finds it cancelled: the claim holds the row
    locked, and this UPDATE waits for it and then sees the run is no longer queued.
    """
    cancelled = await db.scalar(
        update(AnalysisRun)
        .where(AnalysisRun.id == run_id, AnalysisRun.entity_id == entity.id, AnalysisRun.status == RunStatus.QUEUED)
        .values(status=RunStatus.CANCELLED, completed_at=func.now())
        .returning(AnalysisRun)
    )
    if cancelled is None:
        run = await db.get(AnalysisRun, run_id)
        if run is None or run.entity_id != entity.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found.")
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"The run is {run.status.value}; only a queued run can be cancelled."
        )
    await db.commit()
    return cancelled
