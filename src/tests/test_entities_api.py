"""Entities, uploads, the analysis queue and run status, over HTTP with signed tokens."""
import json

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError

import queueing
from config import settings
from discover_themes import MIN_SAMPLE_SIZE
from models import (
    AnalysisRun,
    Import,
    ImportStatus,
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

MAPPING = json.dumps({"text": "review", "rating": "stars", "review_date": "when"})
SCALE = json.dumps({"type": "numeric", "min": 1, "max": 5})


# Enough reviews for an entity's first analysis: discovery needs MIN_SAMPLE_SIZE.
ENOUGH = MIN_SAMPLE_SIZE + 10


def csv_bytes(count: int, start: int = 0) -> bytes:
    lines = ["review,stars,when"]
    lines += [
        f'"Review {i}: the parking and the service were notable, visit {i}",{(i % 5) + 1},2026-01-{(i % 28) + 1:02d}'
        for i in range(start, start + count)
    ]
    return ("\n".join(lines) + "\n").encode()


@pytest.fixture
def upload(call, alice):
    async def send(entity_id, content, person=alice, mapping=MAPPING, scale=SCALE, name="reviews.csv"):
        data = {"mapping": mapping}
        if scale is not None:
            data["rating_scale"] = scale
        return await call(
            "POST", f"/entities/{entity_id}/imports", person=person,
            files={"file": (name, content, "text/csv")}, data=data,
        )
    return send


@pytest.fixture
async def entity(call):
    return (await call("POST", "/entities", json={"name": "My app"})).json()


async def tag_every_review(db, entity_id: int) -> None:
    """Tag the entity's untagged reviews with General, as if a run had analyzed them."""
    general = await db.scalar(select(Theme.id).where(Theme.entity_id == entity_id, Theme.kind == ThemeKind.GENERAL))
    run = AnalysisRun(entity_id=entity_id, type=RunType.CLASSIFY, status=RunStatus.SUCCEEDED)
    db.add(run)
    await db.flush()
    untagged = (await db.scalars(select(Review.id).where(
        Review.entity_id == entity_id, ~Review.id.in_(select(ReviewTheme.review_id))))).all()
    if untagged:
        await db.execute(insert(ReviewTheme), [{"review_id": review_id, "theme_id": general, "run_id": run.id}
                                               for review_id in untagged])
    await db.commit()


async def count(db, model, **filters) -> int:
    query = select(func.count()).select_from(model)
    for column, value in filters.items():
        query = query.where(getattr(model, column) == value)
    return await db.scalar(query)


# --- sign-in ---------------------------------------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("POST", "/entities"), ("GET", "/entities"), ("GET", "/entities/1"), ("PATCH", "/entities/1"),
    ("DELETE", "/entities/1"), ("POST", "/entities/1/imports"), ("GET", "/entities/1/imports"),
    ("GET", "/entities/1/runs"), ("GET", "/entities/1/runs/1"), ("POST", "/entities/1/runs/1/cancel"), ("POST", "/entities/1/runs"),
    ("DELETE", "/entities/1/imports/1/unanalyzed"),
    ("GET", "/entities/1/themes"),
])
async def test_every_endpoint_needs_a_sign_in(call, method, path):
    assert (await call(method, path, person=None)).status_code == 401


# --- create ----------------------------------------------------------------------------------

async def test_create_cleans_fields_and_adds_the_general_theme(call, db):
    response = await call("POST", "/entities", json={
        "name": "  My   app ", "description": "A budgeting\napp for iOS ", "metadata": {"k": 1}})
    assert response.status_code == 201
    created = response.json()
    assert created["name"] == "My app" and created["description"] == "A budgeting app for iOS"
    assert created["is_owner"] and not created["is_public"]
    assert created["review_count"] == 0 and created["metadata"] == {"k": 1}
    assert await count(db, Theme, entity_id=created["id"], kind=ThemeKind.GENERAL) == 1


@pytest.mark.parametrize("body", [
    {}, {"name": ""}, {"name": "   "}, {"name": "x" * 201},
    {"name": "ok", "description": "d" * 1001}, {"name": "ok", "metadata": {"big": "x" * 11000}},
])
async def test_create_rejects_bad_fields(call, body):
    assert (await call("POST", "/entities", json=body)).status_code == 422


async def test_a_blank_description_becomes_none(call):
    response = await call("POST", "/entities", json={"name": "ok", "description": "   "})
    assert response.json()["description"] is None


async def test_entity_limit_is_per_user(call, bob, monkeypatch):
    monkeypatch.setattr(settings, "max_entities_per_user", 2)
    for name in ("one", "two"):
        assert (await call("POST", "/entities", json={"name": name})).status_code == 201
    response = await call("POST", "/entities", json={"name": "three"})
    assert response.status_code == 403 and "at most 2" in response.json()["detail"]
    assert (await call("POST", "/entities", person=bob, json={"name": "bobs"})).status_code == 201


# --- list and get ----------------------------------------------------------------------------

async def test_listing_scopes_and_other_peoples_entities(call, bob, public_entity, entity):
    bobs = (await call("POST", "/entities", person=bob, json={"name": "bobs"})).json()
    mine = (await call("GET", "/entities?scope=mine")).json()
    public = (await call("GET", "/entities?scope=public")).json()
    everything = (await call("GET", "/entities")).json()
    assert [item["id"] for item in mine] == [entity["id"]] and mine[0]["is_owner"]
    assert public_entity.id in [item["id"] for item in public] and not any(item["is_owner"] for item in public)
    assert {item["id"] for item in everything} == {item["id"] for item in mine + public}
    assert bobs["id"] not in [item["id"] for item in everything]           # private entities are never listed


async def test_listing_pages_and_validates(call, entity):
    for name in ("two", "three"):
        await call("POST", "/entities", json={"name": name})
    assert len((await call("GET", "/entities?scope=mine&limit=2")).json()) == 2
    assert len((await call("GET", "/entities?scope=mine&limit=2&offset=2")).json()) == 1
    assert (await call("GET", "/entities?scope=nope")).status_code == 422
    assert (await call("GET", "/entities?limit=0")).status_code == 422


async def test_get_hides_entities_the_user_cannot_see(call, bob, entity, public_entity):
    detail = (await call("GET", f"/entities/{entity['id']}")).json()
    assert detail["import_count"] == 0 and detail["latest_run"] is None
    assert (await call("GET", f"/entities/{entity['id']}", person=bob)).status_code == 404
    assert (await call("GET", "/entities/999999999")).status_code == 404
    public = (await call("GET", f"/entities/{public_entity.id}", person=bob)).json()
    assert public["is_public"] and public["is_owner"] is False


# --- patch -----------------------------------------------------------------------------------

async def test_patch_changes_only_the_fields_sent(call, entity):
    path = f"/entities/{entity['id']}"
    response = await call("PATCH", path, json={"name": "Renamed", "description": None})
    assert response.status_code == 200
    assert response.json()["name"] == "Renamed" and response.json()["description"] is None
    response = await call("PATCH", path, json={"description": "Now described"})
    assert response.json()["name"] == "Renamed" and response.json()["description"] == "Now described"
    assert (await call("PATCH", path, json={"name": "  "})).status_code == 422


async def test_only_the_owner_can_patch(call, bob, entity, public_entity):
    assert (await call("PATCH", f"/entities/{entity['id']}", person=bob, json={"name": "x"})).status_code == 404
    assert (await call("PATCH", f"/entities/{public_entity.id}", json={"name": "x"})).status_code == 403


# --- upload errors ---------------------------------------------------------------------------

async def test_upload_needs_ownership(upload, bob, entity, public_entity):
    assert (await upload(entity["id"], csv_bytes(5), person=bob)).status_code == 404
    assert (await upload(public_entity.id, csv_bytes(5))).status_code == 403


async def test_bad_mappings_and_files_are_rejected_and_insert_nothing(call, upload, entity, db):
    entity_id = entity["id"]
    response = await upload(entity_id, csv_bytes(5), mapping="{not json")
    assert response.status_code == 422 and "mapping" in response.json()["detail"]
    assert (await upload(entity_id, csv_bytes(5), mapping=json.dumps({"title": "review"}))).status_code == 422
    response = await upload(entity_id, csv_bytes(5), scale=None)
    assert response.status_code == 422 and "rating_scale is required" in response.json()["detail"]
    assert (await upload(entity_id, csv_bytes(5), scale=json.dumps({"type": "stars"}))).status_code == 422
    # Postgres's jsonb can't store an infinite number, so this was a 500.
    response = await upload(entity_id, csv_bytes(5), scale='{"type": "numeric", "min": 1, "max": 1e999}')
    assert response.status_code == 422 and "rating_scale" in response.json()["detail"]
    response = await upload(entity_id, csv_bytes(5), scale=json.dumps({"type": "numeric", "min": 5, "max": 1}))
    assert response.status_code == 422 and "min must be below max" in response.json()["detail"]
    response = await upload(entity_id, csv_bytes(5), mapping=json.dumps({"text": "body", "rating": "stars"}))
    assert response.status_code == 422 and "body" in response.json()["detail"]
    response = await upload(entity_id, "review\n\xe9\n".encode("latin-1"), mapping=json.dumps({"text": "review"}), scale=None)
    assert response.status_code == 422 and "UTF-8" in response.json()["detail"]
    assert (await call("POST", f"/entities/{entity_id}/imports", data={"mapping": MAPPING})).status_code == 422
    assert await count(db, Review, entity_id=entity_id) == 0


async def test_upload_size_and_row_limits(upload, entity, db, monkeypatch):
    entity_id = entity["id"]
    monkeypatch.setattr(settings, "max_upload_rows", 10)
    response = await upload(entity_id, csv_bytes(11))
    assert response.status_code == 413 and "limit is 10" in response.json()["detail"]
    assert (await upload(entity_id, csv_bytes(10))).status_code == 201     # exactly at the limit
    monkeypatch.setattr(settings, "max_upload_bytes", 200)
    assert (await upload(entity_id, csv_bytes(20))).status_code == 413
    assert await count(db, Review, entity_id=entity_id) == 10             # only the at-limit upload landed


async def test_uploads_are_refused_past_the_reviews_waiting_for_analysis(upload, entity, db, monkeypatch):
    entity_id = entity["id"]
    monkeypatch.setattr(settings, "max_reviews_waiting", ENOUGH + 10)
    first = (await upload(entity_id, csv_bytes(ENOUGH))).json()               # queues a run
    assert first["analysis"]["run"]["status"] == "queued"

    refused = await upload(entity_id, csv_bytes(11, start=1000))
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert f"{ENOUGH} reviews are still waiting for the analysis under way" in detail
    assert "at most 10 rows now" in detail
    assert await count(db, Review, entity_id=entity_id) == ENOUGH             # nothing inserted
    assert await count(db, Import, entity_id=entity_id) == 1                  # not even the import row

    assert (await upload(entity_id, csv_bytes(10, start=1000))).status_code == 201   # exactly at the cap

    # With no run going, the reviews left over are from an analysis that didn't finish.
    await db.execute(update(AnalysisRun).where(AnalysisRun.entity_id == entity_id).values(status=RunStatus.FAILED))
    await db.commit()
    detail = (await upload(entity_id, csv_bytes(1, start=2000))).json()["detail"]
    assert f"{ENOUGH + 10} reviews from earlier uploads have not been analyzed yet" in detail
    assert detail.endswith("analyze them again or discard them, then upload the file.")   # no room left

    # Classified reviews don't count: tag every review and the same file fits.
    general = await db.scalar(select(Theme.id).where(Theme.entity_id == entity_id, Theme.kind == ThemeKind.GENERAL))
    review_ids = (await db.scalars(select(Review.id).where(Review.entity_id == entity_id))).all()
    await db.execute(insert(ReviewTheme), [{"review_id": review_id, "theme_id": general, "run_id": first["analysis"]["run"]["id"]}
                                           for review_id in review_ids])
    await db.commit()
    assert (await upload(entity_id, csv_bytes(1, start=2000))).status_code == 201


# --- upload and the analysis queue -----------------------------------------------------------

async def test_duplicates_are_skipped_and_small_entities_queue_nothing(upload, entity):
    entity_id = entity["id"]
    await upload(entity_id, csv_bytes(10))
    again = (await upload(entity_id, csv_bytes(10))).json()                 # the same 10 reviews
    assert again["import"]["rows_received"] == 10 and again["import"]["rows_inserted"] == 0
    assert again["import"]["rows_skipped"] == 10
    assert again["analysis"]["run"] is None and "nothing to analyze" in again["analysis"]["message"]

    second = (await upload(entity_id, csv_bytes(10, start=10), name="second.csv")).json()
    assert second["import"]["rows_inserted"] == 10 and second["import"]["filename"] == "second.csv"
    assert second["import"]["status"] == "completed"
    assert second["import"]["rating_scale"] == {"type": "numeric", "min": 1.0, "max": 5.0}
    assert second["analysis"]["run"] is None
    assert f"{MIN_SAMPLE_SIZE} reviews" in second["analysis"]["message"] and "has 20" in second["analysis"]["message"]


async def test_enough_reviews_queue_one_job_for_the_user(upload, entity, db, alice):
    entity_id = entity["id"]
    response = await upload(entity_id, csv_bytes(ENOUGH))
    assert response.status_code == 201
    job = response.json()["analysis"]
    assert job["run"]["type"] == "analyze" and job["run"]["status"] == "queued" and not job["reused"]
    run = await db.get(AnalysisRun, job["run"]["id"])
    assert run.requested_by == alice.id and run.entity_id == entity_id


async def test_a_waiting_job_is_reused_but_a_running_one_is_not(upload, call, entity, db):
    entity_id = entity["id"]
    first = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    again = (await upload(entity_id, csv_bytes(5, start=1000))).json()["analysis"]
    assert again["run"]["id"] == first and again["reused"] and "already queued" in again["message"]
    assert await count(db, AnalysisRun, entity_id=entity_id) == 1

    # A running job has already looked at the entity, so the next upload queues a new job behind it.
    await db.execute(update(AnalysisRun).where(AnalysisRun.id == first).values(status=RunStatus.RUNNING))
    await db.commit()
    second = (await upload(entity_id, csv_bytes(5, start=2000))).json()["analysis"]
    assert second["run"]["id"] != first and not second["reused"] and second["run"]["status"] == "queued"
    third = (await upload(entity_id, csv_bytes(5, start=2500))).json()["analysis"]
    assert third["run"]["id"] == second["run"]["id"] and third["reused"]
    assert await count(db, AnalysisRun, entity_id=entity_id) == 2
    assert (await call("DELETE", f"/entities/{entity_id}")).status_code == 409   # busy entities can't be deleted


async def test_losing_the_race_to_queue_reuses_the_winner(upload, entity, db, alice):
    entity_id = entity["id"]
    queued = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    lost = await queueing.queue_run(db, entity_id, alice.id)             # the unique index refuses a second
    assert lost.reused and lost.run.id == queued
    assert await count(db, AnalysisRun, entity_id=entity_id, status=RunStatus.QUEUED) == 1


async def test_queueing_for_a_deleted_entity_fails_at_once(entity, db, alice):
    # Only a clash with the waiting run is retried; a foreign-key violation used to repeat until
    # RecursionError. The nested transaction leaves the session usable afterwards.
    with pytest.raises(IntegrityError, match="foreign key"):
        await queueing.queue_run(db, entity["id"] + 10_000_000, alice.id)
    assert await count(db, AnalysisRun, entity_id=entity["id"]) == 0


async def test_an_entity_has_at_most_one_running_run(entity, db):
    db.add(AnalysisRun(entity_id=entity["id"], type=RunType.CLASSIFY, status=RunStatus.RUNNING))
    await db.commit()
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            db.add(AnalysisRun(entity_id=entity["id"], type=RunType.CLASSIFY, status=RunStatus.RUNNING))
            await db.flush()


async def test_daily_run_limit_is_per_user_and_inserts_nothing(upload, entity, db, alice, bob, monkeypatch):
    entity_id = entity["id"]
    await upload(entity_id, csv_bytes(ENOUGH))
    monkeypatch.setattr(settings, "max_runs_per_user_per_day", 1)
    assert await queueing.count_runs_today(db, alice.id) == 1
    response = await upload(entity_id, csv_bytes(5, start=7000))
    assert response.status_code == 429 and "1 analysis runs" in response.json()["detail"]
    assert await count(db, Review, entity_id=entity_id) == ENOUGH           # nothing inserted
    assert await queueing.count_runs_today(db, bob.id) == 0


# --- run status ------------------------------------------------------------------------------

async def test_run_list_and_detail(upload, call, entity, db, bob):
    entity_id = entity["id"]
    first = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    await db.execute(update(AnalysisRun).where(AnalysisRun.id == first).values(status=RunStatus.RUNNING))
    await db.commit()
    second = (await upload(entity_id, csv_bytes(5, start=2000))).json()["analysis"]["run"]["id"]

    runs = (await call("GET", f"/entities/{entity_id}/runs")).json()
    assert [run["id"] for run in runs] == [second, first]                  # newest first
    assert set(runs[0]) == {"id", "type", "status", "reviews_processed", "input_tokens", "output_tokens",
                            "error", "notes", "created_at", "started_at", "completed_at", "not_before",
                            "retry_number"}
    queued = (await call("GET", f"/entities/{entity_id}/runs?status=queued")).json()
    assert [run["id"] for run in queued] == [second]
    assert (await call("GET", f"/entities/{entity_id}/runs?status=bogus")).status_code == 422

    db.add(RunStep(run_id=first, kind=StepKind.CLASSIFY, status=StepStatus.RUNNING, model="m", reviews_processed=7))
    await db.commit()
    detail = (await call("GET", f"/entities/{entity_id}/runs/{first}")).json()
    assert len(detail["steps"]) == 1
    assert detail["steps"][0]["kind"] == "classify" and detail["steps"][0]["reviews_processed"] == 7
    assert (await call("GET", f"/entities/{entity_id}/runs/999999999")).status_code == 404
    assert (await call("GET", f"/entities/{entity_id}/runs", person=bob)).status_code == 404


async def test_the_owner_can_cancel_a_queued_run(upload, call, entity, db):
    entity_id = entity["id"]
    run_id = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    assert (await call("GET", f"/entities/{entity_id}")).json()["latest_run"]["id"] == run_id

    cancelled = await call("POST", f"/entities/{entity_id}/runs/{run_id}/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "cancelled" and cancelled.json()["completed_at"] is not None
    again = await call("POST", f"/entities/{entity_id}/runs/{run_id}/cancel")
    assert again.status_code == 409 and "is cancelled" in again.json()["detail"]

    # A cancelled run says nothing about the entity: it isn't the latest run, in the detail or the list.
    assert (await call("GET", f"/entities/{entity_id}")).json()["latest_run"] is None
    listed = (await call("GET", "/entities?scope=mine")).json()
    assert next(item for item in listed if item["id"] == entity_id)["latest_run_status"] is None

    # The reviews stay, and the next upload queues a new run for them.
    assert await count(db, Review, entity_id=entity_id) == ENOUGH
    queued = (await upload(entity_id, csv_bytes(5, start=3000))).json()["analysis"]
    assert queued["run"]["id"] != run_id and not queued["reused"]


async def test_a_started_run_can_not_be_cancelled_and_deleting_needs_none_waiting(upload, call, entity, db):
    entity_id = entity["id"]
    run_id = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    assert (await call("DELETE", f"/entities/{entity_id}")).status_code == 409
    await db.execute(update(AnalysisRun).where(AnalysisRun.id == run_id).values(status=RunStatus.RUNNING))
    await db.commit()
    refused = await call("POST", f"/entities/{entity_id}/runs/{run_id}/cancel")
    assert refused.status_code == 409 and "is running" in refused.json()["detail"]
    assert (await db.get(AnalysisRun, run_id, populate_existing=True)).status == RunStatus.RUNNING

    # Once it has finished, cancelling the next queued run frees the entity for deleting.
    await db.execute(update(AnalysisRun).where(AnalysisRun.id == run_id).values(status=RunStatus.SUCCEEDED))
    await db.commit()
    next_run = (await upload(entity_id, csv_bytes(5, start=3000))).json()["analysis"]["run"]["id"]
    assert (await call("POST", f"/entities/{entity_id}/runs/{next_run}/cancel")).status_code == 200
    assert (await call("DELETE", f"/entities/{entity_id}")).status_code == 204


async def test_only_the_owner_cancels_and_only_this_entitys_runs(upload, call, entity, bob, public_entity, db):
    entity_id = entity["id"]
    run_id = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    assert (await call("POST", f"/entities/{entity_id}/runs/{run_id}/cancel", person=bob)).status_code == 404
    other = (await call("POST", "/entities", json={"name": "Other"})).json()
    assert (await call("POST", f"/entities/{other['id']}/runs/{run_id}/cancel")).status_code == 404
    assert (await call("POST", f"/entities/{entity_id}/runs/999999999/cancel")).status_code == 404
    public_run = AnalysisRun(entity_id=public_entity.id, type=RunType.ANALYZE, status=RunStatus.QUEUED)
    db.add(public_run)
    await db.commit()
    refused = await call("POST", f"/entities/{public_entity.id}/runs/{public_run.id}/cancel")
    assert refused.status_code == 403                                  # readable, but not theirs
    assert (await db.get(AnalysisRun, run_id, populate_existing=True)).status == RunStatus.QUEUED


async def test_analyze_again_queues_a_run_for_the_reviews_left_waiting(upload, call, entity, db, alice):
    entity_id = entity["id"]
    path = f"/entities/{entity_id}/runs"
    run_id = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    reused = (await call("POST", path)).json()
    assert reused["run"]["id"] == run_id and reused["reused"]                # one is already waiting

    await call("POST", f"/entities/{entity_id}/runs/{run_id}/cancel")
    queued = await call("POST", path)
    assert queued.status_code == 200
    body = queued.json()
    assert body["run"]["status"] == "queued" and body["run"]["id"] != run_id and not body["reused"]
    assert (await db.get(AnalysisRun, body["run"]["id"])).requested_by == alice.id


async def test_analyze_again_refuses_a_run_that_would_do_nothing(upload, call, entity, db):
    entity_id = entity["id"]
    path = f"/entities/{entity_id}/runs"
    nothing = await call("POST", path)                                       # no reviews at all
    assert nothing.status_code == 409 and "nothing to analyze again" in nothing.json()["detail"]

    await upload(entity_id, csv_bytes(20))                                   # under MIN_SAMPLE_SIZE
    small = await call("POST", path)
    assert small.status_code == 409 and f"{MIN_SAMPLE_SIZE} reviews; it has 20" in small.json()["detail"]

    # A failed discover step within the hour: the worker would skip it, so no run is queued.
    run_id = (await upload(entity_id, csv_bytes(ENOUGH, start=100))).json()["analysis"]["run"]["id"]
    await db.execute(update(AnalysisRun).where(AnalysisRun.id == run_id).values(status=RunStatus.FAILED))
    db.add(RunStep(run_id=run_id, kind=StepKind.DISCOVER, status=StepStatus.FAILED,
                   completed_at=func.now(), error="discover failed"))
    await db.commit()
    cooling = await call("POST", path)
    assert cooling.status_code == 409
    assert "The discover step failed at" in cooling.json()["detail"] and "tried again after" in cooling.json()["detail"]
    assert await count(db, AnalysisRun, entity_id=entity_id, status=RunStatus.QUEUED) == 0

    # Once themes exist, it is the classify step's failure that counts, not discovery's.
    db.add(Theme(entity_id=entity_id, kind=ThemeKind.ESTABLISHED, name="Service", description="About service."))
    await db.commit()
    assert (await call("POST", path)).status_code == 200


async def test_an_upload_joining_an_automatic_retry_starts_it_now(upload, call, entity, db, alice):
    from datetime import UTC, datetime, timedelta
    entity_id = entity["id"]
    await upload(entity_id, csv_bytes(ENOUGH))
    waiting = await db.scalar(select(AnalysisRun).where(AnalysisRun.entity_id == entity_id))
    later = datetime.now(UTC) + timedelta(hours=1)
    waiting.retry_number, waiting.not_before, waiting.requested_by = 2, later, None
    await db.commit()

    again = (await call("POST", f"/entities/{entity_id}/runs")).json()         # Analyze again: says when
    assert again["reused"] and f"automatic retry is already queued for {later:%H:%M} UTC" in again["message"]

    joined = (await upload(entity_id, csv_bytes(5, start=4000))).json()["analysis"]
    assert joined["run"]["id"] == waiting.id and joined["reused"]
    assert joined["run"]["not_before"] is None and joined["run"]["retry_number"] == 0
    await db.refresh(waiting)
    assert waiting.requested_by == alice.id                                    # now this upload's run


async def test_analyze_again_is_for_the_owner_within_the_daily_limit(upload, call, entity, bob, public_entity, monkeypatch):
    entity_id = entity["id"]
    run_id = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    await call("POST", f"/entities/{entity_id}/runs/{run_id}/cancel")
    assert (await call("POST", f"/entities/{entity_id}/runs", person=bob)).status_code == 404
    assert (await call("POST", f"/entities/{public_entity.id}/runs")).status_code == 403
    monkeypatch.setattr(settings, "max_runs_per_user_per_day", 1)          # the cancelled run counts
    assert (await call("POST", f"/entities/{entity_id}/runs")).status_code == 429


async def test_a_run_of_another_entity_is_not_found(upload, call, entity, db):
    other = (await call("POST", "/entities", json={"name": "Other"})).json()
    run_id = (await upload(other["id"], csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    assert (await call("GET", f"/entities/{entity['id']}/runs/{run_id}")).status_code == 404


async def test_latest_run_ignores_runs_that_changed_nothing(upload, call, entity, db):
    entity_id = entity["id"]
    queued = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]

    async def script_run(run_type, kind, outcome) -> int:
        run = AnalysisRun(entity_id=entity_id, type=run_type, status=RunStatus.SUCCEEDED)
        db.add(run)
        await db.flush()
        db.add(RunStep(run_id=run.id, kind=kind, status=StepStatus.SUCCEEDED, outcome=outcome))
        await db.commit()
        return run.id

    async def latest_id() -> int:
        return (await call("GET", f"/entities/{entity_id}")).json()["latest_run"]["id"]

    await script_run(RunType.CLASSIFY, StepKind.CLASSIFY, "dry run")
    await script_run(RunType.DISCOVER, StepKind.DISCOVER, "report only")
    await script_run(RunType.CONSOLIDATE, StepKind.CONSOLIDATE, "proposed")
    await script_run(RunType.CONSOLIDATE, StepKind.CONSOLIDATE, "applied")
    assert await latest_id() == queued
    assert len((await call("GET", f"/entities/{entity_id}/runs")).json()) == 5   # the list still shows them
    saved = await script_run(RunType.CLASSIFY, StepKind.CLASSIFY, "saved")
    assert await latest_id() == saved


async def test_discarding_removes_only_an_uploads_unanalyzed_reviews(upload, call, entity, db):
    entity_id = entity["id"]
    first = (await upload(entity_id, csv_bytes(20))).json()["import"]            # under 125: waits
    assert first["rows_unanalyzed"] == 20 and first["rows_discarded"] == 0
    second = (await upload(entity_id, csv_bytes(10, start=500), name="second.csv")).json()["import"]

    # Tag 5 of the first upload's reviews: those are analyzed and stay.
    general = await db.scalar(select(Theme.id).where(Theme.entity_id == entity_id, Theme.kind == ThemeKind.GENERAL))
    run = AnalysisRun(entity_id=entity_id, type=RunType.CLASSIFY, status=RunStatus.SUCCEEDED)
    db.add(run)
    await db.flush()
    tagged = (await db.scalars(select(Review.id).where(Review.import_id == first["id"]).order_by(Review.id).limit(5))).all()
    await db.execute(insert(ReviewTheme), [{"review_id": review_id, "theme_id": general, "run_id": run.id} for review_id in tagged])
    await db.commit()
    listed = {row["id"]: row for row in (await call("GET", f"/entities/{entity_id}/imports")).json()}
    assert listed[first["id"]]["rows_unanalyzed"] == 15 and listed[second["id"]]["rows_unanalyzed"] == 10

    discarded = await call("DELETE", f"/entities/{entity_id}/imports/{first['id']}/unanalyzed")
    assert discarded.status_code == 200
    assert discarded.json()["rows_discarded"] == 15 and discarded.json()["rows_inserted"] == 20
    assert await count(db, Review, import_id=first["id"]) == 5                    # the tagged ones stay
    assert await count(db, ReviewTheme, run_id=run.id) == 5
    assert await count(db, Review, import_id=second["id"]) == 10                  # another upload's untouched
    again = await call("DELETE", f"/entities/{entity_id}/imports/{first['id']}/unanalyzed")
    assert again.status_code == 200 and again.json()["rows_discarded"] == 15      # nothing more to discard

    # The same file can be uploaded again: the discarded reviews no longer match its hashes.
    reuploaded = (await upload(entity_id, csv_bytes(20))).json()["import"]
    assert reuploaded["rows_inserted"] == 15 and reuploaded["rows_skipped"] == 5


async def test_discarding_waits_for_runs_and_uploads(upload, call, entity, db):
    entity_id = entity["id"]
    import_id = (await upload(entity_id, csv_bytes(ENOUGH))).json()["import"]["id"]
    path = f"/entities/{entity_id}/imports/{import_id}/unanalyzed"
    busy = await call("DELETE", path)                                             # a run is queued
    assert busy.status_code == 409 and "Cancel it" in busy.json()["detail"]
    assert await count(db, Review, import_id=import_id) == ENOUGH

    run_id = (await call("GET", f"/entities/{entity_id}")).json()["latest_run"]["id"]
    await call("POST", f"/entities/{entity_id}/runs/{run_id}/cancel")
    assert (await call("DELETE", path)).json()["rows_discarded"] == ENOUGH
    assert await count(db, Review, entity_id=entity_id) == 0

    await db.execute(update(Import).where(Import.id == import_id).values(status=ImportStatus.PROCESSING))
    await db.commit()
    assert (await call("DELETE", path)).status_code == 409                        # still being ingested


async def test_only_the_owner_discards_and_only_this_entitys_uploads(upload, call, entity, bob, public_entity, db):
    entity_id = entity["id"]
    import_id = (await upload(entity_id, csv_bytes(20))).json()["import"]["id"]
    assert (await call("DELETE", f"/entities/{entity_id}/imports/{import_id}/unanalyzed", person=bob)).status_code == 404
    other = (await call("POST", "/entities", json={"name": "Other"})).json()
    assert (await call("DELETE", f"/entities/{other['id']}/imports/{import_id}/unanalyzed")).status_code == 404
    assert (await call("DELETE", f"/entities/{public_entity.id}/imports/{import_id}/unanalyzed")).status_code == 403
    assert await count(db, Review, import_id=import_id) == 20


async def test_imports_list_newest_first_and_readable_for_public_entities(upload, call, entity, bob, public_entity):
    entity_id = entity["id"]
    await upload(entity_id, csv_bytes(5))
    await upload(entity_id, csv_bytes(5, start=5), name="second.csv")
    imports = (await call("GET", f"/entities/{entity_id}/imports")).json()
    assert [item["filename"] for item in imports] == ["second.csv", "reviews.csv"]
    assert (await call("GET", f"/entities/{entity_id}/imports", person=bob)).status_code == 404
    assert (await call("GET", f"/entities/{public_entity.id}/imports", person=bob)).status_code == 200


# --- delete ----------------------------------------------------------------------------------

async def test_delete_cascades_and_is_owner_only(upload, call, entity, db, bob, public_entity):
    entity_id = entity["id"]
    first = (await upload(entity_id, csv_bytes(ENOUGH))).json()["analysis"]["run"]["id"]
    db.add(RunStep(run_id=first, kind=StepKind.CLASSIFY, status=StepStatus.SUCCEEDED))
    await db.execute(update(AnalysisRun).where(AnalysisRun.id == first).values(status=RunStatus.SUCCEEDED))
    await db.commit()

    assert (await call("DELETE", f"/entities/{entity_id}", person=bob)).status_code == 404
    assert (await call("DELETE", f"/entities/{public_entity.id}")).status_code == 403
    response = await call("DELETE", f"/entities/{entity_id}")
    assert response.status_code == 204 and response.content == b""
    assert (await call("GET", f"/entities/{entity_id}")).status_code == 404
    for model in (Review, Import, Theme, AnalysisRun):
        assert await count(db, model, entity_id=entity_id) == 0, model
    assert await count(db, RunStep, run_id=first) == 0                      # steps go with their runs


async def test_entities_report_their_established_theme_count(call, seeded):
    # Service and Price are established; Parking, Valet and Rare are candidates; General is not counted.
    listed = (await call("GET", "/entities", params={"scope": "mine"})).json()
    assert [item["theme_count"] for item in listed if item["id"] == seeded.entity_id] == [2]
    assert (await call("GET", f"/entities/{seeded.entity_id}")).json()["theme_count"] == 2
    created = (await call("POST", "/entities", json={"name": "Fresh"})).json()
    assert created["theme_count"] == 0


async def test_the_frontend_origin_may_call_the_api(client):
    preflight = await client.options(
        "/entities",
        headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "authorization,content-type"},
    )
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "http://localhost:3000"
    other = await client.options(
        "/entities", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"}
    )
    assert "access-control-allow-origin" not in other.headers


async def test_ratings_on_different_scales_are_summarized_separately(upload, entity, call, db):
    entity_id = entity["id"]
    assert (await upload(entity_id, csv_bytes(10))).status_code == 201
    ten_point = json.dumps({"type": "numeric", "min": 1, "max": 10})
    assert (await upload(entity_id, csv_bytes(4, start=10), scale=ten_point)).status_code == 201
    unrated = json.dumps({"text": "review", "review_date": "when"})
    assert (await upload(entity_id, csv_bytes(3, start=20), mapping=unrated, scale=None)).status_code == 201

    before = (await call("GET", f"/entities/{entity_id}/ratings")).json()
    assert before["total_reviews"] == 0 and before["scales"] == []        # nothing analyzed yet
    await tag_every_review(db, entity_id)
    body = (await call("GET", f"/entities/{entity_id}/ratings")).json()
    assert body["total_reviews"] == 17 and body["rated_reviews"] == 14
    five, ten = body["scales"]                     # most ratings first
    assert five["scale"]["max"] == 5 and five["count"] == 10
    assert ten["scale"]["max"] == 10 and ten["count"] == 4 and len(ten["buckets"]) == 10


async def test_counts_and_ratings_leave_out_reviews_waiting_for_analysis(upload, entity, call, db):
    entity_id = entity["id"]
    await upload(entity_id, csv_bytes(10))
    await tag_every_review(db, entity_id)
    await upload(entity_id, csv_bytes(4, start=100), name="later.csv")        # waiting for analysis
    detail = (await call("GET", f"/entities/{entity_id}")).json()
    assert detail["review_count"] == 14 and detail["analyzed_count"] == 10
    listed = next(item for item in (await call("GET", "/entities?scope=mine")).json() if item["id"] == entity_id)
    assert listed["review_count"] == 14 and listed["analyzed_count"] == 10
    ratings = (await call("GET", f"/entities/{entity_id}/ratings")).json()
    assert ratings["total_reviews"] == 10 and ratings["scales"][0]["count"] == 10   # the 4 aren't in the bars


async def test_the_entity_list_reports_runs_and_the_newest_review(call, seeded):
    from tests.conftest import SEED_REVIEWS, seed_date

    entities = {entity["id"]: entity for entity in (await call("GET", "/entities", params={"scope": "mine"})).json()}
    listed = entities[seeded.entity_id]
    assert listed["latest_run_status"] == "succeeded"           # the seeded classify run
    assert listed["latest_review_at"][:10] == f"{seed_date(SEED_REVIEWS - 1):%Y-%m-%d}"
    # The seeded run never recorded when it finished, so there is no date to report.
    assert listed["last_analyzed_at"] is None
    fresh = (await call("POST", "/entities", json={"name": "Fresh"})).json()
    entities = {entity["id"]: entity for entity in (await call("GET", "/entities", params={"scope": "mine"})).json()}
    assert (entities[fresh["id"]]["latest_run_status"], entities[fresh["id"]]["latest_review_at"]) == (None, None)
