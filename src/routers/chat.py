"""The chat assistant's endpoints (chat.py does the answering).

Readable like the entity, so anyone signed in can ask about a public sample, but each conversation
belongs to the user who started it, and another user's conversation is a 404 like anything else
they can't see. Asking costs money, so the limits are checked before the answer starts and are
ordinary errors: 429 at the user's daily questions, 503 once the day's spend across all users has
reached the ceiling.

The answer streams as server-sent events:

- `conversation` {id}: first, so a new conversation's id is known straight away
- `tool` {name, label}: a tool has started (the label is for showing, such as "Comparing periods"),
  or, with the answer check on, a stage of it: "Writing the answer", "Checking the answer" and, when
  the check found problems, "Correcting the answer"; the checked answer then comes as `text`
- `text` {delta}: the next piece of the answer
- `discard` {}: the text sent so far was written before a tool call ("Let me look at..."), not the
  answer; clear it. Comes before that round's `tool` events, and the answer is the text after it.
- `done` {message_id, content, citations}: the answer is saved; `content` is the saved text, with
  citations of reviews the assistant wasn't shown removed, and `citations` the reviews it cites
- `error` {message, message_id}: the answer stopped; what was written so far is saved as failed

Questions are saved before the model is called, so they count even if the answer fails. An answer
is saved when it ends, also when the client goes away mid-answer (as interrupted). The tokens of a
request still running at that moment are not known, so an interrupted answer's cost is a lower bound.

Deleting a conversation hides it and removes its messages' text, citations, tool calls and feedback
comments, but keeps the rows with their times and cost, so deleting doesn't give questions or spend
back.
"""
import json
from datetime import UTC, date, datetime, timedelta

import anthropic
import anyio
from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from access import get_readable_entity
from auth import get_current_user
from chat import (
    AnswerFailed,
    AnswerRecord,
    TextDelta,
    TextDiscarded,
    ToolStarted,
    answer_question,
    build_context,
    describe_page,
    configured_client,
    keep_citations,
    load_history,
    short,
)
from config import settings
from database import get_db
from embeddings import Embedder, get_embedder
from models import ChatConversation, ChatMessage, ChatRole, ChatStatus, Entity, Review, User
from schemas import (
    ChatCitation,
    ChatConversationOut,
    ChatFeedbackIn,
    ChatFeedbackOut,
    ChatMessageOut,
    ChatQuestion,
)

router = APIRouter(prefix="/entities/{entity_id}/chat", tags=["chat"])

_client: anthropic.AsyncAnthropic | None = None


def get_chat_client() -> anthropic.AsyncAnthropic:
    """The Anthropic client for chat; tests replace it with a scripted one."""
    global _client
    if _client is None:
        _client = configured_client()
    return _client


def today() -> date:
    return datetime.now(UTC).date()


# --- limits -------------------------------------------------------------------------------------

async def questions_in_last_day(db: AsyncSession, user_id) -> tuple[int, datetime | None]:
    """The user's questions in the last 24 hours, on any entity, and when the oldest was asked."""
    count, oldest = (await db.execute(
        select(func.count(), func.min(ChatMessage.created_at))
        .join(ChatConversation, ChatConversation.id == ChatMessage.conversation_id)
        .where(
            ChatConversation.user_id == user_id,
            ChatMessage.role == ChatRole.USER,
            ChatMessage.created_at > func.now() - timedelta(days=1),
        )
    )).one()
    return count, oldest


async def spend_today(db: AsyncSession) -> float:
    """What every user's answers have cost since midnight UTC."""
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    total = await db.scalar(
        select(func.coalesce(func.sum(ChatMessage.cost_usd), 0)).where(
            ChatMessage.role == ChatRole.ASSISTANT, ChatMessage.created_at >= midnight
        )
    )
    return float(total)


async def check_limits(db: AsyncSession, user: User) -> None:
    count, oldest = await questions_in_last_day(db, user.id)
    if count >= settings.chat_questions_per_user_per_day:
        resets = (oldest + timedelta(days=1)) if oldest else None
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"You've asked {count} questions in the last 24 hours, the most allowed."
            + (f" You can ask again after {resets.isoformat(timespec='minutes')}." if resets else ""),
        )
    if await spend_today(db) >= settings.chat_daily_spend_ceiling_usd:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Chat has reached today's limit for everyone. Please try again tomorrow (UTC).",
        )


async def remove_conversations(db: AsyncSession, condition) -> None:
    """Hides the conversations matching `condition` and removes their messages' text, citations,
    tool calls and feedback comments. The rows stay, with their times and cost, because the limits
    are counted from them. Used when a conversation is deleted and when its entity is (the foreign
    key then sets `entity_id` to null instead of deleting the rows)."""
    conversation_ids = select(ChatConversation.id).where(condition)
    await db.execute(
        update(ChatMessage).where(ChatMessage.conversation_id.in_(conversation_ids)).values(
            content="", cited_review_ids=[], tool_calls=[], error=None, feedback_comment=None,
            draft=None, verification=None,
        )
    )
    await db.execute(
        update(ChatConversation)
        .where(condition, ChatConversation.deleted_at.is_(None))
        .values(deleted_at=func.now())
    )


# --- reading ------------------------------------------------------------------------------------

async def citations_for(db: AsyncSession, entity_id: int, review_ids: list[int]) -> dict[int, ChatCitation]:
    if not review_ids:
        return {}
    reviews = await db.scalars(select(Review).where(Review.entity_id == entity_id, Review.id.in_(review_ids)))
    return {
        review.id: ChatCitation(
            id=review.id, title=review.title, snippet=short(review.text, 300),
            rating=float(review.rating) if review.rating is not None else None, review_date=review.review_date,
        )
        for review in reviews
    }


async def get_conversation(db: AsyncSession, entity: Entity, user: User, conversation_id: int) -> ChatConversation:
    """The user's own conversation on this entity; 404 for anything else, and once it's deleted."""
    conversation = await db.get(ChatConversation, conversation_id)
    if (
        conversation is None or conversation.deleted_at is not None
        or conversation.entity_id != entity.id or conversation.user_id != user.id
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found.")
    return conversation


async def conversation_out(db: AsyncSession, conversation: ChatConversation) -> ChatConversationOut:
    messages = (await db.scalars(
        select(ChatMessage).where(ChatMessage.conversation_id == conversation.id)
        .order_by(ChatMessage.created_at, ChatMessage.id)
    )).all()
    cited = await citations_for(
        db, conversation.entity_id, sorted({review_id for message in messages for review_id in message.cited_review_ids})
    )
    return ChatConversationOut(
        id=conversation.id, entity_id=conversation.entity_id,
        created_at=conversation.created_at, updated_at=conversation.updated_at,
        messages=[
            ChatMessageOut(
                id=message.id, role=message.role, content=message.content, status=message.status,
                citations=[cited[review_id] for review_id in message.cited_review_ids if review_id in cited],
                feedback=message.feedback, feedback_comment=message.feedback_comment, created_at=message.created_at,
            )
            for message in messages
        ],
    )


@router.get("", response_model=ChatConversationOut | None)
async def read_latest_conversation(
    entity: Entity = Depends(get_readable_entity),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """The user's most recent conversation about the entity, or null when there is none."""
    conversation = await db.scalar(
        select(ChatConversation)
        .where(
            ChatConversation.entity_id == entity.id, ChatConversation.user_id == user.id,
            ChatConversation.deleted_at.is_(None),
        )
        .order_by(ChatConversation.updated_at.desc(), ChatConversation.id.desc())
        .limit(1)
    )
    return await conversation_out(db, conversation) if conversation else None


@router.get("/{conversation_id}", response_model=ChatConversationOut)
async def read_conversation(
    conversation_id: int,
    entity: Entity = Depends(get_readable_entity),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await conversation_out(db, await get_conversation(db, entity, user, conversation_id))


@router.delete("/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: int,
    entity: Entity = Depends(get_readable_entity),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Deletes the conversation: it is no longer shown, and its messages' text is removed. The rows
    stay, with their times and cost, so its questions and spend still count toward the limits."""
    conversation = await get_conversation(db, entity, user, conversation_id)
    await remove_conversations(db, ChatConversation.id == conversation.id)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/messages/{message_id}/feedback", response_model=ChatFeedbackOut)
async def rate_answer(
    message_id: int,
    feedback: ChatFeedbackIn,
    entity: Entity = Depends(get_readable_entity),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """A thumbs up or down on an answer, with an optional comment; a null rating clears both. Only
    the user who asked can rate, and only an answer that finished."""
    message = await db.get(ChatMessage, message_id)
    if message is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found.")
    try:
        await get_conversation(db, entity, user, message.conversation_id)
    except HTTPException:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found.") from None
    if message.role != ChatRole.ASSISTANT or message.status != ChatStatus.COMPLETE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Only a finished answer can be rated.")
    message.feedback = feedback.rating
    message.feedback_comment = feedback.comment if feedback.rating else None
    message.feedback_at = datetime.now(UTC) if feedback.rating else None
    await db.commit()
    return ChatFeedbackOut(message_id=message.id, feedback=message.feedback, feedback_comment=message.feedback_comment)


# --- asking -------------------------------------------------------------------------------------

def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


@router.post("")
async def ask(
    body: ChatQuestion,
    entity: Entity = Depends(get_readable_entity),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    embedder: Embedder | None = Depends(get_embedder),
    client: anthropic.AsyncAnthropic = Depends(get_chat_client),
):
    """Ask a question about the entity; the answer streams as server-sent events (see the module)."""
    await check_limits(db, user)
    if body.conversation_id is not None:
        conversation = await get_conversation(db, entity, user, body.conversation_id)
        history = await load_history(db, conversation.id)
    else:
        conversation = ChatConversation(entity_id=entity.id, user_id=user.id)
        db.add(conversation)
        await db.flush()
        history = []
    overview, context = await build_context(db, entity, embedder)
    on_screen = await describe_page(db, entity, body.page, context.rating_scale)
    db.add(ChatMessage(conversation_id=conversation.id, role=ChatRole.USER, content=body.question))
    conversation.updated_at = func.now()
    await db.commit()
    conversation_id = conversation.id
    allowed = {review_id for turn in history for review_id in turn.cited}

    async def save(record: AnswerRecord, answer_status: ChatStatus, error: str | None) -> ChatMessage:
        text, cited, dropped = keep_citations(record.text, allowed | context.shown)
        notes = list(record.notes)
        if dropped:
            notes.append(f"Removed citations of reviews it wasn't shown: {sorted(set(dropped))}.")
        message = ChatMessage(
            conversation_id=conversation_id, role=ChatRole.ASSISTANT, content=text, cited_review_ids=cited,
            status=answer_status, error=error, notes="\n".join(notes) or None, model=record.model,
            input_tokens=record.input_tokens, output_tokens=record.output_tokens,
            cache_write_tokens=record.cache_write_tokens, cache_read_tokens=record.cache_read_tokens,
            cost_usd=record.cost, tool_calls=record.tool_calls,
            draft=record.draft, verification=record.verification,
        )
        db.add(message)
        await db.commit()
        return message

    async def events():
        record = AnswerRecord(model=settings.chat_model)
        yield sse("conversation", {"id": conversation_id})
        failure: str | None = None  # shown to the user
        failure_detail: str | None = None  # saved with it, not shown
        try:
            async for event in answer_question(
                client, context, overview, history, body.question, record, today(), on_screen,
                check_model=settings.chat_verify_model if settings.chat_verify else None,
            ):
                if isinstance(event, TextDelta):
                    yield sse("text", {"delta": event.text})
                elif isinstance(event, ToolStarted):
                    yield sse("tool", {"name": event.name, "label": event.label})
                elif isinstance(event, TextDiscarded):
                    yield sse("discard", {})
        except AnswerFailed as error:
            failure = str(error)
        except anthropic.APIError as error:
            failure = "The assistant isn't available right now. Please try again in a minute."
            failure_detail = f"{type(error).__name__}: {error}"
        except BaseException:
            # The client went away (the task is cancelled) or something unexpected broke: save what
            # there is, shielded from the cancellation, then let it propagate.
            with anyio.CancelScope(shield=True):
                await db.rollback()
                await save(record, ChatStatus.INTERRUPTED, "The answer was cut off.")
            raise
        if failure is not None:
            message = await save(record, ChatStatus.FAILED, "\n".join(filter(None, [failure, failure_detail])))
            yield sse("error", {"message": failure, "message_id": message.id})
            return
        message = await save(record, ChatStatus.COMPLETE, None)
        cited = await citations_for(db, entity.id, list(message.cited_review_ids))
        yield sse("done", {
            "message_id": message.id,
            "content": message.content,
            "citations": [cited[review_id].model_dump(mode="json") for review_id in message.cited_review_ids if review_id in cited],
        })

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
