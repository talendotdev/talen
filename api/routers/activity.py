"""Your Activity: mentions of you, replies in threads you're in, and reactions to your messages."""

from typing import Literal

from chat.access import can_read
from chat.models import Activity
from chat.services import messages as message_service
from chat.services.errors import NotFound
from ninja import Field, Query, Router, Schema

from api.auth import ApiRequest
from api.conversations_out import visible_to
from api.messages_out import MessageOut, base_url, serialize_messages
from api.pagination import CursorParams, Page, paginate
from api.ratelimit import rate_limit
from api.schemas import MemberOut, errors

router = Router(tags=["activity"])


class ActivityFilters(CursorParams):
    unread: bool = False
    kind: Literal["mention", "reply", "reaction"] | None = None


class ActivityOut(Schema):
    id: int
    kind: str
    detail: str = Field(description="Mentions: 'channel' or 'here' for @channel and @here. Reactions: the emoji.")
    actor: MemberOut
    conversation: str
    read: bool
    created_at: str
    message: MessageOut


class ReadAllOut(Schema):
    marked: int


async def activity_out(items: list[Activity], request: ApiRequest) -> list[dict]:
    for a in items:
        a.message.conversation = a.conversation
    messages = await serialize_messages([a.message for a in items], request.member, base_url(request))
    return [
        {
            "id": a.pk,
            "kind": a.kind,
            "detail": a.detail,
            "actor": a.actor,
            "conversation": a.conversation.public_id,
            "read": a.read_at is not None,
            "created_at": a.created_at.isoformat(),
            "message": m,
        }
        for a, m in zip(items, messages, strict=True)
    ]


@router.get("", response={200: Page[ActivityOut], **errors(400, 401, 429)}, summary="Your activity, newest first")
@rate_limit("read")
async def list_activity(request: ApiRequest, filters: Query[ActivityFilters]):
    """Activity in conversations you can no longer read (a private channel you were removed from) is left out."""
    qs = Activity.objects.filter(visible_to(request.member, "conversation__"), recipient=request.member).select_related(
        "actor", "message__parent", "conversation__workspace"
    )
    if filters.unread:
        qs = qs.filter(read_at=None)
    if filters.kind:
        qs = qs.filter(kind=filters.kind)
    page = await paginate(qs, filters, order_by="-pk")
    page["items"] = await activity_out(page["items"], request)
    return page


@router.post("/read", response={200: ReadAllOut, **errors(401, 429)}, summary="Mark all your activity read")
@rate_limit("write")
async def read_all(request: ApiRequest):
    return {"marked": await message_service.mark_all_activity_read(request.member)}


@router.post("/{activity_id}/read", response={200: ActivityOut, **errors(401, 404, 429)}, summary="Mark one activity item read")
@rate_limit("write")
async def read_one(request: ApiRequest, activity_id: int):
    activity = await message_service.mark_activity_read(request.member, activity_id)
    if not await can_read(request.member, activity.conversation):
        raise NotFound("No such activity.")  # Say nothing about a conversation you've lost access to.
    activity = await Activity.objects.select_related("actor", "message__parent", "conversation__workspace").aget(pk=activity.pk)
    return (await activity_out([activity], request))[0]
