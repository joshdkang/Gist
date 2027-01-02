"""Upload a CSV of reviews for an entity, list the entity's past uploads, and discard an upload's
reviews that were never analyzed."""
import csv
import io

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from access import get_owned_entity, get_readable_entity
from auth import get_current_user
from config import settings
from database import get_db
from ingestion import ColumnMapping, RatingScale, ingest_csv
from models import AnalysisRun, Entity, Import, ImportStatus, Review, User
from queueing import (
    ACTIVE_STATUSES,
    count_runs_today,
    count_unclassified_reviews,
    has_active_run,
    is_unclassified,
    queue_analysis,
)
from schemas import AnalysisQueued, ImportOut, RunOut, UploadResult

router = APIRouter(prefix="/entities/{entity_id}/imports", tags=["imports"])

rating_scale_adapter = TypeAdapter(RatingScale)


async def check_waiting_room(db: AsyncSession, entity_id: int, row_count: int) -> None:
    """Refuse an upload that would leave more than `max_reviews_waiting` reviews waiting for analysis.

    Uploads made while a run is queued join that run, and the worker classifies every review that
    has no tags, so this is what bounds the cost of one run. The row count is an upper bound
    (duplicates are only found while inserting), so a file of mostly duplicates may be refused when
    it would have fitted. Two uploads at the same moment can both pass: ingestion commits batch by
    batch, so no lock can be held across it; at most one file's rows over, as with the daily limit.
    """
    limit = settings.max_reviews_waiting
    waiting = await count_unclassified_reviews(db, entity_id)
    if waiting + row_count <= limit:
        return
    if waiting == 0:
        detail = f"The file has {row_count:,} rows; an entity can have at most {limit:,} reviews waiting for analysis."
    else:
        room = max(limit - waiting, 0)
        if await has_active_run(db, entity_id):
            why = f"{waiting:,} reviews are still waiting for the analysis under way"
            then = "Upload the file when it finishes"
        else:
            # Left by an analysis that failed or was cancelled. The entity's page lists them, with
            # Analyze again and a Discard for each upload (UnanalyzedPanel).
            why = f"{waiting:,} reviews from earlier uploads have not been analyzed yet"
            then = "On the entity's page, analyze them again or discard them, then upload the file"
        detail = (
            f"{why}, and an entity can have at most {limit:,} waiting. The file has {row_count:,} rows. "
            + (f"{then}, or upload at most {room:,} rows now." if room else f"{then}.")
        )
    raise HTTPException(status.HTTP_409_CONFLICT, detail)


def parse_json_field(field_name: str, parse, raw: str):
    try:
        return parse(raw)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in problem['loc']) or field_name}: {problem['msg']}"
            for problem in error.errors()
        )
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Invalid {field_name}: {problems}")


@router.post("", response_model=UploadResult, response_model_by_alias=True, status_code=status.HTTP_201_CREATED)
async def upload(
    file: UploadFile = File(...),
    mapping: str = Form(..., description="JSON: which column feeds each review field. Only `text` is required."),
    rating_scale: str | None = Form(None, description="JSON scale for the rating column. Required with `mapping.rating`."),
    entity: Entity = Depends(get_owned_entity),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if await count_runs_today(db, user.id) >= settings.max_runs_per_user_per_day:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"You have used your {settings.max_runs_per_user_per_day} analysis runs for the last 24 hours.",
        )

    column_mapping = parse_json_field("mapping", ColumnMapping.model_validate_json, mapping)
    scale = (
        parse_json_field("rating_scale", rating_scale_adapter.validate_json, rating_scale)
        if rating_scale
        else None
    )
    if column_mapping.rating and scale is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "mapping.rating is set, so rating_scale is required."
        )

    content = await file.read(settings.max_upload_bytes + 1)
    if len(content) > settings.max_upload_bytes:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"The file is over the {settings.max_upload_bytes // (1024 * 1024)} MB limit.",
        )
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            # Excel's "CSV (Comma delimited)" is usually Windows-1252. Guessing an encoding would
            # mangle some text without a word, so say how to save the file instead.
            'The file must be UTF-8 text. In Excel, use "Save As" and choose "CSV UTF-8 (Comma delimited)".',
        )

    # Count the rows first so a file over the limit is refused before anything is inserted.
    try:
        row_count = sum(1 for _ in csv.DictReader(io.StringIO(text)))
    except csv.Error as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"The file is not valid CSV: {error}")
    if row_count > settings.max_upload_rows:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            f"The file has {row_count} rows; the limit is {settings.max_upload_rows} per upload.",
        )
    await check_waiting_room(db, entity.id, row_count)

    try:
        import_row = await ingest_csv(
            db, entity.id, io.StringIO(text), column_mapping, scale, filename=file.filename
        )
    except ValueError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(error))

    outcome = await queue_analysis(db, entity, user.id, import_row.rows_inserted)
    return UploadResult(
        import_=ImportOut.model_validate(import_row).model_copy(update={"rows_unanalyzed": import_row.rows_inserted}),
        analysis=AnalysisQueued(
            run=RunOut.model_validate(outcome.run) if outcome.run else None,
            reused=outcome.reused,
            message=outcome.message,
        ),
    )


@router.get("", response_model=list[ImportOut])
async def list_imports(entity: Entity = Depends(get_readable_entity), db: AsyncSession = Depends(get_db)):
    """The entity's uploads, newest first, each with how many of its reviews are still unanalyzed."""
    imports = (
        await db.scalars(select(Import).where(Import.entity_id == entity.id).order_by(Import.id.desc()))
    ).all()
    unanalyzed = dict(
        (
            await db.execute(
                select(Review.import_id, func.count())
                .where(Review.entity_id == entity.id, is_unclassified())
                .group_by(Review.import_id)
            )
        ).all()
    )
    return [
        ImportOut.model_validate(row).model_copy(update={"rows_unanalyzed": unanalyzed.get(row.id, 0)})
        for row in imports
    ]


@router.delete("/{import_id}/unanalyzed", response_model=ImportOut)
async def discard_unanalyzed(
    import_id: int,
    entity: Entity = Depends(get_owned_entity),
    db: AsyncSession = Depends(get_db),
):
    """Delete an upload's reviews that have no tags, for the owner, and count them on the import.

    The way out when reviews a failed or cancelled run left are not worth analyzing, or keep
    failing, since they count toward the cap on reviews waiting. Only unanalyzed reviews: they have
    no tags, items or item extractions, and their embeddings go with them (cascade), so no count of
    the results changes. Discarding analyzed reviews too would remove tags and items, and could leave
    themes under the promotion threshold with nothing to demote them. The same file can be uploaded
    again later: the discarded reviews no longer match its hashes.

    Refused (409) while a run is queued or running, so it can't delete reviews a worker is
    classifying, and while the upload itself is still being ingested. The no-run check is part of the
    DELETE statement, so it is evaluated where the rows are deleted; a run queued by an upload at the
    same moment is claimed only after this commits, and then finds the reviews gone. Deleting again is
    harmless: it discards nothing more.
    """
    import_row = await db.get(Import, import_id)
    if import_row is None or import_row.entity_id != entity.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Upload not found.")
    if import_row.status == ImportStatus.PROCESSING:
        raise HTTPException(status.HTTP_409_CONFLICT, "This upload is still being processed.")
    no_active_run = ~exists().where(
        AnalysisRun.entity_id == entity.id, AnalysisRun.status.in_(ACTIVE_STATUSES)
    )
    deleted = (
        await db.execute(
            delete(Review)
            .where(Review.import_id == import_row.id, is_unclassified(), no_active_run)
            .returning(Review.id)
        )
    ).all()
    if not deleted and await has_active_run(db, entity.id):
        await db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "An analysis is queued or running. Cancel it if it is queued, or wait for it to finish.",
        )
    await db.execute(
        update(Import)
        .where(Import.id == import_row.id)
        .values(rows_discarded=Import.rows_discarded + len(deleted))
    )
    await db.commit()
    await db.refresh(import_row)
    return ImportOut.model_validate(import_row)
