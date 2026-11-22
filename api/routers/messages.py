"""Message history, sending, editing and deleting, and threads."""

from chat.models import Embed, Message
from chat.services import messages as message_service
from chat.services.channels import get_message, get_readable_conversation
from chat.services.errors import Invalid, NotFound
from ninja import Field, Query, Router, Schema

from api.auth import ApiRequest
from api.messages_out import MessageOut, base_url, serialize_message, serialize_messages
from api.pagination import CursorParams, Page, paginate
from api.ratelimit import rate_limit
from api.schemas import errors

router = Router(tags=["messages"])

HISTORY_LIMIT = 200


class HistoryParams(Schema):
    before: str | None = Field(None, description="Messages older than this ts.")
    after: str | None = Field(None, description="Messages newer than this ts.")
    around: str | None = Field(None, description="This message, with older ones before it and newer ones after.")
    limit: int = Field(50, ge=1, le=HISTORY_LIMIT)


class HistoryOut(Schema):
    items: list[MessageOut] = Field(description="Top-level messages, oldest first. Replies are under `…/replies`.")
    has_more_before: bool = Field(description="There are older messages: pass the first `ts` as `before`.")
    has_more_after: bool = Field(description="There are newer messages: pass the last `ts` as `after`.")


class MessageIn(Schema):
    body: str = Field("", description="Markdown, up to 8000 characters. Optional when `files` is given.")
    thread_ts: str | None = Field(None, description="Reply in this top-level message's thread.")
    files: list[int] = Field([], max_length=10, description="Ids of your unsent uploads in this conversation (POST /files).")
    client_msg_id: str = Field("", max_length=64, description="Your own id for this message: retrying with the same one returns the original instead of posting twice.")


class MessagePatch(Schema):
    body: str


class DeletedOut(Schema):
    ts: str
    deleted: bool = True
    left_placeholder: bool = Field(description="A message with replies stays as an empty placeholder so the thread survives.")


def top_level(conversation):
    return Message.objects.filter(conversation=conversation, parent=None).select_related("author", "parent")


async def history(conversation, params: HistoryParams) -> dict:
    """A window of top-level messages, oldest first, by message id (ts order)."""
    limit = params.limit
    modes = [p for p in (params.before, params.after, params.around) if p]
    if len(modes) > 1:
        raise Invalid("Use only one of before, after and around.", code="bad_window")
    qs = top_level(conversation)
    if params.around:
        pivot = await get_message(conversation, params.around, top_level_only=True)
        older = [m async for m in qs.filter(id__lt=pivot.pk).order_by("-id")[: limit // 2 + 1]]
        newer = [m async for m in qs.filter(id__gt=pivot.pk).order_by("id")[: limit - limit // 2]]
        more_before, more_after = len(older) > limit // 2, len(newer) > limit - 1 - limit // 2
        rows = older[: limit // 2][::-1] + [pivot] + newer[: limit - 1 - limit // 2]
    elif params.after:
        pivot = await get_message(conversation, params.after, top_level_only=True)
        rows = [m async for m in qs.filter(id__gt=pivot.pk).order_by("id")[: limit + 1]]
        more_after, more_before = len(rows) > limit, True
        rows = rows[:limit]
    else:
        if params.before:
            pivot = await get_message(conversation, params.before, top_level_only=True)
            qs = qs.filter(id__lt=pivot.pk)
        rows = [m async for m in qs.order_by("-id")[: limit + 1]]
        more_before, more_after = len(rows) > limit, bool(params.before)
        rows = rows[:limit][::-1]
    for m in rows:
        m.conversation = conversation
    return {"rows": rows, "has_more_before": more_before, "has_more_after": more_after}


@router.get("/{conversation_id}/messages", response={200: HistoryOut, **errors(400, 401, 404, 429)}, summary="Message history")
@rate_limit("read")
async def list_messages(request: ApiRequest, conversation_id: str, params: Query[HistoryParams]):
    """Without parameters, the newest messages. Page back with `before`, forward with `after`, or jump with `around`."""
    conversation = await get_readable_conversation(request.member, conversation_id)
    window = await history(conversation, params)
    return {
        "items": await serialize_messages(window["rows"], request.member, base_url(request)),
        "has_more_before": window["has_more_before"],
        "has_more_after": window["has_more_after"],
    }


@router.post("/{conversation_id}/messages", response={201: MessageOut, **errors(400, 401, 403, 404, 429)}, summary="Post a message or a thread reply")
@rate_limit("write")
async def send_message(request: ApiRequest, conversation_id: str, payload: MessageIn):
    conversation = await get_readable_conversation(request.member, conversation_id)
    parent = await get_message(conversation, payload.thread_ts) if payload.thread_ts else None
    message = await message_service.send_message(
        actor=request.member,
        conversation=conversation,
        body=payload.body,
        parent=parent,
        upload_ids=payload.files,
        origin=request.origin,
        client_msg_id=payload.client_msg_id,
    )
    return 201, await serialize_message(message, request.member, base_url(request))


@router.get("/{conversation_id}/messages/{message_ts}", response={200: MessageOut, **errors(401, 404, 429)}, summary="One message")
@rate_limit("read")
async def get_one(request: ApiRequest, conversation_id: str, message_ts: str):
    conversation = await get_readable_conversation(request.member, conversation_id)
    message = await get_message(conversation, message_ts)
    return await serialize_message(message, request.member, base_url(request))


@router.patch("/{conversation_id}/messages/{message_ts}", response={200: MessageOut, **errors(400, 401, 403, 404, 429)}, summary="Edit your message")
@rate_limit("write")
async def edit(request: ApiRequest, conversation_id: str, message_ts: str, payload: MessagePatch):
    conversation = await get_readable_conversation(request.member, conversation_id)
    message = await get_message(conversation, message_ts)
    await message_service.edit_message(actor=request.member, message=message, body=payload.body, origin=request.origin)
    return await serialize_message(message, request.member, base_url(request))


@router.delete("/{conversation_id}/messages/{message_ts}", response={200: DeletedOut, **errors(401, 403, 404, 429)}, summary="Delete a message")
@rate_limit("write")
async def delete(request: ApiRequest, conversation_id: str, message_ts: str):
    """Your own message, or any message for admins."""
    conversation = await get_readable_conversation(request.member, conversation_id)
    message = await get_message(conversation, message_ts)
    placeholder = await message_service.delete_message(actor=request.member, message=message, origin=request.origin)
    return {"ts": message_ts, "left_placeholder": placeholder}


@router.get("/{conversation_id}/messages/{message_ts}/replies", response={200: Page[MessageOut], **errors(400, 401, 404, 429)}, summary="A thread's replies")
@rate_limit("read")
async def replies(request: ApiRequest, conversation_id: str, message_ts: str, filters: Query[CursorParams]):
    """Oldest first. `message_ts` is the top-level message."""
    conversation = await get_readable_conversation(request.member, conversation_id)
    parent = await get_message(conversation, message_ts, top_level_only=True)
    page = await paginate(Message.objects.filter(parent=parent).select_related("author", "parent"), filters)
    for m in page["items"]:
        m.conversation = conversation
    page["items"] = await serialize_messages(page["items"], request.member, base_url(request))
    return page


@router.delete("/{conversation_id}/messages/{message_ts}/embeds/{embed_id}", response={200: MessageOut, **errors(401, 403, 404, 429)}, summary="Remove a link preview from your message")
@rate_limit("write")
async def remove_embed(request: ApiRequest, conversation_id: str, message_ts: str, embed_id: int):
    conversation = await get_readable_conversation(request.member, conversation_id)
    message = await get_message(conversation, message_ts)
    embed = await Embed.objects.filter(pk=embed_id, message=message).afirst()
    if embed is None:
        raise NotFound("No such preview.")
    embed.message = message
    message = await message_service.remove_embed(actor=request.member, embed=embed, origin=request.origin)
    return await serialize_message(message, request.member, base_url(request))
