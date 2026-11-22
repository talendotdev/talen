"""Creating and managing channels. Joining, leaving and members are under /conversations."""

from chat.services import channels as channel_service
from chat.services.channels import get_channel
from ninja import Field, Router, Schema

from api.auth import ApiRequest
from api.conversations_out import ConversationOut, load_conversation
from api.ratelimit import rate_limit
from api.schemas import errors

router = Router(tags=["channels"])


class ChannelIn(Schema):
    name: str = Field(description="Lowercase, no spaces: other characters are normalised the way the web form does.")
    topic: str = ""
    description: str = ""
    is_private: bool = False
    members: list[int] = Field([], description="Other active members to add. You're always in it.")


class ChannelPatch(Schema):
    """Send only what changes."""

    name: str | None = None
    topic: str | None = None
    description: str | None = None


class PrivacyIn(Schema):
    private: bool = Field(description="False makes the whole history visible to the workspace. True needs you to be in the channel.")


@router.post("", response={201: ConversationOut, **errors(400, 401, 403, 409, 429)}, summary="Create a channel")
@rate_limit("write")
async def create_channel(request: ApiRequest, payload: ChannelIn):
    channel = await channel_service.new_channel(
        actor=request.member,
        name=payload.name,
        topic=payload.topic,
        description=payload.description,
        is_private=payload.is_private,
        member_ids=payload.members,
        origin=request.origin,
    )
    return 201, await load_conversation(request.member, channel.public_id)


@router.patch("/{channel_id}", response={200: ConversationOut, **errors(400, 401, 403, 404, 409, 429)}, summary="Edit a channel")
@rate_limit("write")
async def patch_channel(request: ApiRequest, channel_id: str, payload: ChannelPatch):
    """Its creator and admins. #general keeps its name."""
    channel = await get_channel(request.member, channel_id)
    await channel_service.update_channel(actor=request.member, channel=channel, origin=request.origin, **payload.model_dump(exclude_unset=True))
    return await load_conversation(request.member, channel_id)


@router.post("/{channel_id}/privacy", response={200: ConversationOut, **errors(401, 403, 404, 429)}, summary="Make a channel private or public")
@rate_limit("write")
async def privacy(request: ApiRequest, channel_id: str, payload: PrivacyIn):
    channel = await get_channel(request.member, channel_id)
    await channel_service.set_privacy(actor=request.member, channel=channel, private=payload.private, origin=request.origin)
    return await load_conversation(request.member, channel_id)


@router.post("/{channel_id}/archive", response={200: ConversationOut, **errors(401, 403, 404, 429)}, summary="Archive a channel")
@rate_limit("write")
async def archive(request: ApiRequest, channel_id: str):
    """Read-only from then on. Idempotent."""
    channel = await get_channel(request.member, channel_id)
    await channel_service.set_archived(actor=request.member, channel=channel, archived=True, origin=request.origin)
    return await load_conversation(request.member, channel_id)


@router.post("/{channel_id}/unarchive", response={200: ConversationOut, **errors(401, 403, 404, 429)}, summary="Unarchive a channel")
@rate_limit("write")
async def unarchive(request: ApiRequest, channel_id: str):
    channel = await get_channel(request.member, channel_id)
    await channel_service.set_archived(actor=request.member, channel=channel, archived=False, origin=request.origin)
    return await load_conversation(request.member, channel_id)


@router.delete("/{channel_id}", response={204: None, **errors(401, 403, 404, 429)}, summary="Delete a channel and all its messages")
@rate_limit("write")
async def delete_channel(request: ApiRequest, channel_id: str):
    """Irreversible. Its creator and admins."""
    channel = await get_channel(request.member, channel_id)
    await channel_service.delete_channel(actor=request.member, channel=channel, origin=request.origin)
    return 204, None
