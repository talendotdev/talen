"""Emoji reactions on messages. Add and remove are idempotent."""

from chat.emoji import is_emoji, shortcodes
from chat.models import Reaction
from chat.services import messages as message_service
from chat.services.channels import get_message, get_readable_conversation
from chat.services.errors import Invalid
from ninja import Field, Router, Schema

from api.auth import ApiRequest
from api.ratelimit import rate_limit
from api.schemas import errors

router = Router(tags=["reactions"])


class ReactionDetail(Schema):
    emoji: str
    count: int
    members: list[int] = Field(description="Member ids, in the order they reacted.")
    names: list[str] = Field(description="Their display names, in the same order.")


class ReactionChange(Schema):
    emoji: str
    changed: bool = Field(description="False when nothing changed: already reacted (PUT), or hadn't reacted (DELETE).")
    reactions: list[ReactionDetail]


def resolve_emoji(value: str) -> str:
    """The emoji character for a character, `:shortcode:` or bare shortcode. Invalid (`unknown_emoji`) otherwise."""
    value = value.strip()
    if is_emoji(value):
        return value
    emoji = shortcodes().get(value.strip(":"))
    if emoji and is_emoji(emoji):
        return emoji
    raise Invalid("That isn't an emoji Tether knows. Use the character or a :shortcode:.", code="unknown_emoji")


async def reaction_details(message) -> list[dict]:
    groups: dict[str, dict] = {}
    async for r in Reaction.objects.filter(message=message).select_related("member").order_by("id"):
        group = groups.setdefault(r.emoji, {"emoji": r.emoji, "count": 0, "members": [], "names": []})
        group["count"] += 1
        group["members"].append(r.member_id)
        group["names"].append(r.member.display_name)
    return list(groups.values())


async def target(request: ApiRequest, conversation_id: str, message_ts: str):
    conversation = await get_readable_conversation(request.member, conversation_id)
    return await get_message(conversation, message_ts)


@router.get("/{conversation_id}/messages/{message_ts}/reactions", response={200: list[ReactionDetail], **errors(401, 404, 429)}, summary="Who reacted with what")
@rate_limit("read")
async def list_reactions(request: ApiRequest, conversation_id: str, message_ts: str):
    return await reaction_details(await target(request, conversation_id, message_ts))


@router.put("/{conversation_id}/messages/{message_ts}/reactions/{emoji}", response={200: ReactionChange, **errors(400, 401, 403, 404, 429)}, summary="React to a message")
@rate_limit("write")
async def add_reaction(request: ApiRequest, conversation_id: str, message_ts: str, emoji: str):
    """`emoji` is the character or a `:shortcode:` (URL-encoded). You must be in the channel."""
    message = await target(request, conversation_id, message_ts)
    emoji = resolve_emoji(emoji)
    changed = await message_service.add_reaction(actor=request.member, message=message, emoji=emoji, origin=request.origin)
    return {"emoji": emoji, "changed": changed, "reactions": await reaction_details(message)}


@router.delete("/{conversation_id}/messages/{message_ts}/reactions/{emoji}", response={200: ReactionChange, **errors(400, 401, 403, 404, 429)}, summary="Take back your reaction")
@rate_limit("write")
async def remove_reaction(request: ApiRequest, conversation_id: str, message_ts: str, emoji: str):
    message = await target(request, conversation_id, message_ts)
    emoji = resolve_emoji(emoji)
    changed = await message_service.remove_reaction(actor=request.member, message=message, emoji=emoji, origin=request.origin)
    return {"emoji": emoji, "changed": changed, "reactions": await reaction_details(message)}
