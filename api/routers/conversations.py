"""Channels and DMs you can read: list them, join and leave, read state, notification level, members."""

from typing import Literal

from chat.models import ConversationMember
from chat.services import channels as channel_service
from chat.services import messages as message_service
from chat.services.channels import get_channel, get_message, get_readable_conversation
from ninja import Field, Query, Router, Schema

from api.auth import ApiRequest
from api.conversations_out import ConversationOut, conversations_for, finish, load_conversation
from api.pagination import CursorParams, Page, paginate
from api.ratelimit import rate_limit
from api.schemas import MemberOut, errors
from workspaces.models import Member

router = Router(tags=["conversations"])


class ConversationFilters(CursorParams):
    kind: Literal["channel", "dm"] | None = None
    joined: bool = Field(False, description="Only conversations you're in.")
    archived: bool = Field(False, description="True: only archived channels. Otherwise archived channels are left out.")


class ReadIn(Schema):
    ts: str | None = Field(None, description="Read up to this top-level message. Omit to read everything up to now.")
    thread_ts: str | None = Field(None, description="Read a thread's replies and mentions instead (the parent's ts).")


class NotifyIn(Schema):
    level: Literal["all", "mentions", "mute"]


class MembersIn(Schema):
    members: list[int] = Field(min_length=1, max_length=100, description="Ids of active workspace members.")


class AddedOut(Schema):
    added: list[MemberOut] = Field(description="Who was newly added (people already in it are left out).")


@router.get("", response={200: Page[ConversationOut], **errors(400, 401, 429)}, summary="List conversations you can read")
@rate_limit("read")
async def list_conversations(request: ApiRequest, filters: Query[ConversationFilters]):
    qs = conversations_for(request.member)
    if filters.kind:
        qs = qs.filter(kind=filters.kind)
    if filters.joined:
        qs = qs.filter(my_membership__isnull=False)
    qs = qs.filter(archived_at__isnull=not filters.archived)
    page = await paginate(qs, filters)
    await finish(page["items"], request.member)
    return page


@router.get("/{conversation_id}", response={200: ConversationOut, **errors(401, 404, 429)}, summary="One conversation")
@rate_limit("read")
async def get_conversation(request: ApiRequest, conversation_id: str):
    return await load_conversation(request.member, conversation_id)


@router.post("/{conversation_id}/join", response={200: ConversationOut, **errors(401, 403, 404, 429)}, summary="Join a channel")
@rate_limit("write")
async def join(request: ApiRequest, conversation_id: str):
    """Idempotent. Private channels can only be joined by admins; for everyone else they don't exist until someone adds you."""
    channel = await get_readable_conversation(request.member, conversation_id)
    await channel_service.join_channel(actor=request.member, channel=channel, origin=request.origin)
    return await load_conversation(request.member, conversation_id)


@router.post("/{conversation_id}/leave", response={200: ConversationOut, **errors(401, 403, 404, 429)}, summary="Leave a channel")
@rate_limit("write")
async def leave(request: ApiRequest, conversation_id: str):
    """Idempotent. Not #general, and not as the last member of a private channel."""
    channel = await get_readable_conversation(request.member, conversation_id)
    await channel_service.leave_channel(actor=request.member, channel=channel, origin=request.origin)
    return await load_conversation(request.member, conversation_id)


@router.post("/{conversation_id}/read", response={200: ConversationOut, **errors(400, 401, 404, 429)}, summary="Mark a conversation (or a thread) read")
@rate_limit("write")
async def read(request: ApiRequest, conversation_id: str, payload: ReadIn | None = None):
    conversation = await get_readable_conversation(request.member, conversation_id)
    payload = payload or ReadIn()
    if payload.thread_ts:
        parent = await get_message(conversation, payload.thread_ts, top_level_only=True)
        await message_service.mark_read(request.member, conversation, thread=parent)
    elif payload.ts:
        message = await get_message(conversation, payload.ts, top_level_only=True)
        await message_service.mark_read_until(request.member, conversation, message)
    else:
        await message_service.mark_read(request.member, conversation)
    return await load_conversation(request.member, conversation_id)


@router.patch("/{conversation_id}/notify", response={200: ConversationOut, **errors(400, 401, 403, 404, 429)}, summary="Set your notification level for a channel")
@rate_limit("write")
async def notify(request: ApiRequest, conversation_id: str, payload: NotifyIn):
    conversation = await get_readable_conversation(request.member, conversation_id)
    await channel_service.set_notify(member=request.member, conversation=conversation, level=payload.level)
    return await load_conversation(request.member, conversation_id)


@router.get("/{conversation_id}/members", response={200: Page[MemberOut], **errors(400, 401, 404, 429)}, summary="Who is in a conversation")
@rate_limit("read")
async def list_members(request: ApiRequest, conversation_id: str, filters: Query[CursorParams]):
    conversation = await get_readable_conversation(request.member, conversation_id)
    qs = Member.objects.filter(
        pk__in=ConversationMember.objects.filter(conversation=conversation).values("member"), deactivated_at=None
    )
    return await paginate(qs, filters)


@router.post("/{conversation_id}/members", response={200: AddedOut, **errors(400, 401, 403, 404, 429)}, summary="Add people to a channel")
@rate_limit("write")
async def add_members(request: ApiRequest, conversation_id: str, payload: MembersIn):
    """Only the channel's own members can add people, and not while it's archived."""
    channel = await get_channel(request.member, conversation_id)
    added = await channel_service.add_members(actor=request.member, channel=channel, member_ids=payload.members, origin=request.origin)
    return {"added": added}


@router.delete("/{conversation_id}/members/{member_id}", response={204: None, **errors(400, 401, 403, 404, 429)}, summary="Remove someone from a channel")
@rate_limit("write")
async def remove_member(request: ApiRequest, conversation_id: str, member_id: int):
    """The channel's creator and admins. To remove yourself, leave. Idempotent."""
    channel = await get_channel(request.member, conversation_id)
    await channel_service.remove_member(actor=request.member, channel=channel, member_id=member_id, origin=request.origin)
    return 204, None
