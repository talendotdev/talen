"""
Everything a member does to messages: send, reply, edit, delete, react, read.

Both the HTML views (chat.views) and the agent API call these, so there is one place that
checks permissions, records Activity (chat.notify), syncs link previews (chat.embeds) and
announces the change (chat.events.emit). Services never take a request or return a response:
they raise `chat.services.errors.ServiceError`s and the caller translates them.

Callers pass messages and conversations loaded the way the views load them: a message's
`conversation` is set (with `workspace_id`), so nothing here makes a lazy, sync query.
`origin` is whoever made the change and already shows it (see chat.events).
"""

from django.db.models import Q
from django.utils import timezone

from chat import embeds
from chat.access import is_participant
from chat.emoji import is_emoji
from chat.events import deleted_payload, emit
from chat.models import Activity, Conversation, ConversationMember, Embed, Message, Reaction, Upload
from chat.notify import record_message, record_reaction
from chat.services import typing as typing_service
from chat.services.errors import Forbidden, Invalid, NotFound
from chat.uploads import attach_to_message
from workspaces.models import Member
from workspaces.permissions import Action, can

MAX_BODY = 8000  # The composer's limit (chat.forms.MessageForm).
MAX_CLIENT_MSG_ID = 64  # Message.client_msg_id's length.
ARCHIVED = "This channel is archived."


# Checks --------------------------------------------------------------------------------------


async def ensure_can_write(actor: Member, conversation: Conversation) -> None:
    """Raise Forbidden unless `actor` may add to this conversation (post, reply, react): it's not archived and they're in it."""
    if not actor.is_active:
        raise Forbidden("Your account is deactivated.", code="deactivated")
    if conversation.archived_at:
        raise Forbidden(ARCHIVED, code="archived")
    if not await is_participant(actor, conversation):
        raise Forbidden("Join the channel first.", code="not_member")


def clean_body(body: str) -> str:
    """The message text as it's stored: stripped, and within the composer's limits."""
    body = (body or "").strip()
    if len(body) > MAX_BODY:
        raise Invalid(f"Messages can be up to {MAX_BODY} characters.", code="too_long")
    if "\x00" in body:
        raise Invalid("Messages can't contain null characters.")
    return body


async def validate_uploads(actor: Member, conversation: Conversation, upload_ids) -> list[int]:
    """
    The ids of `actor`'s unsent files in this conversation. Any id that isn't one (someone
    else's file, already attached, another conversation's) is Invalid, so a message can't
    claim a file it didn't upload.
    """
    ids = list(dict.fromkeys(upload_ids))
    if not ids:
        return []
    found = {
        pk
        async for pk in Upload.objects.filter(
            pk__in=ids, uploaded_by=actor, conversation=conversation, message=None
        ).values_list("pk", flat=True)
    }
    if found != set(ids):
        raise Invalid("Unknown or already used upload.", code="bad_upload")
    return ids


# Messages ------------------------------------------------------------------------------------


async def send_message(
    *,
    actor: Member,
    conversation: Conversation,
    body: str,
    parent: Message | None = None,
    upload_ids=(),
    origin: str | None = None,
    client_msg_id: str = "",
) -> Message:
    """
    Post a message, or with `parent` a thread reply (threads are one level deep). It needs
    text or at least one of the actor's unsent uploads. Records Activity, reads the
    conversation (or thread) for the sender, and announces `message.created`.

    `client_msg_id` makes a retry safe: if the actor already sent a message in this
    conversation with that id, that message is returned and nothing else happens (no new row,
    Activity or event), even when two retries race.
    """
    await ensure_can_write(actor, conversation)
    if parent is not None:
        if parent.conversation_id != conversation.pk:
            raise Invalid("That message is in another conversation.", code="wrong_conversation")
        if parent.parent_id:
            raise Invalid("Threads are one level deep: reply to the top-level message.", code="thread_depth")
        if parent.deleted_at:
            raise Forbidden("This message was deleted.", code="deleted")
    client_msg_id = (client_msg_id or "").strip()
    if len(client_msg_id) > MAX_CLIENT_MSG_ID:
        raise Invalid(f"client_msg_id can be up to {MAX_CLIENT_MSG_ID} characters.", code="bad_client_msg_id")
    if client_msg_id and (earlier := await _sent_before(actor, conversation, client_msg_id)):
        return earlier
    body = clean_body(body)
    upload_ids = await validate_uploads(actor, conversation, upload_ids)
    if not body and not upload_ids:
        raise Invalid("Write a message or attach a file.", code="empty")

    if client_msg_id:
        # get_or_create runs in a savepoint and re-reads after a unique violation, so a retry
        # racing this send gets the winner's row.
        message, created = await Message.objects.aget_or_create(
            conversation=conversation, author=actor, client_msg_id=client_msg_id, defaults={"body": body, "parent": parent}
        )
        if not created:
            message.conversation, message.author, message.parent = conversation, actor, parent
            return message
    else:
        message = await Message.objects.acreate(conversation=conversation, author=actor, body=body, parent=parent)
    message.conversation = conversation  # Already loaded; avoids a sync query from async code.
    await attach_to_message(upload_ids, message)
    await embeds.sync(message, conversation)
    await mark_read(actor, conversation, thread=parent)
    activity_for = await record_message(message, conversation)
    await emit(
        conversation.workspace_id,
        "message.created",
        conversation_id=conversation.pk,
        message_id=message.pk,
        origin=origin,
        parent_id=message.parent_id,
        activity_for=activity_for,
        actor_id=actor.pk,
    )
    # The message is here, so the sender isn't typing it any more (for humans and agents alike).
    typing_service.stop(actor=actor, conversation=conversation, parent=parent, origin=origin)
    if upload_ids:
        for pk in upload_ids:
            await emit(
                conversation.workspace_id,
                "file.shared",
                conversation_id=conversation.pk,
                message_id=message.pk,
                origin=origin,
                parent_id=message.parent_id,
                payload={"upload": pk},
                actor_id=actor.pk,
            )
    return message


async def _sent_before(actor: Member, conversation: Conversation, client_msg_id: str) -> Message | None:
    message = (
        await Message.objects.select_related("author", "parent")
        .filter(conversation=conversation, author=actor, client_msg_id=client_msg_id)
        .afirst()
    )
    if message is not None:
        message.conversation = conversation
    return message


async def edit_message(*, actor: Member, message: Message, body: str, origin: str | None = None) -> Message:
    """Change a message's text (its author only, not in an archived channel). Unchanged text is a no-op."""
    conversation = message.conversation
    if not can(actor, Action.EDIT_MESSAGE, message) or conversation.archived_at:
        raise Forbidden("You can only edit your own messages.", code="cannot_edit")
    body = clean_body(body)
    if not body and not await message.uploads.aexists():
        raise Invalid("A message needs text or a file.", code="empty")
    if body != message.body:
        message.body = body
        message.edited_at = timezone.now()
        await message.asave(update_fields=["body", "edited_at"])
        await embeds.sync(message, conversation)
        await _announce(message, "message.updated", origin, actor=actor)
    return message


async def delete_message(*, actor: Member, message: Message, origin: str | None = None) -> bool:
    """
    Delete a message. A top-level message with thread replies leaves a placeholder (body
    cleared, `deleted_at` set) so the thread survives: returns True. Anything else is removed
    outright: returns False.
    """
    conversation = message.conversation
    if not can(actor, Action.DELETE_MESSAGE, message) or conversation.archived_at:
        raise Forbidden("You can't delete this message.", code="cannot_delete")
    if not message.parent_id and await message.replies.aexists():
        message.body, message.deleted_at = "", timezone.now()
        await message.asave(update_fields=["body", "deleted_at"])
        await message.uploads.all().adelete()
        await message.embeds.all().adelete()
        await _announce(message, "message.updated", origin, actor=actor)
        return True
    await _announce(message, "message.deleted", origin, actor=actor, payload=await deleted_payload(message))  # Before the row (and its id) is gone.
    await message.adelete()
    return False


async def remove_embed(*, actor: Member, embed: Embed, origin: str | None = None) -> Message:
    """The author dismisses a link preview under their message. `embed.message.conversation` must be loaded."""
    message, conversation = embed.message, embed.message.conversation
    if not can(actor, Action.EDIT_MESSAGE, message) or conversation.archived_at:
        raise Forbidden("Only the author can remove a preview.", code="cannot_edit")
    await Embed.objects.filter(pk=embed.pk).aupdate(dismissed=True)
    message = await Message.objects.select_related("author", "parent").aget(pk=message.pk)
    message.conversation = conversation
    await _announce(message, "message.updated", origin, actor=actor)
    return message


async def _announce(
    message: Message,
    kind: str,
    origin: str | None,
    *,
    actor: Member | None,
    activity_for: frozenset[int] = frozenset(),
    payload: dict | None = None,
) -> None:
    await emit(
        message.conversation.workspace_id,
        kind,
        conversation_id=message.conversation_id,
        message_id=message.pk,
        origin=origin,
        parent_id=message.parent_id,
        activity_for=activity_for,
        payload=payload,
        actor_id=actor.pk if actor else None,
    )


# Reactions -----------------------------------------------------------------------------------


async def _check_reaction(actor: Member, message: Message, emoji: str) -> None:
    await ensure_can_write(actor, message.conversation)
    if message.deleted_at:
        raise Forbidden("This message was deleted.", code="deleted")
    if not is_emoji(emoji):
        raise Invalid("Unsupported emoji.", code="bad_emoji")


async def _add(actor: Member, message: Message, emoji: str, origin: str | None) -> bool:
    # get_or_create copes with a double click racing itself (it retries after the unique violation).
    _, created = await Reaction.objects.aget_or_create(message=message, member=actor, emoji=emoji)
    if not created:
        return False
    await _reacted(actor, message, emoji, True, origin)
    return True


async def _remove(actor: Member, message: Message, emoji: str, origin: str | None) -> bool:
    removed, _ = await Reaction.objects.filter(message=message, member=actor, emoji=emoji).adelete()
    if removed:
        await _reacted(actor, message, emoji, False, origin)
    return bool(removed)


async def _reacted(actor: Member, message: Message, emoji: str, added: bool, origin: str | None) -> None:
    await _announce(
        message,
        "reaction.changed",
        origin,
        actor=actor,
        activity_for=await record_reaction(message, actor, emoji, added),
        payload={"emoji": emoji, "added": added, "member": actor.pk},
    )


async def add_reaction(*, actor: Member, message: Message, emoji: str, origin: str | None = None) -> bool:
    """React with `emoji`. Idempotent: returns whether this changed anything (False if it was already there)."""
    await _check_reaction(actor, message, emoji)
    return await _add(actor, message, emoji, origin)


async def remove_reaction(*, actor: Member, message: Message, emoji: str, origin: str | None = None) -> bool:
    """Take back a reaction. Idempotent: returns whether this changed anything."""
    await _check_reaction(actor, message, emoji)
    return await _remove(actor, message, emoji, origin)


async def toggle_reaction(*, actor: Member, message: Message, emoji: str, origin: str | None = None) -> bool:
    """What a click on an emoji does: remove your reaction, or add it. Returns whether you now have it."""
    await _check_reaction(actor, message, emoji)
    if await _remove(actor, message, emoji, origin):
        return False
    await _add(actor, message, emoji, origin)
    return True


# Reading -------------------------------------------------------------------------------------


async def mark_read(member: Member, conversation: Conversation, *, thread: Message | None = None) -> None:
    """
    Opening a conversation reads it, and the mentions in its main list. Opening a thread
    (`thread`) reads the mentions and replies in it.
    """
    now = timezone.now()
    activity = Activity.objects.filter(recipient=member, conversation=conversation, read_at=None)
    if thread is not None:
        await activity.filter(Q(message=thread) | Q(message__parent=thread)).exclude(kind=Activity.Kind.REACTION).aupdate(read_at=now)
        return
    await ConversationMember.objects.filter(conversation=conversation, member=member).aupdate(last_read_at=now)
    await activity.filter(kind=Activity.Kind.MENTION, message__parent=None).aupdate(read_at=now)


async def mark_read_until(member: Member, conversation: Conversation, message: Message) -> None:
    """
    Read the conversation up to `message` (a top-level one): the read marker only moves
    forward, and mentions in the main list up to it are read. Later messages stay unread.
    """
    at = message.created_at
    memberships = ConversationMember.objects.filter(conversation=conversation, member=member)
    await memberships.filter(Q(last_read_at=None) | Q(last_read_at__lt=at)).aupdate(last_read_at=at)
    await Activity.objects.filter(
        recipient=member,
        conversation=conversation,
        read_at=None,
        kind=Activity.Kind.MENTION,
        message__parent=None,
        message__created_at__lte=at,
    ).aupdate(read_at=timezone.now())


async def mark_activity_read(member: Member, activity_id: int) -> Activity:
    """Mark one of the member's Activity items read and return it (with its message and conversation loaded)."""
    activity = (
        await Activity.objects.select_related("message__parent", "conversation__workspace")
        .filter(pk=activity_id, recipient=member)
        .afirst()
    )
    if activity is None:
        raise NotFound("No such activity.")
    if activity.read_at is None:
        activity.read_at = timezone.now()
        await activity.asave(update_fields=["read_at"])
    return activity


async def mark_all_activity_read(member: Member) -> int:
    """Mark all the member's Activity read. Returns how many items changed."""
    return await Activity.objects.filter(recipient=member, read_at=None).aupdate(read_at=timezone.now())
