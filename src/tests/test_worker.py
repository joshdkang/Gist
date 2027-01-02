"""The worker's main loop. (Its item steps are tested in test_items.py.)"""
import pytest

import worker


class Stop(BaseException):
    """Ends the loop from inside the test, as stopping the process would."""


async def test_an_error_outside_a_run_is_logged_and_the_loop_carries_on(monkeypatch, caplog):
    calls = []

    async def flaky_recovery(db):
        calls.append("recover")
        if len(calls) == 1:
            raise ConnectionError("the database went away")

    async def no_runs(db):
        return None

    waits = []

    async def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            raise Stop

    monkeypatch.setattr(worker, "recover_stale_runs", flaky_recovery)
    monkeypatch.setattr(worker, "claim_next_run", no_runs)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        await worker.run_worker(client=None, poll_seconds=7)
    assert calls == ["recover", "recover"] and waits == [7, 7]   # the failed pass waited, then went on
    assert "the database went away" in caplog.text


async def test_with_once_an_error_is_raised(monkeypatch):
    async def broken(db):
        raise ConnectionError("the database went away")

    monkeypatch.setattr(worker, "recover_stale_runs", broken)
    with pytest.raises(ConnectionError):
        await worker.run_worker(client=None, once=True)


# --- automatic retries ------------------------------------------------------------------------

from datetime import UTC, datetime  # noqa: E402

from sqlalchemy import select  # noqa: E402

import queueing  # noqa: E402
import tracking  # noqa: E402
from models import AnalysisRun, Review, RunStatus, RunStep, RunType, StepKind, StepStatus  # noqa: E402
from tracking import FAILED_STEP_COOLDOWN  # noqa: E402


@pytest.fixture
def no_heartbeats(monkeypatch):
    # The test session's connection can't be shared with a heartbeat on its own connection.
    monkeypatch.setattr(tracking, "heartbeats_enabled", False)


async def running_job(db, entity_id, retry_number=0, requested_by=None):
    run = AnalysisRun(entity_id=entity_id, type=RunType.ANALYZE, status=RunStatus.RUNNING,
                      retry_number=retry_number, requested_by=requested_by)
    db.add(run)
    await db.flush()
    return run


def job_that_fails_classify(monkeypatch):
    async def analyze(db, client, run):
        db.add(RunStep(run_id=run.id, kind=StepKind.CLASSIFY, status=StepStatus.FAILED,
                       completed_at=datetime.now(UTC), error="classify failed: the model is down"))
        await db.commit()
        raise worker.JobFailed("classify failed: the model is down")
    monkeypatch.setattr(worker, "analyze", analyze)


async def queued_runs(db, entity_id):
    return (await db.scalars(select(AnalysisRun).where(
        AnalysisRun.entity_id == entity_id, AnalysisRun.status == RunStatus.QUEUED))).all()


async def test_a_failed_job_queues_a_retry_after_the_cooldown(db, seeded, alice, monkeypatch, no_heartbeats):
    job_that_fails_classify(monkeypatch)
    run = await running_job(db, seeded.entity_id, requested_by=alice.id)
    await worker.process_run(db, None, run)
    assert run.status == RunStatus.FAILED and "Queued automatic retry 1 of 3" in run.notes
    [retry] = await queued_runs(db, seeded.entity_id)
    assert retry.retry_number == 1 and retry.requested_by == alice.id and retry.type == RunType.ANALYZE
    failed_at = await db.scalar(select(RunStep.completed_at).where(RunStep.run_id == run.id))
    assert retry.not_before == failed_at + FAILED_STEP_COOLDOWN
    assert await queueing.count_runs_today(db, alice.id) == 1                 # the retry doesn't count


async def test_the_chain_stops_after_three_retries(db, seeded, monkeypatch, no_heartbeats):
    job_that_fails_classify(monkeypatch)
    run = await running_job(db, seeded.entity_id, retry_number=queueing.MAX_AUTOMATIC_RETRIES)
    await worker.process_run(db, None, run)
    assert "so no more are queued" in run.notes
    assert await queued_runs(db, seeded.entity_id) == []


async def test_a_waiting_run_means_no_retry(db, seeded, monkeypatch, no_heartbeats):
    job_that_fails_classify(monkeypatch)
    run = await running_job(db, seeded.entity_id)
    waiting = AnalysisRun(entity_id=seeded.entity_id, type=RunType.ANALYZE, status=RunStatus.QUEUED)
    db.add(waiting)
    await db.flush()
    await worker.process_run(db, None, run)
    assert [queued.id for queued in await queued_runs(db, seeded.entity_id)] == [waiting.id]


async def test_a_job_that_finished_everything_queues_nothing(db, seeded, monkeypatch, no_heartbeats):
    async def analyze(db, client, run):
        return []
    monkeypatch.setattr(worker, "analyze", analyze)
    run = await running_job(db, seeded.entity_id)
    await worker.process_run(db, None, run)
    assert run.status == RunStatus.SUCCEEDED and run.notes is None
    assert await queued_runs(db, seeded.entity_id) == []


async def test_reviews_left_by_the_cap_are_retried_at_once(db, seeded, monkeypatch, no_heartbeats):
    async def analyze(db, client, run):
        return []
    monkeypatch.setattr(worker, "analyze", analyze)
    import_id = await db.scalar(select(Review.import_id).where(Review.entity_id == seeded.entity_id).limit(1))
    db.add(Review(entity_id=seeded.entity_id, import_id=import_id, content_hash="left-over", text="Left over by the cap"))
    run = await running_job(db, seeded.entity_id)
    await worker.process_run(db, None, run)
    [retry] = await queued_runs(db, seeded.entity_id)
    assert retry.not_before is None and retry.retry_number == 1               # nothing failed: no wait


async def test_an_entity_waiting_for_125_reviews_is_not_retried(db, call, monkeypatch, no_heartbeats):
    async def analyze(db, client, run):
        return ["Waiting for 125 reviews to find themes; the entity has 1."]
    monkeypatch.setattr(worker, "analyze", analyze)
    from models import Import, ImportStatus
    entity_id = (await call("POST", "/entities", json={"name": "Small"})).json()["id"]
    data_import = Import(entity_id=entity_id, filename="a.csv", source="csv", status=ImportStatus.COMPLETED)
    db.add(data_import)
    await db.flush()
    db.add(Review(entity_id=entity_id, import_id=data_import.id, content_hash="one", text="Only one review so far"))
    run = await running_job(db, entity_id)
    await worker.process_run(db, None, run)
    assert await queued_runs(db, entity_id) == []


async def test_a_retry_is_not_claimed_before_its_time(db, seeded):
    retry = AnalysisRun(entity_id=seeded.entity_id, type=RunType.ANALYZE, status=RunStatus.QUEUED,
                        retry_number=1, not_before=datetime.now(UTC) + FAILED_STEP_COOLDOWN)
    db.add(retry)
    await db.commit()
    claimed = await worker.claim_next_run(db)
    assert claimed is None or claimed.id != retry.id        # another database run may be claimable
    await db.refresh(retry)
    assert retry.status == RunStatus.QUEUED
