"""
Who hears about what.

Activity rows (chat.models.Activity) are created here when a message is posted or a reaction
added, and drive the Activity tab, the sidebar's mention badges and desktop notifications:

- Mentions: `<@id>` reaches that member if they can read the conversation (any workspace
  member, for a public channel). `<!channel>` reaches every member of the channel, `<!here>`
  those with Tether open (chat.live.Hub.online). Nobody gets activity for their own message.
- Thread replies reach the thread's parent author and everyone who has replied, unless the
  reply mentions them (then it's a mention).
- Reactions reach the message's author. Removing the reaction removes the activity.

Desktop notifications (`notification_for`) follow each member's per-channel preference
(ConversationMember.notify): "all" for every message, "mentions" (the default) for mentions and
replies to their threads, "mute" for nothing. DMs always notify.
"""

from django.urls import reverse

from chat.access import can_read
from chat.live import Event, hub
from chat.markdown import mentioned_ids
from chat.markdown import preview as markdown_preview
from chat.models import Activity, Conversation, ConversationMember, Message
from workspaces.models import Member


async def record_message(message: Message, conversation: Conversation) -> frozenset[int]:
    """Create the Activity for a new message. Returns who got some."""
    ids, specials = mentioned_ids(message.body)
    author_id = message.author_id
    participants = {
        pk async for pk in ConversationMember.objects.filter(conversation=conversation).values_list("member_id", flat=True)
    }
    rows: dict[int, Activity] = {}

    def add(recipient: int, kind: str, detail: str = "") -> None:
        if recipient != author_id and recipient not in rows:
            rows[recipient] = Activity(
                recipient_id=recipient,
                kind=kind,
                conversation=conversation,
                message=message,
                actor_id=author_id,
                detail=detail,
            )

    if ids:
        async for member in Member.objects.filter(pk__in=ids, workspace_id=conversation.workspace_id, deactivated_at=None):
            if member.pk in participants or await can_read(member, conversation, is_member=False):
                add(member.pk, Activity.Kind.MENTION)
    if conversation.is_channel:
        if "channel" in specials:
            for pk in participants:
                add(pk, Activity.Kind.MENTION, "channel")
        if "here" in specials:
            for pk in participants & hub.online(conversation.workspace_id):
                add(pk, Activity.Kind.MENTION, "here")
    if message.parent_id:
        repliers = Message.objects.filter(parent_id=message.parent_id).values_list("author_id", flat=True)
        thread_people = {pk async for pk in repliers} | {
            await Message.objects.filter(pk=message.parent_id).values_list("author_id", flat=True).aget()
        }
        for pk in thread_people & participants:
            add(pk, Activity.Kind.REPLY)
    if rows:
        await Activity.objects.abulk_create(rows.values())
    return frozenset(rows)


async def record_reaction(message: Message, actor: Member, emoji: str, added: bool) -> frozenset[int]:
    """A reaction on someone else's message is activity for its author."""
    if message.author_id == actor.pk:
        return frozenset()
    if not added:
        await Activity.objects.filter(
            kind=Activity.Kind.REACTION, message=message, actor=actor, detail=emoji
        ).adelete()
        return frozenset({message.author_id})  # Their badge may go down.
    await Activity.objects.acreate(
        recipient_id=message.author_id,
        kind=Activity.Kind.REACTION,
        conversation_id=message.conversation_id,
        message=message,
        actor=actor,
        detail=emoji,
    )
    return frozenset({message.author_id})


async def unread_count(member: Member) -> int:
    return await Activity.objects.filter(recipient=member, read_at=None).acount()


def message_url(message: Message, conversation: Conversation) -> str:
    """
    Where to jump to see a message: the conversation scrolled to it, or its thread. Needs a
    reply's `parent` loaded (select_related), since the thread's URL has the parent's ts.
    """
    if message.parent_id:
        thread = reverse(
            "chat:thread",
            kwargs={"slug": conversation.workspace.slug, "conversation_id": conversation.public_id, "message_ts": message.parent.ts},
        )
        return f"{thread}?reply={message.ts}"
    return f"{conversation.get_absolute_url()}?message={message.ts}"


def permalink(message: Message, conversation: Conversation) -> str:
    """A message's lasting link, Slack's shape: /w/<slug>/<conversation id>/p<ts without the dot>/."""
    return reverse(
        "chat:message", kwargs={"slug": conversation.workspace.slug, "conversation_id": conversation.public_id, "message_ts": message.ts}
    )


async def notification_for(event: Event, viewer: Member, message: Message, conversation: Conversation) -> dict | None:
    """The desktop notification for `viewer` about a new message, or None."""
    if event.kind != "message.created" or message.author_id == viewer.pk:
        return None
    level = (
        await ConversationMember.objects.filter(conversation=conversation, member=viewer)
        .values_list("notify", flat=True)
        .afirst()
    )
    if conversation.is_channel:
        if level == ConversationMember.Notify.MUTE:
            return None
        relevant = viewer.pk in event.activity_for or (level == ConversationMember.Notify.ALL and not message.parent_id)
        if not relevant:
            return None
        title = f"{'Thread in ' if message.parent_id else ''}#{conversation.name}"
    else:
        if level is None:
            return None  # Not their DM.
        title = message.author.display_name
    names = {m.pk: m async for m in Member.objects.filter(pk__in=mentioned_ids(message.body)[0], workspace_id=conversation.workspace_id)}
    from chat.links import load_channels

    channels = await load_channels([message.body], conversation.workspace_id)
    text = markdown_preview(message.body, names, channels, conversation.pk, viewer.pk) or "📎 Shared a file"
    body = text if not conversation.is_channel else f"{message.author.display_name}: {text}"
    return {"title": title, "body": body[:200], "url": message_url(message, conversation), "tag": f"message-{message.pk}"}
