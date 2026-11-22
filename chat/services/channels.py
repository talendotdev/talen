"""
Conversations as a member manages them: look one up, create and edit channels, join and leave,
add and remove people, set notification levels, open DMs.

Like chat.services.messages, these take the acting `Member`, raise
`chat.services.errors.ServiceError`s and announce changes through `chat.events.emit`. Reading
a conversation goes through `get_readable_conversation`, so a private channel or someone
else's DM is `NotFound` (404), never `Forbidden`: its existence doesn't leak.

The sync, atomic helpers in `chat.services` (create_channel, get_or_create_dm) do the multi-row
writes; the functions here add the permission checks, validation and events around them.
"""

from asgiref.sync import sync_to_async
from django import forms
from django.db import IntegrityError, transaction
from django.utils import timezone

from chat.access import can_read, is_participant
from chat.events import emit
from chat.forms import normalize_channel_name
from chat.models import GENERAL_CHANNEL, Conversation, ConversationMember, Message
from chat.services import create_channel, get_or_create_dm
from chat.services.errors import Conflict, Forbidden, Invalid, NotFound
from chat.services.messages import ensure_can_write
from workspaces.models import Member
from workspaces.permissions import Action, can

# Longest values the channel forms accept (chat.forms).
FIELD_LIMITS = {"name": 80, "topic": 250, "description": 500}


# Loading -------------------------------------------------------------------------------------


async def attach_partners(conversations: list[Conversation], member: Member) -> None:
    """Set `partner` (the other Member) on each DM, in one query."""
    dms = [c for c in conversations if not c.is_channel]
    ids = {c.dm_partner_id(member) for c in dms}
    partners = {m.pk: m async for m in Member.objects.filter(pk__in=ids)} if ids else {}
    for c in dms:
        c.partner = partners.get(c.dm_partner_id(member))


async def get_readable_conversation(member: Member, public_id: str) -> Conversation:
    """
    A conversation in the member's workspace that they may read, with `is_member` and (for DMs)
    `partner` set. NotFound if it doesn't exist or they can't read it.
    """
    conversation = (
        await Conversation.objects.select_related("workspace", "created_by")
        .filter(workspace_id=member.workspace_id, public_id=public_id)
        .afirst()
    )
    if conversation is None:
        raise NotFound("No such conversation.")
    conversation.is_member = await is_participant(member, conversation)
    if not await can_read(member, conversation, is_member=conversation.is_member):
        raise NotFound("No such conversation.")
    await attach_partners([conversation], member)
    return conversation


async def get_channel(member: Member, public_id: str) -> Conversation:
    """Like `get_readable_conversation`, but DMs are NotFound too."""
    channel = await get_readable_conversation(member, public_id)
    if not channel.is_channel:
        raise NotFound("No such channel.")
    return channel


async def get_message(conversation: Conversation, ts: str, *, top_level_only: bool = False) -> Message:
    """A message of the conversation by its ts (chat.ids), with its author and parent loaded."""
    qs = conversation.messages.select_related("author", "parent").filter(ts=ts)
    if top_level_only:
        qs = qs.filter(parent=None)
    message = await qs.afirst()
    if message is None:
        raise NotFound("No such message.")
    message.conversation = conversation  # Already loaded; avoids a sync query from async code.
    return message


# Channels ------------------------------------------------------------------------------------


def clean_field(field: str, value: str) -> str:
    """A channel's name (normalised), topic or description as it's stored."""
    value = (value or "").strip()
    if field == "name":
        try:
            value = normalize_channel_name(value)
        except forms.ValidationError as error:
            raise Invalid(error.messages[0], code="bad_name") from None
    if len(value) > FIELD_LIMITS[field]:
        raise Invalid(f"The {field} can be up to {FIELD_LIMITS[field]} characters.", code="too_long")
    return value


async def name_taken(workspace_id: int, name: str, *, excluding: int | None = None) -> bool:
    taken = Conversation.objects.filter(workspace_id=workspace_id, kind=Conversation.Kind.CHANNEL, name=name)
    return await taken.exclude(pk=excluding).aexists()


async def _announce(conversation: Conversation, kind: str, origin: str | None, actor: Member, *, audience: frozenset[int] = frozenset(), **payload) -> None:
    await emit(
        conversation.workspace_id,
        kind,
        conversation_id=conversation.pk,
        origin=origin,
        payload=payload or None,
        audience=audience,
        actor_id=actor.pk,
    )


@transaction.atomic
def _create_with_members(creator: Member, fields: dict, member_ids: set[int]) -> Conversation:
    channel = create_channel(workspace=creator.workspace, creator=creator, **fields)
    ConversationMember.objects.bulk_create(
        [ConversationMember(conversation=channel, member_id=pk) for pk in member_ids], ignore_conflicts=True
    )
    return channel


async def new_channel(
    *,
    actor: Member,
    name: str,
    topic: str = "",
    description: str = "",
    is_private: bool = False,
    member_ids=(),
    origin: str | None = None,
) -> Conversation:
    """
    Create a channel with `actor` in it, plus `member_ids` (active members of the workspace).
    Conflict (`name_taken`) if the name is in use.
    """
    if not can(actor, Action.CREATE_CHANNEL):
        raise Forbidden("You can't create channels.")
    fields = {
        "name": clean_field("name", name),
        "topic": clean_field("topic", topic),
        "description": clean_field("description", description),
        "is_private": bool(is_private),
    }
    wanted = set(member_ids) - {actor.pk}
    if wanted:
        found = {
            pk
            async for pk in Member.objects.filter(pk__in=wanted, workspace_id=actor.workspace_id, deactivated_at=None).values_list("pk", flat=True)
        }
        if found != wanted:
            raise Invalid("Unknown member.", code="unknown_member")
    if await name_taken(actor.workspace_id, fields["name"]):
        raise Conflict(f"#{fields['name']} already exists.", code="name_taken")
    try:
        channel = await sync_to_async(_create_with_members)(actor, fields, wanted)
    except IntegrityError:  # Created by someone else in the meantime.
        raise Conflict(f"#{fields['name']} already exists.", code="name_taken") from None
    await _announce(channel, "conversation.created", origin, actor)
    return channel


async def update_channel(
    *,
    actor: Member,
    channel: Conversation,
    name: str | None = None,
    topic: str | None = None,
    description: str | None = None,
    origin: str | None = None,
) -> Conversation:
    """Change the fields that are given (None leaves one alone). #general keeps its name."""
    values = {k: v for k, v in {"name": name, "topic": topic, "description": description}.items() if v is not None}
    if not can(actor, Action.EDIT_CHANNEL, channel) or (channel.name == GENERAL_CHANNEL and "name" in values):
        raise Forbidden("Only the channel's creator and admins can change it.", code="cannot_edit")
    values = {k: clean_field(k, v) for k, v in values.items()}
    if "name" in values and await name_taken(channel.workspace_id, values["name"], excluding=channel.pk):
        raise Conflict(f"#{values['name']} already exists.", code="name_taken")
    if values:
        for field, value in values.items():
            setattr(channel, field, value)
        await channel.asave(update_fields=list(values))
        await _announce(channel, "conversation.updated", origin, actor)
    return channel


async def set_privacy(*, actor: Member, channel: Conversation, private: bool, origin: str | None = None) -> Conversation:
    """
    Make the channel private (only its current members keep access) or public (its whole
    history becomes visible to the workspace). You must be in it to make it private.
    """
    if not can(actor, Action.CHANGE_PRIVACY, channel):
        raise Forbidden("You can't change this channel.", code="cannot_edit")
    if private and not await is_participant(actor, channel):
        raise Forbidden("Join the channel first, or you'd lose access to it.", code="not_member")
    if channel.is_private != private:
        channel.is_private = private
        await channel.asave(update_fields=["is_private"])
        await _announce(channel, "conversation.updated", origin, actor)
    return channel


async def set_archived(*, actor: Member, channel: Conversation, archived: bool, origin: str | None = None) -> Conversation:
    """Archive (read-only, out of everyone's sidebar) or unarchive. Idempotent."""
    if not can(actor, Action.ARCHIVE_CHANNEL, channel):
        raise Forbidden("You can't archive this channel.", code="cannot_archive")
    if bool(channel.archived_at) != archived:
        channel.archived_at = timezone.now() if archived else None
        await channel.asave(update_fields=["archived_at"])
        await _announce(channel, "conversation.archived" if archived else "conversation.updated", origin, actor)
    return channel


async def delete_channel(*, actor: Member, channel: Conversation, origin: str | None = None) -> None:
    """Delete a channel with all its messages. (The UI asks for the name to confirm; that stays in the view.)"""
    if not can(actor, Action.DELETE_CHANNEL, channel):
        raise Forbidden("You can't delete this channel.", code="cannot_delete")
    # Before the row (and its id) is gone. What the log needs to say it later: who was in a
    # private channel are the only ones told.
    members = frozenset([pk async for pk in channel.memberships.values_list("member_id", flat=True)]) if channel.is_private else frozenset()
    await _announce(
        channel,
        "conversation.deleted",
        origin,
        actor,
        audience=members,
        id=channel.public_id,
        name=channel.name,
        is_private=channel.is_private,
    )
    await channel.adelete()


# Membership ----------------------------------------------------------------------------------


async def join_channel(*, actor: Member, channel: Conversation, origin: str | None = None) -> bool:
    """Join a channel the actor can read (admins may join private ones). Returns whether they weren't in it already."""
    if not channel.is_channel:
        raise Invalid("You can't join a DM.", code="not_a_channel")
    if channel.is_private and not can(actor, Action.VIEW_PRIVATE_CHANNEL, channel):
        raise Forbidden("Private channels are join-by-invitation: ask a member to add you.", code="private")
    if channel.archived_at:
        raise Forbidden("This channel is archived.", code="archived")
    _, created = await ConversationMember.objects.aget_or_create(conversation=channel, member=actor)
    if created:
        await _announce(channel, "member.joined", origin, actor, member_id=actor.pk)
    return created


async def leave_channel(*, actor: Member, channel: Conversation, origin: str | None = None) -> bool:
    """Leave a channel. Not #general or a DMs, and not as the last member of a private channel (nobody could get back in)."""
    if not channel.is_channel or channel.name == GENERAL_CHANNEL:
        raise Forbidden("You can't leave #general or a DM.", code="cannot_leave")
    if channel.is_private and await channel.memberships.acount() <= 1:
        raise Forbidden("You're the last member of this private channel.", code="last_member")
    removed, _ = await ConversationMember.objects.filter(conversation=channel, member=actor).adelete()
    if removed:
        await _announce(channel, "member.left", origin, actor, member_id=actor.pk)
    return bool(removed)


async def add_members(*, actor: Member, channel: Conversation, member_ids, origin: str | None = None) -> list[Member]:
    """Add workspace members to a channel. Only its own members can, and not while archived. Returns who was newly added."""
    await ensure_can_write(actor, channel)
    wanted = set(member_ids)
    targets = {m.pk: m async for m in Member.objects.filter(pk__in=wanted, workspace_id=channel.workspace_id, deactivated_at=None)}
    if set(targets) != wanted:
        raise Invalid("Unknown member.", code="unknown_member")
    existing = {
        pk async for pk in ConversationMember.objects.filter(conversation=channel, member_id__in=wanted).values_list("member_id", flat=True)
    }
    added = [targets[pk] for pk in sorted(wanted - existing)]
    if added:
        await ConversationMember.objects.abulk_create(
            [ConversationMember(conversation=channel, member=m) for m in added], ignore_conflicts=True
        )
        for m in added:
            await _announce(channel, "member.joined", origin, actor, member_id=m.pk)
    return added


async def remove_member(*, actor: Member, channel: Conversation, member_id: int, origin: str | None = None) -> bool:
    """Remove someone from a channel (its creator and admins). To remove yourself, leave. Returns whether they were in it."""
    if not can(actor, Action.REMOVE_FROM_CHANNEL, channel) or channel.archived_at:
        raise Forbidden("Only the channel's creator and admins can remove people.", code="cannot_remove")
    if member_id == actor.pk:
        raise Invalid("Leave the channel instead.", code="use_leave")
    removed, _ = await ConversationMember.objects.filter(conversation=channel, member_id=member_id).adelete()
    if removed:
        await _announce(channel, "member.left", origin, actor, member_id=member_id)
    return bool(removed)


async def set_notify(*, member: Member, conversation: Conversation, level: str) -> None:
    """The member's own notification preference for a channel: `all`, `mentions` or `mute`. A personal setting, so no event."""
    if level not in ConversationMember.Notify.values or not conversation.is_channel:
        raise Invalid("Unknown notification level.", code="bad_level")
    updated = await ConversationMember.objects.filter(conversation=conversation, member=member).aupdate(notify=level)
    if not updated:
        raise Forbidden("Join the channel first.", code="not_member")


# DMs -----------------------------------------------------------------------------------------


async def open_dm(actor: Member, other: Member) -> Conversation:
    """The DM between the actor and `other` (an active member of the same workspace, or themselves), created if needed."""
    if other.workspace_id != actor.workspace_id or not other.is_active:
        raise Invalid("Unknown member.", code="unknown_member")
    dm = await sync_to_async(get_or_create_dm)(actor, other)
    if Member.workspace.is_cached(actor):
        dm.workspace = actor.workspace  # So get_absolute_url() works without a lazy load.
    return dm
