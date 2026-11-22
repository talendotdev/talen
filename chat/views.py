import asyncio
import json
import secrets
import zoneinfo

from asgiref.sync import sync_to_async
from django.db import IntegrityError
from django.db.models import Count, F, Max, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from django_htmx.http import HttpResponseClientRedirect, reswap, trigger_client_event

from chat import embeds
from chat.access import can_read, is_participant
from chat.display import decorate
from chat.documents import event_payload as document_event_payload
from chat.documents import files_list
from chat.emoji import is_emoji
from chat.forms import CHANNEL_FIELDS, ChannelFieldForm, ChannelForm, MessageForm
from chat.links import attach_links, load_channels
from chat.live import Event, hub, sse_message
from chat.markdown import mentioned_ids
from chat.markdown import preview as markdown_preview
from chat.models import (
    GENERAL_CHANNEL,
    Activity,
    Conversation,
    ConversationMember,
    Message,
    Reaction,
    SidebarSection,
)
from chat.notify import (
    message_url,
    notification_for,
    permalink,
    record_message,
    record_reaction,
    unread_count,
)
from chat.services import create_channel, ensure_general, get_or_create_dm
from chat.tasks import todo_context
from chat.uploads import attach_to_message, attach_uploads, pending
from tether.http import WorkspaceRequest
from tether.middleware import TIMEZONE_COOKIE
from workspaces.access import workspace_view
from workspaces.models import Member
from workspaces.permissions import Action, can
from workspaces.views import user_workspaces

PAGE_SIZE = 50
CATCH_UP_LIMIT = 200
# Each page load gets a random client id, sent with htmx requests (see chat/shell.html) and with
# the SSE connection, so a page isn't sent live events for changes it made itself.
CLIENT_HEADER = "X-Tether-Client"
SSE_PING_SECONDS = 20


def last_conversation_key(workspace_id: int) -> str:
    return f"last_conversation:{workspace_id}"


# Loading -------------------------------------------------------------------------------------


async def get_conversation(request: WorkspaceRequest, conversation_id: str) -> Conversation:
    """A conversation in the current workspace that the member may read, or 404."""
    conversation = (
        await Conversation.objects.select_related("workspace", "created_by")
        .filter(workspace=request.workspace, public_id=conversation_id)
        .afirst()
    )
    if conversation is None:
        raise Http404
    conversation.is_member = await is_participant(request.member, conversation)
    if not await can_read(request.member, conversation, is_member=conversation.is_member):
        raise Http404
    await attach_partners([conversation], request.member)
    return conversation


async def attach_partners(conversations: list[Conversation], member: Member) -> None:
    """Set `partner` (the other Member) on each DM, in one query."""
    dms = [c for c in conversations if not c.is_channel]
    ids = {c.dm_partner_id(member) for c in dms}
    partners = {m.pk: m async for m in Member.objects.filter(pk__in=ids)} if ids else {}
    for c in dms:
        c.partner = partners.get(c.dm_partner_id(member))


ARCHIVED = "This channel is archived."


def write_refusal(conversation: Conversation) -> HttpResponse | None:
    """A 403 if the member can't add to this conversation (post, reply, react), else None."""
    if conversation.archived_at:
        return HttpResponseForbidden(ARCHIVED)
    if not conversation.is_member:
        return HttpResponseForbidden("Join the channel first.")
    return None


async def get_message(conversation: Conversation, message_ts: str, *, top_level_only: bool = False) -> Message:
    """A message of the conversation by its ts (chat.ids), with its author and parent loaded."""
    qs = conversation.messages.select_related("author", "parent").filter(ts=message_ts)
    if top_level_only:
        qs = qs.filter(parent=None)
    message = await qs.afirst()
    if message is None:
        raise Http404
    message.conversation = conversation  # Already loaded; avoids a sync query from async code.
    return message


def top_level(conversation: Conversation):
    return conversation.messages.filter(parent=None).select_related("author")


async def load_page(conversation: Conversation, before_id: int | None = None) -> tuple[list[Message], bool]:
    """
    The newest PAGE_SIZE top-level messages (older than `before_id`, if given), oldest first,
    and whether there are older ones. Fetches one extra message so the first message on the
    page is decorated relative to the one before it.
    """
    qs = top_level(conversation).order_by("-id")
    if before_id is not None:
        qs = qs.filter(id__lt=before_id)
    rows = [m async for m in qs[: PAGE_SIZE + 1]]
    has_more = len(rows) > PAGE_SIZE
    page = rows[:PAGE_SIZE][::-1]
    await attach_details(page)
    return list(decorate(page, previous=rows[PAGE_SIZE] if has_more else None)), has_more


JUMP_CONTEXT = 10
JUMP_LIMIT = 500


async def load_page_around(conversation: Conversation, message_id: int) -> tuple[list[Message], bool]:
    """
    A page that includes `message_id` (to jump to it from Activity or a link): a few messages
    before it and everything after, up to JUMP_LIMIT. Falls back to the latest page.
    """
    older = [m async for m in top_level(conversation).filter(id__lt=message_id).order_by("-id")[: JUMP_CONTEXT + 1]]
    if await top_level(conversation).filter(id__gte=message_id).acount() <= PAGE_SIZE - JUMP_CONTEXT:
        return await load_page(conversation)
    has_more = len(older) > JUMP_CONTEXT
    start = older[JUMP_CONTEXT - 1].id if has_more else (older[-1].id if older else message_id)
    page = [m async for m in top_level(conversation).filter(id__gte=start).order_by("id")[:JUMP_LIMIT]]
    await attach_details(page)
    return list(decorate(page, previous=older[JUMP_CONTEXT] if has_more else None)), has_more


def int_param(request, name: str) -> int | None:
    try:
        return int(request.GET[name])
    except (KeyError, ValueError):
        return None


async def load_after(conversation: Conversation, after_id: int) -> list[Message]:
    """Messages newer than `after_id`, for a page catching up after its live connection dropped."""
    messages = [m async for m in top_level(conversation).filter(id__gt=after_id).order_by("id")[:CATCH_UP_LIMIT]]
    previous = await top_level(conversation).filter(id__lte=after_id).order_by("-id").afirst()
    await attach_details(messages)
    return list(decorate(messages, previous=previous))


def siblings(message: Message):
    """The list a message appears in: its thread's replies, or the conversation's top level."""
    if message.parent_id:
        return Message.objects.filter(parent_id=message.parent_id).select_related("author")
    return top_level(message.conversation)


async def decorate_one(message: Message) -> Message:
    """Decorate a single message relative to the one before it, for rendering it on its own."""
    previous = await siblings(message).filter(id__lt=message.id).order_by("-id").afirst()
    decorate([message], previous=previous)
    await attach_details([message])
    return message


THREAD_AVATARS = 3


async def attach_thread_summaries(messages: list[Message]) -> None:
    """Set `reply_count`, `last_reply_at` and `reply_authors` (up to 3, newest first) on top-level messages."""
    for m in messages:
        m.reply_count, m.last_reply_at, m.reply_authors = 0, None, []
    by_id = {m.pk: m for m in messages}
    if not by_id:
        return
    stats = Message.objects.filter(parent_id__in=by_id).values("parent_id").annotate(n=Count("id"), last=Max("created_at"))
    async for row in stats:
        by_id[row["parent_id"]].reply_count, by_id[row["parent_id"]].last_reply_at = row["n"], row["last"]
    threaded = [pk for pk, m in by_id.items() if m.reply_count]
    if not threaded:
        return
    pairs = (
        Message.objects.filter(parent_id__in=threaded)
        .values("parent_id", "author_id")
        .annotate(last=Max("created_at"))
        .order_by("parent_id", "-last")
    )
    author_ids: dict[int, list[int]] = {}
    async for row in pairs:
        author_ids.setdefault(row["parent_id"], []).append(row["author_id"])
    wanted = {a for ids in author_ids.values() for a in ids[:THREAD_AVATARS]}
    authors = {m.pk: m async for m in Member.objects.filter(pk__in=wanted)}
    for parent_id, ids in author_ids.items():
        by_id[parent_id].reply_authors = [authors[a] for a in ids[:THREAD_AVATARS]]


async def load_thread(parent: Message) -> list[Message]:
    replies = [m async for m in parent.replies.select_related("author").order_by("id")]
    await attach_details(replies)
    return list(decorate(replies))


async def attach_details(messages: list[Message]) -> None:
    """Everything a message shows besides itself: mentions, reactions, and thread summaries for top-level ones."""
    await attach_mentions(messages)
    await attach_links(messages)
    await attach_uploads(messages)
    await embeds.attach_embeds(messages)
    await attach_reactions(messages)
    await attach_thread_summaries([m for m in messages if not m.parent_id])


async def mention_members(bodies: list[str], conversation_ids: set[int]) -> dict[int, Member]:
    """The members mentioned in `bodies`, by id, limited to the conversations' workspace."""
    ids = set().union(*(mentioned_ids(body)[0] for body in bodies)) if bodies else set()
    if not ids:
        return {}
    qs = Member.objects.filter(pk__in=ids, workspace__conversations__id__in=conversation_ids).distinct()
    return {m.pk: m async for m in qs}


async def attach_mentions(messages: list[Message]) -> None:
    """
    Set `mention_ids` and `mention_specials` ("channel", "here") on each message, and
    `mention_map` (id to Member) for rendering names. One query for any number of messages.
    """
    for m in messages:
        m.mention_ids, m.mention_specials = mentioned_ids(m.body)
    members = await mention_members([m.body for m in messages], {m.conversation_id for m in messages})
    channels = None
    if any("#" in m.body for m in messages):
        cached = next((m._state.fields_cache["conversation"] for m in messages if "conversation" in m._state.fields_cache), None)
        workspace_id = cached.workspace_id if cached else await Conversation.objects.filter(pk=messages[0].conversation_id).values_list("workspace_id", flat=True).afirst()
        channels = await load_channels([m.body for m in messages], workspace_id)
    for m in messages:
        m.mention_map = members
        m.channel_map = channels


async def attach_reactions(messages: list[Message]) -> None:
    """
    Set `reaction_groups` on each message: one dict per emoji, in the order first used, with
    `emoji`, `count`, `member_ids` (templates check `viewer.pk in group.member_ids`) and `label`.
    One query for any number of messages.
    """
    by_id = {m.pk: m for m in messages}
    groups: dict[tuple[int, str], dict] = {}
    for m in messages:
        m.reaction_groups = []
    if not by_id:
        return
    async for r in Reaction.objects.filter(message_id__in=by_id).select_related("member").order_by("id"):
        group = groups.get((r.message_id, r.emoji))
        if group is None:
            group = groups[(r.message_id, r.emoji)] = {"emoji": r.emoji, "names": [], "member_ids": set()}
            by_id[r.message_id].reaction_groups.append(group)
        group["member_ids"].add(r.member_id)
        group["names"].append(f"{r.member.display_name} (agent)" if r.member.is_agent else r.member.display_name)
    for group in groups.values():
        group["count"] = len(group["member_ids"])
        group["label"] = f"{', '.join(group['names'])} reacted with {group['emoji']}"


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


async def sidebar_conversations(member: Member, kind: str, only: int | None = None) -> list[Conversation]:
    """
    The member's channels (by name) or DMs (most recent first), each with `unread`
    (someone else posted a top-level message since the member last read it; never for muted
    channels), `muted`, `notify` and `mention_count` (unread mentions, for the badge). DMs also
    get `unread_count` for their badge, and `latest`, `latest_body`, `latest_author` (an id)
    and `latest_preview` for the DMs tab. `only` limits it to one conversation.
    """
    messages = Message.objects.filter(conversation=OuterRef("pk"), parent=None, deleted_at=None).order_by("-created_at")
    last_read = ConversationMember.objects.filter(conversation=OuterRef("pk"), member=member).values("last_read_at")[:1]
    qs = (
        Conversation.objects.select_related("workspace")
        .filter(workspace_id=member.workspace_id, kind=kind, memberships__member=member, archived_at=None)
        .annotate(
            latest_from_others=Subquery(messages.exclude(author=member).values("created_at")[:1]),
            latest=Subquery(messages.values("created_at")[:1]),
            last_read=Subquery(last_read),
        )
    )
    if kind == Conversation.Kind.DM:
        # The DMs tab previews each conversation's last message.
        qs = qs.annotate(
            latest_body=Subquery(messages.values("body")[:1]),
            latest_author=Subquery(messages.values("author_id")[:1]),
        )
    mentions = (
        Activity.objects.filter(recipient=member, conversation=OuterRef("pk"), kind=Activity.Kind.MENTION, read_at=None)
        .values("conversation")
        .annotate(n=Count("id"))
        .values("n")
    )
    membership = ConversationMember.objects.filter(conversation=OuterRef("pk"), member=member)
    qs = qs.annotate(
        mention_count=Coalesce(Subquery(mentions), 0),
        notify=Subquery(membership.values("notify")[:1]),
        section_id=Subquery(membership.values("section_id")[:1]),
    )
    if only is not None:
        qs = qs.filter(pk=only)
    if kind == Conversation.Kind.CHANNEL:
        qs = qs.order_by("name")
    else:
        # DMs with no messages yet (just opened) sort by when they were created.
        qs = qs.order_by(Coalesce("latest", "created_at").desc())
    conversations = [c async for c in qs]
    for c in conversations:
        c.muted = c.notify == ConversationMember.Notify.MUTE and c.is_channel
        c.unread = (
            not c.muted
            and c.latest_from_others is not None
            and (c.last_read is None or c.latest_from_others > c.last_read)
        )
    await attach_partners(conversations, member)
    if kind == Conversation.Kind.DM:
        await attach_unread_counts(conversations, member)
    if kind == Conversation.Kind.DM:
        bodies = [c.latest_body for c in conversations if c.latest_body]
        names = await mention_members(bodies, {c.pk for c in conversations})
        channels = await load_channels(bodies, member.workspace_id)
        for c in conversations:
            c.latest_preview = markdown_preview(c.latest_body, names, channels, c.pk, member.pk) if c.latest_body else ""
    return conversations


async def attach_unread_counts(dms: list[Conversation], member: Member) -> None:
    """Set `unread_count` on DMs: top-level messages from the other person since the member last read it."""
    for c in dms:
        c.unread_count = 0
    unread = [c for c in dms if c.unread]
    if not unread:
        return
    counts = (
        Message.objects.filter(
            Q(conversation__memberships__last_read_at__isnull=True)
            | Q(created_at__gt=F("conversation__memberships__last_read_at")),
            conversation__in=[c.pk for c in unread],
            conversation__memberships__member=member,
            parent=None,
            deleted_at=None,
        )
        .exclude(author=member)
        .values("conversation")
        .annotate(n=Count("id"))
    )
    by_id = {c.pk: c for c in unread}
    async for row in counts:
        by_id[row["conversation"]].unread_count = row["n"]


async def sidebar_groups(member: Member, channels: list[Conversation], dms: list[Conversation]) -> dict:
    """
    Split the Home sidebar into the member's own sections (`sections`, each with `items`:
    its channels by name, then its DMs by recency) and the default Channels and Direct
    messages (`home_channels`, `home_dms`).
    """
    sections = [s async for s in SidebarSection.objects.filter(member=member)]
    by_id = {s.pk: s for s in sections}
    for section in sections:
        section.items = []
    home_channels, home_dms = [], []
    for c in [*channels, *dms]:
        section = by_id.get(c.section_id)
        if section is not None:
            section.items.append(c)
        else:
            (home_channels if c.is_channel else home_dms).append(c)
    return {"sections": sections, "home_channels": home_channels, "home_dms": home_dms}


async def rail_counts(member: Member) -> dict:
    """The rail's badges: unread activity, and DMs with unread messages."""
    dms = await sidebar_conversations(member, Conversation.Kind.DM)
    return {"activity_unread": await unread_count(member), "dms_unread": sum(1 for d in dms if d.unread)}


async def remember_timezone(request: WorkspaceRequest) -> None:
    """Store the browser's timezone (the tz cookie) on the member, for "local time" on their profile."""
    name = request.COOKIES.get(TIMEZONE_COOKIE, "")
    member = request.member
    if member.is_agent or not name or name == member.timezone or len(name) > 64:
        return
    try:
        zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return
    member.timezone = name
    await Member.objects.filter(pk=member.pk).aupdate(timezone=name)


SIDEBAR_TAB_KEY = "sidebar_tab"
SIDEBAR_TABS = ("home", "dms", "activity", "files")
ACTIVITY_SHOWN = 50


async def shell_context(request: WorkspaceRequest, current: Conversation | None = None) -> dict:
    """Context for chat/shell.html: the rail, sidebar, workspace switcher and live connection."""
    await remember_timezone(request)
    tab = await request.session.aget(SIDEBAR_TAB_KEY, "home")
    if tab == "dms" and current is not None and current.is_channel:
        tab = "home"  # The DMs tab only lists DMs; opening a channel goes back to Home.
        await request.session.aset(SIDEBAR_TAB_KEY, tab)
    dms = await sidebar_conversations(request.member, Conversation.Kind.DM)
    channels = await sidebar_conversations(request.member, Conversation.Kind.CHANNEL)
    return {
        **await sidebar_groups(request.member, channels, dms),
        "sidebar_tab": tab,
        "activity": await activity_feed(request.member) if tab == "activity" else [],
        "files": await files_list(request.member) if tab == "files" else [],
        **(await todo_context(request) if tab == "todo" else {}),
        "activity_filters": [("all", "All"), ("mention", "Mentions"), ("reply", "Threads"), ("reaction", "Reactions")],
        "activity_unread": await unread_count(request.member),
        "dms_unread": sum(1 for d in dms if d.unread),
        "workspace": request.workspace,
        "member": request.member,
        "workspaces": await user_workspaces(await request.auser()),
        "channels": channels,
        "dms": dms,
        "current": current,
        "client_id": secrets.token_urlsafe(9),
    }


def publish(request: WorkspaceRequest, kind: str, message: Message, activity_for: frozenset[int] = frozenset()) -> None:
    hub.publish(
        request.workspace.pk,
        Event(
            kind,
            message.conversation_id,
            message.pk,
            origin=request.headers.get(CLIENT_HEADER),
            parent_id=message.parent_id,
            activity_for=activity_for,
        ),
    )


async def activity_feed(member: Member) -> list[Activity]:
    """The member's latest activity, with what the Activity tab shows loaded."""
    items = [
        a
        async for a in Activity.objects.filter(recipient=member)
        .select_related("actor", "message__parent", "conversation__workspace")
        .order_by("-id")[:ACTIVITY_SHOWN]
    ]
    await attach_partners([a.conversation for a in items], member)
    names = await mention_members([a.message.body for a in items], {a.conversation_id for a in items})
    channels = await load_channels([a.message.body for a in items], member.workspace_id)
    for a in items:
        a.preview = markdown_preview(a.message.body, names, channels, a.conversation_id, member.pk)
        a.url = message_url(a.message, a.conversation)
    return items


# Pages ---------------------------------------------------------------------------------------


@workspace_view
async def workspace_home(request: WorkspaceRequest) -> HttpResponse:
    """Open the conversation the member had open last, falling back to #general. `?tab=home` (the rail's Home) also switches the sidebar to Home."""
    if request.GET.get("tab") == "home":
        await request.session.aset(SIDEBAR_TAB_KEY, "home")
    conversations = Conversation.objects.select_related("workspace").filter(workspace=request.workspace)
    last_pk = await request.session.aget(last_conversation_key(request.workspace.pk))
    if last_pk and (conversation := await conversations.filter(pk=last_pk).afirst()):
        if await can_read(request.member, conversation):
            return redirect(conversation)
    return redirect(await get_general(request))


async def get_general(request: WorkspaceRequest) -> Conversation:
    general = (
        await Conversation.objects.select_related("workspace")
        .filter(workspace=request.workspace, kind=Conversation.Kind.CHANNEL, name=GENERAL_CHANNEL)
        .afirst()
    )
    if general is None:
        # Workspaces made outside workspaces.services.create_workspace (admin, shell) lack it.
        general = await sync_to_async(ensure_general)(request.workspace)
        general.workspace = request.workspace
    return general


async def message_pk(conversation: Conversation, ts: str | None) -> int | None:
    """The database id of the conversation's message with this ts, if there is one."""
    if not ts:
        return None
    return await conversation.messages.filter(ts=ts).values_list("pk", flat=True).afirst()


@workspace_view
async def conversation_view(
    request: WorkspaceRequest, conversation_id: str, thread_ts: str | None = None
) -> HttpResponse:
    """
    The conversation page. With `thread_ts`, the thread pane is open on that message.
    `?message=<ts>` (or `?reply=<ts>` in a thread) scrolls to a message and highlights it.
    """
    conversation = await get_conversation(request, conversation_id)
    thread = await get_message(conversation, thread_ts, top_level_only=True) if thread_ts else None
    await request.session.aset(last_conversation_key(request.workspace.pk), conversation.pk)
    await mark_read(request.member, conversation)
    if thread:
        await mark_read(request.member, conversation, thread=thread)
    highlight = await message_pk(conversation, request.GET.get("reply" if thread else "message"))
    if highlight and not thread:
        messages, has_more = await load_page_around(conversation, highlight)
    else:
        messages, has_more = await load_page(conversation)
    context = await shell_context(request, current=conversation)
    context.update(await header_context(request, conversation, tab="messages"))
    context.update(messages=messages, has_more=has_more, highlight=highlight)
    if thread:
        context.update(await thread_context(thread))
    return render(request, "chat/conversation.html", context)


async def header_context(request: WorkspaceRequest, conversation: Conversation, *, tab: str) -> dict:
    """
    What chat/conversation_header.html needs: the member count and avatars, the viewer's
    notification preference, and the tabs (chat.tabs). `tab` is the open one: "messages",
    "files", or "tab-<id>".
    """
    from chat.tabs import tab_context

    conversation.notify = (
        await ConversationMember.objects.filter(conversation=conversation, member=request.member)
        .values_list("notify", flat=True)
        .afirst()
    )
    conversation.notify_label = ConversationMember.Notify(conversation.notify).label if conversation.notify else ""
    return {
        "conversation": conversation,
        "tab": tab,
        "notify_choices": ConversationMember.Notify.choices,
        "member_count": await conversation.memberships.acount(),
        "header_members": [
            cm.member async for cm in conversation.memberships.select_related("member").order_by("joined_at")[:3]
        ],
        **await tab_context(request, conversation, tab),
    }


async def thread_context(parent: Message) -> dict:
    await decorate_one(parent)
    parent.day_label, parent.continues = None, False  # The pane always shows the parent in full.
    return {"parent": parent, "replies": await load_thread(parent)}


# Threads -------------------------------------------------------------------------------------


@workspace_view
async def thread_view(request: WorkspaceRequest, conversation_id: str, message_ts: str) -> HttpResponse:
    """The thread pane over htmx (the URL is pushed). A direct visit renders the whole page with it open."""
    if not request.htmx:
        return await conversation_view.__wrapped__(request, conversation_id, thread_ts=message_ts)
    conversation = await get_conversation(request, conversation_id)
    parent = await get_message(conversation, message_ts, top_level_only=True)
    await mark_read(request.member, conversation, thread=parent)
    context = {
        "workspace": request.workspace,
        "conversation": conversation,
        "member": request.member,
        "highlight": await message_pk(conversation, request.GET.get("reply")),
    }
    return render(request, "chat/thread.html#pane", {**context, **await thread_context(parent)})


@require_POST
@workspace_view
async def reply_view(request: WorkspaceRequest, conversation_id: str, message_ts: str) -> HttpResponse:
    """Post a reply. Returns the reply, plus the parent's updated summary out of band."""
    conversation = await get_conversation(request, conversation_id)
    parent = await get_message(conversation, message_ts, top_level_only=True)
    if refusal := write_refusal(conversation):
        return refusal
    if parent.deleted_at:
        return HttpResponseForbidden("This message was deleted.")
    form = MessageForm(request.POST)
    uploads = await pending(request, conversation)
    if not form.is_valid() or not (form.cleaned_data["body"] or uploads):
        return HttpResponseBadRequest()
    reply = await Message.objects.acreate(
        conversation=conversation, author=request.member, body=form.cleaned_data["body"], parent=parent
    )
    reply.conversation = conversation
    await attach_to_message(uploads, reply)
    await embeds.sync(reply, conversation)
    publish(request, "message.created", reply, await record_message(reply, conversation))
    await decorate_one(reply)
    await decorate_one(parent)
    context = {"workspace": request.workspace, "conversation": conversation, "member": request.member}
    return render(request, "chat/thread.html#reply_created", {**context, "replies": [reply], "parent": parent})


# Messages ------------------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
@workspace_view
async def messages_view(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """
    GET ?before=<id>: an older page of history.
    GET ?after=<id>: messages missed while the live connection was down.
    POST: send a message.
    """
    conversation = await get_conversation(request, conversation_id)
    context = {"workspace": request.workspace, "conversation": conversation, "member": request.member}

    if request.method == "GET":
        try:
            if "after" in request.GET:
                messages = await load_after(conversation, int(request.GET["after"]))
                return render(request, "chat/conversation.html#message_list", {**context, "messages": messages})
            before_id = int(request.GET["before"])
        except (KeyError, ValueError):
            return HttpResponseBadRequest("Pass a message id as `before` or `after`.")
        messages, has_more = await load_page(conversation, before_id=before_id)
        return render(request, "chat/conversation.html#history", {**context, "messages": messages, "has_more": has_more})

    if refusal := write_refusal(conversation):
        return refusal
    form = MessageForm(request.POST)
    uploads = await pending(request, conversation)
    if not form.is_valid() or not (form.cleaned_data["body"] or uploads):
        return HttpResponseBadRequest()
    message = await Message.objects.acreate(
        conversation=conversation, author=request.member, body=form.cleaned_data["body"]
    )
    message.conversation = conversation
    await attach_to_message(uploads, message)
    await embeds.sync(message, conversation)
    await mark_read(request.member, conversation)
    publish(request, "message.created", message, await record_message(message, conversation))
    await decorate_one(message)
    response = render(request, "chat/conversation.html#message_list", {**context, "messages": [message]})
    if not conversation.is_channel and await request.session.aget(SIDEBAR_TAB_KEY) == "dms":
        # Refresh the DMs tab's preview of this conversation. Live events skip the sender's page.
        response.content += (await render_dm_lists(request, request.member, conversation, panel_only=True)).encode()
    return response


def render_message(request, message: Message, conversation: Conversation, member: Member, **flags) -> HttpResponse:
    # A message rendered on its own never repeats its day divider.
    message.day_label = None
    return render(
        request,
        "chat/message.html",
        {"message": message, "conversation": conversation, "member": member, "in_thread": bool(message.parent_id), **flags},
    )


@workspace_view
async def message_view(request: WorkspaceRequest, conversation_id: str, message_ts: str) -> HttpResponse:
    """
    A message's permalink, Slack's shape: /<conversation>/p<ts>/. Visiting it jumps to the
    message (in its thread, for a reply). Over htmx, the message as shown in the list (to
    cancel an edit).
    """
    conversation = await get_conversation(request, conversation_id)
    message = await get_message(conversation, message_ts)
    if not request.htmx:
        return redirect(message_url(message, conversation))
    await decorate_one(message)
    return render_message(request, message, conversation, request.member)


@require_http_methods(["GET", "POST"])
@workspace_view
async def message_edit(request: WorkspaceRequest, conversation_id: str, message_ts: str) -> HttpResponse:
    """GET: the message with an inline edit form. POST: save the new body."""
    conversation = await get_conversation(request, conversation_id)
    message = await get_message(conversation, message_ts)
    if not can(request.member, Action.EDIT_MESSAGE, message) or conversation.archived_at:
        return HttpResponseForbidden("You can only edit your own messages.")

    if request.method == "POST":
        form = MessageForm(request.POST)
        if not form.is_valid() or not (form.cleaned_data["body"] or await message.uploads.aexists()):
            return HttpResponseBadRequest()
        if form.cleaned_data["body"] != message.body:
            message.body = form.cleaned_data["body"]
            message.edited_at = timezone.now()
            await message.asave(update_fields=["body", "edited_at"])
            await embeds.sync(message, conversation)
            publish(request, "message.updated", message)
        await decorate_one(message)
        return render_message(request, message, conversation, request.member)

    await decorate_one(message)
    return render_message(request, message, conversation, request.member, editing=True)


@require_POST
@workspace_view
async def message_delete(request: WorkspaceRequest, conversation_id: str, message_ts: str) -> HttpResponse:
    """Delete outright, or leave a placeholder if the message has thread replies."""
    conversation = await get_conversation(request, conversation_id)
    message = await get_message(conversation, message_ts)
    if not can(request.member, Action.DELETE_MESSAGE, message) or conversation.archived_at:
        return HttpResponseForbidden("You can't delete this message.")

    if not message.parent_id and await message.replies.aexists():
        message.body, message.deleted_at = "", timezone.now()
        await message.asave(update_fields=["body", "deleted_at"])
        await message.uploads.all().adelete()
        await message.embeds.all().adelete()
        publish(request, "message.updated", message)
        await decorate_one(message)
        return render_message(request, message, conversation, request.member)

    publish(request, "message.deleted", message)
    await message.adelete()
    if message.parent_id:
        # Removing a reply changes its parent's summary in the main list.
        parent = await get_message(conversation, message.parent.ts)
        await decorate_one(parent)
        context = {"workspace": request.workspace, "conversation": conversation, "member": request.member}
        return render(request, "chat/thread.html#summary", {**context, "parent": parent, "oob": True})
    return reswap(HttpResponse(), "delete")


# Channels ------------------------------------------------------------------------------------


@require_POST
@workspace_view
async def join_view(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    conversation = await get_conversation(request, conversation_id)
    if conversation.is_private and not can(request.member, Action.VIEW_PRIVATE_CHANNEL, conversation):
        return HttpResponseForbidden("Private channels are join-by-invitation: ask a member to add you.")
    if conversation.is_channel and not conversation.archived_at:
        await ConversationMember.objects.aget_or_create(conversation=conversation, member=request.member)
    return redirect(conversation)


@require_POST
@workspace_view
async def leave_view(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    conversation = await get_conversation(request, conversation_id)
    if not conversation.is_channel or conversation.name == GENERAL_CHANNEL:
        return HttpResponseForbidden("You can't leave #general or a DM.")
    if conversation.is_private and await conversation.memberships.acount() <= 1:
        # Nobody could ever get back in. Archive or delete it instead.
        return HttpResponseForbidden("You're the last member of this private channel.")
    await ConversationMember.objects.filter(conversation=conversation, member=request.member).adelete()
    return redirect(await get_general(request))


def visible_channels(member: Member) -> Q:
    """Which channels a member sees listed (with a `joined` annotation): public ones and their own private ones, or every one for admins."""
    return Q() if can(member, Action.VIEW_PRIVATE_CHANNEL) else Q(is_private=False) | Q(joined__isnull=False)


@workspace_view
async def channel_browse(request: WorkspaceRequest) -> HttpResponse:
    """A modal listing every channel in the workspace, joined or not (htmx only)."""
    if not request.htmx:
        return redirect("chat:workspace_home", slug=request.workspace.slug)
    joined = ConversationMember.objects.filter(conversation=OuterRef("pk"), member=request.member)
    channels = [
        c
        async for c in Conversation.objects.select_related("workspace")
        .filter(workspace=request.workspace, kind=Conversation.Kind.CHANNEL)
        .annotate(member_count=Count("memberships"), joined=Subquery(joined.values("pk")[:1]))
        .filter(visible_channels(request.member))
        .order_by(F("archived_at").asc(nulls_first=True), "name")
    ]
    return render(request, "chat/channel_browse.html", {"workspace": request.workspace, "channels": channels})


@workspace_view
async def channel_new(request: WorkspaceRequest) -> HttpResponse:
    """A modal form (htmx only). On success the browser is redirected to the new channel."""
    if not request.htmx:
        return redirect("chat:workspace_home", slug=request.workspace.slug)
    form = ChannelForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        name = form.cleaned_data["name"]
        taken = Conversation.objects.filter(workspace=request.workspace, kind=Conversation.Kind.CHANNEL, name=name)
        if not await taken.aexists():
            try:
                channel = await sync_to_async(create_channel)(
                    workspace=request.workspace,
                    creator=request.member,
                    name=name,
                    description=form.cleaned_data["description"],
                    is_private=form.cleaned_data["is_private"],
                )
            except IntegrityError:
                pass  # Created by someone else in the meantime.
            else:
                channel.workspace = request.workspace
                return HttpResponseClientRedirect(channel.get_absolute_url())
        form.add_error("name", f"#{name} already exists.")
    # The whole dialog on GET; only the form when re-rendering errors into the open dialog.
    template = "chat/channel_new.html#form" if request.method == "POST" else "chat/channel_new.html"
    return render(request, template, {"form": form, "workspace": request.workspace})


@require_POST
@workspace_view
async def channel_archive(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """Toggle archived. Archived channels are read-only and leave everyone's sidebar."""
    channel = await get_conversation(request, conversation_id)
    if not can(request.member, Action.ARCHIVE_CHANNEL, channel):
        return HttpResponseForbidden("You can't archive this channel.")
    channel.archived_at = None if channel.archived_at else timezone.now()
    await channel.asave(update_fields=["archived_at"])
    return redirect(channel)  # Posted as a plain form, from the details modal or the archived banner.


@require_POST
@workspace_view
async def channel_delete(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """Delete a channel with all its messages. The form asks for the channel name to confirm."""
    channel = await get_conversation(request, conversation_id)
    if not can(request.member, Action.DELETE_CHANNEL, channel):
        return HttpResponseForbidden("You can't delete this channel.")
    if request.POST.get("confirm", "").strip().lstrip("#") != channel.name:
        return HttpResponseBadRequest("Type the channel name to confirm.")
    await channel.adelete()
    return redirect(await get_general(request))


# Channel details ------------------------------------------------------------------------------
# One modal with About, Members and Settings tabs (chat/channel_details.html). Switching tabs
# re-renders the modal's contents (#channel-details) inside the open dialog.

DETAILS_TABS = ("about", "members", "settings")


async def channel_or_404(request: WorkspaceRequest, conversation_id: str) -> Conversation:
    channel = await get_conversation(request, conversation_id)
    if not channel.is_channel:
        raise Http404
    return channel


async def details_context(request: WorkspaceRequest, channel: Conversation, tab: str, *, adding: bool = False) -> dict:
    member = request.member
    allowed = {
        "edit": can(member, Action.EDIT_CHANNEL, channel),
        "privacy": can(member, Action.CHANGE_PRIVACY, channel),
        "archive": can(member, Action.ARCHIVE_CHANNEL, channel),
        "delete": can(member, Action.DELETE_CHANNEL, channel),
        "remove": can(member, Action.REMOVE_FROM_CHANNEL, channel) and not channel.archived_at,
    }
    show_settings = allowed["privacy"] or allowed["archive"] or allowed["delete"]
    if tab not in DETAILS_TABS or (tab == "settings" and not show_settings):
        tab = "about"
    members = [
        cm.member
        async for cm in channel.memberships.select_related("member").order_by("-member__kind", "member__display_name")
    ]
    can_add = channel.is_member and not channel.archived_at
    addable = []
    if tab == "members" and adding and can_add:
        addable = [
            m
            async for m in request.workspace.members.filter(deactivated_at=None)
            .exclude(conversation_memberships__conversation=channel)
            .order_by("-kind", "display_name")
        ]
    return {
        "workspace": request.workspace,
        "channel": channel,
        "member": member,
        "tab": tab,
        "allowed": allowed,
        "show_settings": show_settings,
        "members": members,
        "can_add": can_add,
        "adding": adding and can_add,
        "addable": addable,
        "can_leave": channel.is_member
        and channel.name != GENERAL_CHANNEL
        and not (channel.is_private and len(members) <= 1),
    }


def render_details(request, context: dict) -> HttpResponse:
    # A tab switch (or an add or remove) replaces the open modal's contents, not the dialog.
    template = "chat/channel_details.html#panel" if request.htmx.target == "channel-details" else "chat/channel_details.html"
    return render(request, template, context)


@workspace_view
async def channel_details(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """The channel details modal (htmx only). `?tab=about|members|settings`, `&add=1` to add people."""
    if not request.htmx:
        return redirect("chat:workspace_home", slug=request.workspace.slug)
    channel = await channel_or_404(request, conversation_id)
    context = await details_context(
        request, channel, request.GET.get("tab", "about"), adding=request.GET.get("add") == "1"
    )
    return render_details(request, context)


@require_http_methods(["GET", "POST"])
@workspace_view
async def channel_field(request: WorkspaceRequest, conversation_id: str, field: str) -> HttpResponse:
    """
    Edit the channel's name, topic or description in place, in the About tab (htmx only).
    GET: the field's form (`?show=1`: its display row, to cancel). POST: save, then return the
    row, plus the updated header and sidebar entry out of band.
    """
    if field not in CHANNEL_FIELDS or not request.htmx:
        raise Http404
    channel = await channel_or_404(request, conversation_id)
    editable = can(request.member, Action.EDIT_CHANNEL, channel) and not (
        field == "name" and channel.name == GENERAL_CHANNEL
    )
    context = {"workspace": request.workspace, "channel": channel, "member": request.member, "field": field}
    if request.method == "GET" and request.GET.get("show"):
        return render(request, "chat/channel_details.html#about_row", {**context, "allowed": {"edit": editable}})
    if not editable:
        return HttpResponseForbidden("Only the channel's creator and admins can change it.")

    form = ChannelFieldForm(request.POST or None, channel=channel, field=field)
    if request.method == "POST" and form.is_valid():
        value = form.cleaned_data[field]
        taken = (
            field == "name"
            and await Conversation.objects.filter(
                workspace=request.workspace, kind=Conversation.Kind.CHANNEL, name=value
            )
            .exclude(pk=channel.pk)
            .aexists()
        )
        if taken:
            form.add_error(field, f"#{value} already exists.")
        else:
            setattr(channel, field, value)
            await channel.asave(update_fields=[field])
            return render(
                request, "chat/channel_details.html#field_saved", {**context, "allowed": {"edit": True}, "oob": True}
            )
    return render(request, "chat/channel_details.html#about_form", {**context, "form": form})


@require_POST
@workspace_view
async def channel_privacy(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """
    `private=1` makes the channel private: only its current members keep access. `private=0`
    makes it public, which shows its whole history to everyone in the workspace.
    """
    channel = await channel_or_404(request, conversation_id)
    if not can(request.member, Action.CHANGE_PRIVACY, channel):
        return HttpResponseForbidden("You can't change this channel.")
    make_private = request.POST.get("private") == "1"
    if make_private and not channel.is_member:
        return HttpResponseForbidden("Join the channel first, or you'd lose access to it.")
    if channel.is_private != make_private:
        channel.is_private = make_private
        await channel.asave(update_fields=["is_private"])
    if request.htmx:
        return HttpResponseClientRedirect(channel.get_absolute_url())
    return redirect(channel)


@require_POST
@workspace_view
async def channel_add(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """Add a workspace member to the channel. Only the channel's own members can add people."""
    channel = await channel_or_404(request, conversation_id)
    if refusal := write_refusal(channel):
        return refusal
    try:
        target = await request.workspace.members.aget(pk=int(request.POST.get("member", "")), deactivated_at=None)
    except (ValueError, Member.DoesNotExist):
        return HttpResponseBadRequest("Unknown member.")
    await ConversationMember.objects.aget_or_create(conversation=channel, member=target)
    return render_details(request, await details_context(request, channel, "members", adding=True))


@require_POST
@workspace_view
async def channel_remove(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """Remove someone from the channel (its creator and admins). To remove yourself, leave."""
    channel = await channel_or_404(request, conversation_id)
    if not can(request.member, Action.REMOVE_FROM_CHANNEL, channel) or channel.archived_at:
        return HttpResponseForbidden("Only the channel's creator and admins can remove people.")
    try:
        target_id = int(request.POST.get("member", ""))
    except ValueError:
        return HttpResponseBadRequest("Unknown member.")
    if target_id == request.member.pk:
        return HttpResponseBadRequest("Leave the channel instead.")
    await ConversationMember.objects.filter(conversation=channel, member_id=target_id).adelete()
    return render_details(request, await details_context(request, channel, "members"))


# Reactions -----------------------------------------------------------------------------------


@require_POST
@workspace_view
async def react_view(request: WorkspaceRequest, conversation_id: str, message_ts: str) -> HttpResponse:
    """Toggle the member's `emoji` reaction on a message. Returns the message's reaction bar."""
    conversation = await get_conversation(request, conversation_id)
    message = await get_message(conversation, message_ts)
    if refusal := write_refusal(conversation):
        return refusal
    if message.deleted_at:
        return HttpResponseForbidden("This message was deleted.")
    emoji = request.POST.get("emoji", "")
    if not is_emoji(emoji):
        return HttpResponseBadRequest("Unsupported emoji.")
    removed, _ = await Reaction.objects.filter(message=message, member=request.member, emoji=emoji).adelete()
    added = False
    if not removed:
        try:
            await Reaction.objects.acreate(message=message, member=request.member, emoji=emoji)
            added = True
        except IntegrityError:
            pass  # A double click raced with itself; the reaction exists either way.
    activity_for = await record_reaction(message, request.member, emoji, added) if removed or added else frozenset()
    publish(request, "reaction.changed", message, activity_for)
    await attach_reactions([message])
    return render(
        request,
        "chat/reactions.html",
        {"message": message, "conversation": conversation, "member": request.member},
    )


# DMs -----------------------------------------------------------------------------------------


@workspace_view
async def member_picker(request: WorkspaceRequest) -> HttpResponse:
    """A modal listing everyone in the workspace, humans and agents, to start a DM (htmx only)."""
    if not request.htmx:
        return redirect("chat:workspace_home", slug=request.workspace.slug)
    members = [m async for m in request.workspace.members.filter(deactivated_at=None).order_by("-kind", "display_name")]
    return render(
        request,
        "chat/member_picker.html",
        {"workspace": request.workspace, "member": request.member, "members": members},
    )


@require_POST
@workspace_view
async def dm_start(request: WorkspaceRequest) -> HttpResponse:
    """Open (creating if needed) the DM with `member` from the POST data."""
    try:
        other = await request.workspace.members.aget(pk=int(request.POST.get("member", "")), deactivated_at=None)
    except (ValueError, Member.DoesNotExist):
        return HttpResponseBadRequest("Unknown member.")
    dm = await sync_to_async(get_or_create_dm)(request.member, other)
    dm.workspace = request.workspace
    return redirect(dm)


@workspace_view
async def dms_home(request: WorkspaceRequest) -> HttpResponse:
    """The rail's DMs tab: the sidebar lists DMs. Opens the most recent DM, if there is one."""
    await request.session.aset(SIDEBAR_TAB_KEY, "dms")
    dms = await sidebar_conversations(request.member, Conversation.Kind.DM)
    if dms:
        return redirect(dms[0])
    context = await shell_context(request)
    return render(request, "chat/dms_empty.html", context)


@workspace_view
async def mention_candidates(request: WorkspaceRequest) -> HttpResponse:
    """Everyone who can be @mentioned, for the composer's suggestions (theme/static/js/editor.js)."""
    members = [
        {
            "id": m.pk,
            "name": m.display_name,
            "title": m.title,
            "agent": m.is_agent,
            "initials": m.initials,
            "color": m.avatar_color,
        }
        async for m in request.workspace.members.filter(deactivated_at=None).order_by("display_name")
    ]
    return JsonResponse(members, safe=False)


@workspace_view
async def channel_candidates(request: WorkspaceRequest) -> HttpResponse:
    """The channels "#" suggests in the composer (theme/static/js/editor.js): public ones and the private ones you're in."""
    mine = ConversationMember.objects.filter(member=request.member).values("conversation_id")
    qs = (
        Conversation.objects.filter(workspace=request.workspace, kind=Conversation.Kind.CHANNEL, archived_at=None)
        .filter(Q() if can(request.member, Action.VIEW_PRIVATE_CHANNEL) else Q(is_private=False) | Q(pk__in=mine))
        .order_by("name")
    )
    channels = [{"id": c.public_id, "name": c.name, "private": c.is_private, "topic": c.topic} async for c in qs]
    return JsonResponse(channels, safe=False)


# Activity ------------------------------------------------------------------------------------


@workspace_view
async def activity_home(request: WorkspaceRequest) -> HttpResponse:
    """The rail's Activity tab: the sidebar lists activity, the main pane keeps the last conversation."""
    await request.session.aset(SIDEBAR_TAB_KEY, "activity")
    return await workspace_home.__wrapped__(request)


@workspace_view
async def activity_open(request: WorkspaceRequest, activity_id: int) -> HttpResponse:
    """Mark one activity read and jump to its message."""
    activity = (
        await Activity.objects.select_related("message__parent", "conversation__workspace")
        .filter(pk=activity_id, recipient=request.member)
        .afirst()
    )
    if activity is None:
        raise Http404
    if activity.read_at is None:
        activity.read_at = timezone.now()
        await activity.asave(update_fields=["read_at"])
    return redirect(message_url(activity.message, activity.conversation))


@require_POST
@workspace_view
async def activity_read_all(request: WorkspaceRequest) -> HttpResponse:
    await Activity.objects.filter(recipient=request.member, read_at=None).aupdate(read_at=timezone.now())
    context = {"workspace": request.workspace, "member": request.member, "activity": await activity_feed(request.member)}
    html = render_to_string("chat/shell.html#activity_list", context, request)
    html += render_to_string("chat/shell.html#rail_badges", {**context, "oob": True, **await rail_counts(request.member)}, request)
    return HttpResponse(html)


@require_POST
@workspace_view
async def notify_view(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """Set the member's notification preference for a channel (`level`: all, mentions or mute)."""
    conversation = await get_conversation(request, conversation_id)
    level = request.POST.get("level", "")
    if level not in ConversationMember.Notify.values or not conversation.is_channel:
        return HttpResponseBadRequest("Unknown notification level.")
    updated = await ConversationMember.objects.filter(conversation=conversation, member=request.member).aupdate(notify=level)
    if not updated:
        return HttpResponseForbidden("Join the channel first.")
    conversation.notify = level
    conversation.notify_label = ConversationMember.Notify(level).label
    context = {
        "workspace": request.workspace,
        "conversation": conversation,
        "member": request.member,
        "notify_choices": ConversationMember.Notify.choices,
    }
    # From the header's bell menu, the menu itself is the target. From a right-click menu, it's
    # only updated (out of band) if that channel is the one open.
    from_menu = request.POST.get("from") == "menu"
    current = await current_conversation(request)
    html = ""
    if not from_menu or (current and current.pk == conversation.pk):
        html += render_to_string("chat/conversation_header.html#notify_menu", {**context, "oob": from_menu}, request)
    if await request.session.aget(SIDEBAR_TAB_KEY, "home") == "home":  # Only Home lists channels.
        html += await render_sidebar_channel(request, request.member, conversation, current)
    return HttpResponse(html)


@workspace_view
async def live_refresh(request: WorkspaceRequest) -> HttpResponse:
    """
    Everything outside the open conversation that live events keep current, out of band: the
    rail's badges, the Home sidebar, the DMs tab and the Activity tab. A tab that was
    disconnected while hidden fetches this when it reconnects (tether.js, `live.catchUp`).
    """
    if not request.htmx:
        raise Http404
    member, current = request.member, await current_conversation(request)
    dms = await sidebar_conversations(member, Conversation.Kind.DM)
    context = {"workspace": request.workspace, "member": member, "current": current, "dms": dms, "oob": True}
    html = render_to_string("chat/shell.html#rail_badges", {**context, **await rail_counts(member)}, request)
    html += await render_home_nav(request, member, current, dms=dms, oob=True)
    html += render_to_string("chat/shell.html#dm_panel", context, request)
    html += render_to_string("chat/shell.html#activity_list", {**context, "activity": await activity_feed(member)}, request)
    return HttpResponse(html)


# Sidebar sections ----------------------------------------------------------------------------


async def current_conversation(request: WorkspaceRequest) -> Conversation | None:
    """The conversation open on the page making an htmx request, from HX-Current-URL."""
    url = request.htmx.current_url_abs_path or ""
    parts = [p for p in url.split("?")[0].split("/") if p]
    if len(parts) >= 3 and parts[0] == "w":
        return await Conversation.objects.filter(workspace=request.workspace, public_id=parts[2]).afirst()
    return None


async def home_nav_response(request: WorkspaceRequest) -> HttpResponse:
    return HttpResponse(await render_home_nav(request, request.member, await current_conversation(request)))


@workspace_view
async def section_form(request: WorkspaceRequest, section_id: int | None = None) -> HttpResponse:
    """
    Modal (htmx only): create a section, or rename `section_id`. Saving replaces the sidebar
    out of band and closes the modal.
    """
    if not request.htmx:
        return redirect(request.workspace)
    section = None
    if section_id is not None:
        section = await SidebarSection.objects.filter(pk=section_id, member=request.member).afirst()
        if section is None:
            raise Http404
    error = ""
    name = request.POST.get("name", section.name if section else "").strip()
    if request.method == "POST":
        if not name or len(name) > 80:
            error = "Give the section a name of up to 80 characters."
        else:
            if section is None:
                count = await SidebarSection.objects.filter(member=request.member).acount()
                await SidebarSection.objects.acreate(member=request.member, name=name, position=count)
            else:
                section.name = name
                await section.asave(update_fields=["name"])
            nav = await render_home_nav(request, request.member, await current_conversation(request), oob=True)
            return trigger_client_event(HttpResponse(nav), "tether:close-modal")
    template = "chat/section_form.html#form" if request.method == "POST" else "chat/section_form.html"
    return render(request, template, {"workspace": request.workspace, "section": section, "name": name, "error": error})


@require_POST
@workspace_view
async def section_action(request: WorkspaceRequest, section_id: int) -> HttpResponse:
    """`action`: up, down or delete (its conversations go back to Channels and Direct messages)."""
    sections = [s async for s in SidebarSection.objects.filter(member=request.member)]
    index = next((i for i, s in enumerate(sections) if s.pk == section_id), None)
    if index is None:
        raise Http404
    action = request.POST.get("action")
    if action == "delete":
        await sections.pop(index).adelete()
    elif action in ("up", "down"):
        other = index - 1 if action == "up" else index + 1
        if 0 <= other < len(sections):
            sections[index], sections[other] = sections[other], sections[index]
    else:
        return HttpResponseBadRequest("Unknown action.")
    for position, section in enumerate(sections):
        if section.position != position:
            section.position = position
            await section.asave(update_fields=["position"])
    return await home_nav_response(request)


@require_POST
@workspace_view
async def move_to_section(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """Put a conversation in one of the member's sections (`section`), or back in its default (empty)."""
    conversation = await get_conversation(request, conversation_id)
    section = None
    if raw := request.POST.get("section"):
        try:
            section = await SidebarSection.objects.filter(pk=int(raw), member=request.member).afirst()
        except ValueError:
            section = None
        if section is None:
            return HttpResponseBadRequest("Unknown section.")
    updated = await ConversationMember.objects.filter(conversation=conversation, member=request.member).aupdate(section=section)
    if not updated:
        return HttpResponseForbidden("It's not in your sidebar.")
    return await home_nav_response(request)


# Right-click menus ---------------------------------------------------------------------------
# tether.js fetches these when you right-click a [data-context-menu] element and shows them at
# the pointer (chat/menus.html). They're built on the server so they follow permissions.


@workspace_view
async def conversation_menu(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """A sidebar channel's or DM's menu (htmx only)."""
    if not request.htmx:
        raise Http404
    conversation = await get_conversation(request, conversation_id)
    membership = await ConversationMember.objects.filter(conversation=conversation, member=request.member).afirst()
    conversation.notify = membership.notify if membership else None
    context = {
        "workspace": request.workspace,
        "member": request.member,
        "conversation": conversation,
        "membership": membership,
        "sections": [s async for s in SidebarSection.objects.filter(member=request.member)],
        "notify_choices": ConversationMember.Notify.choices,
        "link": request.build_absolute_uri(conversation.get_absolute_url()),
        "can_leave": conversation.is_channel
        and membership is not None
        and conversation.name != GENERAL_CHANNEL
        and not (conversation.is_private and await conversation.memberships.acount() <= 1),
    }
    return render(request, "chat/menus.html#conversation", context)


@workspace_view
async def message_menu(request: WorkspaceRequest, conversation_id: str, message_ts: str) -> HttpResponse:
    """A message's menu (htmx only)."""
    if not request.htmx:
        raise Http404
    conversation = await get_conversation(request, conversation_id)
    message = await decorate_one(await get_message(conversation, message_ts))
    context = {
        "workspace": request.workspace,
        "member": request.member,
        "conversation": conversation,
        "message": message,
        "link": request.build_absolute_uri(permalink(message, conversation)),
        "text": markdown_preview(message.body, message.mention_map, message.channel_map, message.conversation_id, request.member.pk) if not message.deleted_at else "",
        "writable": conversation.is_member and not conversation.archived_at and not message.deleted_at,
    }
    return render(request, "chat/menus.html#message", context)


# Quick switcher ------------------------------------------------------------------------------


@workspace_view
async def switcher(request: WorkspaceRequest) -> HttpResponse:
    """
    The top bar's search (htmx only): jump to a channel or a person. Lists the channels the
    member can read (not archived) and everyone they can DM, filtered as you type in the browser.
    """
    if not request.htmx:
        return redirect("chat:workspace_home", slug=request.workspace.slug)
    joined = ConversationMember.objects.filter(conversation=OuterRef("pk"), member=request.member)
    channels = [
        c
        async for c in Conversation.objects.select_related("workspace")
        .filter(workspace=request.workspace, kind=Conversation.Kind.CHANNEL, archived_at=None)
        .annotate(joined=Subquery(joined.values("pk")[:1]))
        .filter(visible_channels(request.member))
        .order_by(F("joined").asc(nulls_last=True), "name")
    ]
    members = [m async for m in request.workspace.members.filter(deactivated_at=None).order_by("-kind", "display_name")]
    return render(
        request,
        "chat/switcher.html",
        {"workspace": request.workspace, "member": request.member, "channels": channels, "members": members},
    )


# Live updates --------------------------------------------------------------------------------


@workspace_view
async def events_view(request: WorkspaceRequest) -> HttpResponse:
    """
    Server-sent events for one page: `?open=<conversation id>&client=<client id>`.

    Every event is named `oob` and carries HTML with hx-swap-oob attributes: new and changed
    messages for the open conversation, and unread markers for the member's other channels.
    """
    viewer = request.member
    client_id = request.GET.get("client")
    open_conversation = None
    if open_id := request.GET.get("open"):
        open_conversation = (
            await Conversation.objects.select_related("workspace")
            .filter(workspace=request.workspace, public_id=open_id)
            .afirst()
        )
        if open_conversation and not await can_read(viewer, open_conversation):
            open_conversation = None
        if open_conversation:
            # Rendered messages show reaction buttons only to members (re-checked on reload).
            open_conversation.is_member = await is_participant(viewer, open_conversation)
    # The middleware's timezone isn't guaranteed to be active while the stream is iterated.
    tz = timezone.get_current_timezone()

    async def stream():
        with hub.subscribe(request.workspace.pk, viewer.pk) as queue:
            yield ": connected\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=SSE_PING_SECONDS)
                except TimeoutError:
                    yield ": ping\n\n"  # Keeps proxies from closing an idle connection.
                    continue
                if client_id and event.origin == client_id:
                    continue
                if event.kind == "doc.updated":
                    if payload := await document_event_payload(event, viewer):
                        yield sse_message("doc", json.dumps(payload))
                    continue
                if event.kind == "tabs.changed":
                    if await document_event_payload(event, viewer):
                        yield sse_message("tabs", json.dumps(event.payload))
                    continue
                with timezone.override(tz):
                    html = await render_event(request, event, viewer, open_conversation)
                    extras, note = await render_extras(request, event, viewer, open_conversation)
                if html + extras:
                    yield sse_message("oob", html + extras)
                if note:
                    yield sse_message("notify", json.dumps(note))

    response = StreamingHttpResponse(stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"  # Stops nginx from buffering the stream.
    return response


async def render_event(request, event: Event, viewer: Member, open_conversation: Conversation | None) -> str:
    is_open = open_conversation is not None and event.conversation_id == open_conversation.pk

    if event.kind == "message.deleted":
        if not is_open:
            return ""
        html = f'<div id="message-{event.message_id}" hx-swap-oob="delete"></div>'
        if event.parent_id:
            html += await render_summary(request, event.parent_id, open_conversation, viewer)
        return html

    message = (
        await Message.objects.select_related("author", "parent", "conversation__workspace")
        .filter(pk=event.message_id)
        .afirst()
    )
    if message is None:
        return ""
    conversation = open_conversation if is_open else message.conversation
    message.conversation = conversation
    context = {"workspace": conversation.workspace, "conversation": conversation, "member": viewer}

    if event.kind == "reaction.changed":
        if not is_open:
            return ""
        await attach_reactions([message])
        return render_to_string("chat/reactions.html", {**context, "message": message, "oob": True}, request)

    if message.parent_id:
        # Thread replies only matter to pages with the conversation open: they update the
        # parent's summary and, if that thread's pane is open, append to it. They never mark
        # anything unread.
        if not is_open:
            return ""
        await decorate_one(message)
        if event.kind == "message.created":
            replies = render_to_string("chat/thread.html#reply_list", {**context, "replies": [message]}, request)
            html = f'<div hx-swap-oob="beforeend:#thread-replies-{message.parent_id}">{replies}</div>'
            return html + await render_summary(request, message.parent_id, conversation, viewer)
        message.day_label = None
        return render_to_string("chat/message.html", {**context, "message": message, "oob": True, "in_thread": True}, request)

    if is_open:
        await decorate_one(message)
        if event.kind == "message.created":
            await mark_read(viewer, conversation)
            html = render_to_string("chat/conversation.html#message_list", {**context, "messages": [message]}, request)
            html = f'<div hx-swap-oob="beforeend:#messages">{html}</div>'
            if not conversation.is_channel:
                # The DMs tab previews the last message (dropped by tether.js if it isn't shown).
                html += await render_dm_lists(request, viewer, open_conversation, panel_only=True)
            return html
        message.day_label = None
        return render_to_string("chat/message.html", {**context, "message": message, "oob": True}, request)

    # Another conversation: update the sidebar, if the viewer is in it.
    if event.kind != "message.created" or not await is_participant(viewer, conversation):
        return ""
    if not conversation.is_channel:
        return await render_dm_lists(request, viewer, open_conversation)
    if message.author_id == viewer.pk or viewer.pk in event.activity_for:
        return ""  # Activity re-renders the entry with its badge (render_extras).
    return await render_sidebar_channel(request, viewer, conversation, open_conversation)


async def render_sidebar_channel(request, viewer: Member, conversation: Conversation, open_conversation) -> str:
    """The viewer's sidebar entry for a channel, out of band (unread state, mention badge)."""
    channels = await sidebar_conversations(viewer, Conversation.Kind.CHANNEL, only=conversation.pk)
    if not channels:
        return ""
    return render_to_string(
        "chat/shell.html#sidebar_channel",
        {"channel": channels[0], "current": open_conversation, "oob": True},
        request,
    )


async def render_extras(request, event: Event, viewer: Member, open_conversation) -> tuple[str, dict | None]:
    """
    What a new message or reaction changes for this viewer beyond the conversation itself:
    the rail's badges, the sidebar entry's mention badge, the Activity tab's list (each out of
    band, dropped by tether.js when not on the page), and a desktop notification.
    """
    if event.kind not in ("message.created", "reaction.changed"):
        return "", None
    message = await Message.objects.select_related("author", "parent", "conversation__workspace").filter(pk=event.message_id).afirst()
    if message is None:
        return "", None
    conversation = message.conversation
    got_activity = viewer.pk in event.activity_for
    their_dm = (
        event.kind == "message.created"
        and not conversation.is_channel
        and message.author_id != viewer.pk
        and str(viewer.pk) in conversation.dm_key.split(":")
    )
    html = ""
    if got_activity or their_dm:
        context = {"workspace": request.workspace, "oob": True, **await rail_counts(viewer)}
        html += render_to_string("chat/shell.html#rail_badges", context, request)
    if got_activity:
        is_open = open_conversation is not None and open_conversation.pk == conversation.pk
        if conversation.is_channel and not (is_open and not message.parent_id):
            html += await render_sidebar_channel(request, viewer, conversation, open_conversation)
        html += render_to_string(
            "chat/shell.html#activity_list",
            {"workspace": request.workspace, "member": viewer, "activity": await activity_feed(viewer), "oob": True},
            request,
        )
    note = await notification_for(event, viewer, message, conversation) if event.kind == "message.created" else None
    return html, note


async def render_dm_lists(request, viewer: Member, open_conversation, *, panel_only: bool = False) -> str:
    """
    Both DM lists, out of band: the Home sidebar's and the DMs tab's (only one is on the page;
    tether.js drops the other). Whole lists, because they re-sort by activity and a DM may be
    new to the viewer.
    """
    dms = await sidebar_conversations(viewer, Conversation.Kind.DM)
    context = {"workspace": request.workspace, "dms": dms, "current": open_conversation, "member": viewer, "oob": True}
    html = render_to_string("chat/shell.html#dm_panel", context, request)
    if not panel_only:
        html += await render_home_nav(request, viewer, open_conversation, dms=dms, oob=True)
    return html


async def render_home_nav(request, viewer: Member, current, *, dms=None, oob: bool = False) -> str:
    """The whole Home sidebar (#sidebar-nav): sections, channels and DMs."""
    dms = dms if dms is not None else await sidebar_conversations(viewer, Conversation.Kind.DM)
    channels = await sidebar_conversations(viewer, Conversation.Kind.CHANNEL)
    context = {
        "workspace": request.workspace,
        "member": viewer,
        "current": current,
        "oob": oob,
        **await sidebar_groups(viewer, channels, dms),
    }
    return render_to_string("chat/shell.html#home_nav", context, request)


async def render_summary(request, parent_id: int, conversation: Conversation, viewer: Member) -> str:
    parent = await conversation.messages.filter(pk=parent_id).afirst()
    if parent is None:
        return ""
    parent.conversation = conversation
    await attach_thread_summaries([parent])
    context = {"workspace": conversation.workspace, "conversation": conversation, "member": viewer}
    return render_to_string("chat/thread.html#summary", {**context, "parent": parent, "oob": True}, request)
