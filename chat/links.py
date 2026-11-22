"""
Cards for links to Tether itself in messages, the way Slack unfurls its own links: a message
(quoted, with its author), a channel or DM, a canvas, list or drawing, a task, a file, or a
person. Links elsewhere get link embeds instead (chat.embeds); these are never fetched, just
looked up.

A link is Tether's when its host is one this server answers to (`is_own_host`) and its path
resolves to one of the routes below, in the message's own workspace. Up to MAX_PER_MESSAGE
cards, in the order the links appear.

Who sees what: a card shows its target to everyone reading the message when they all may see
it (it's in the same conversation, a public channel, or belongs to the workspace). A target in
a private channel or a DM shows only to that conversation's members, and for private channels
to admins too (`Card.members`, checked per viewer when rendering: `hidden_for`); everyone else
sees what kind of thing it is ("A message in a private conversation"). Channel mentions work
the same way (`ChannelRef.members`).
"""

from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.db.models import Count, Prefetch, Q
from django.http.request import validate_host
from django.urls import Resolver404, resolve

from chat.markdown import link_hrefs
from chat.models import Canvas, Conversation, Drawing, Message, Task, TaskList, Upload
from workspaces.models import Member

MAX_PER_MESSAGE = 5
# What Django accepts when ALLOWED_HOSTS is empty in development.
LOCAL_HOSTS = [".localhost", "localhost", "127.0.0.1", "::1", "[::1]"]
DOCUMENTS = {"canvas": Canvas, "list": TaskList, "drawing": Drawing}


def is_own_host(hostname: str) -> bool:
    """`hostname` (no port) is this server's, per ALLOWED_HOSTS. An empty one is a relative link."""
    return not hostname or validate_host(hostname.lower(), settings.ALLOWED_HOSTS or LOCAL_HOSTS)


@dataclass
class Target:
    kind: str  # canvas, list, drawing, task, message, conversation, upload, person
    slug: str
    key: tuple  # What identifies it within the workspace.


@dataclass
class Card:
    kind: str
    obj: object
    url: str
    # The conversation the target is in (None: the workspace's). `hidden` when not everyone
    # reading the message may see it; then only `members` (of `place`) do.
    place: Conversation | None = None
    hidden: bool = False
    members: frozenset[int] = frozenset()
    extra: dict = field(default_factory=dict)

    def hidden_for(self, viewer) -> bool:
        return self.hidden and getattr(viewer, "pk", None) not in self.members


def parse(url: str) -> Target | None:
    """What a link to Tether points at, or None if it isn't one (or isn't one that has a card)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https", "") or not parts.path.startswith("/w/") or not is_own_host(parts.hostname or ""):
        return None
    if parts.scheme == "" and parts.netloc:
        return None
    try:
        match = resolve(parts.path)
    except Resolver404:
        return None
    kwargs, query = match.kwargs, parse_qs(parts.query)
    slug = kwargs.get("slug", "")

    def param(name: str) -> str:
        return query.get(name, [""])[0]

    name = match.view_name
    if name in ("chat:canvas", "chat:drawing", "chat:list"):
        kind = name.removeprefix("chat:")
        if kind == "list" and param("task").isdigit():
            return Target("task", slug, (kwargs["doc_id"], int(param("task"))))
        return Target(kind, slug, (kwargs["doc_id"],))
    if "pk" in kwargs and kwargs.get("kind") in ("canvas", "drawing"):  # Old numeric document links.
        return Target(kwargs["kind"], slug, (str(kwargs["pk"]),))
    if name == "chat:task":
        return Target("task", slug, (kwargs["doc_id"], kwargs["number"]))
    if name == "chat:message":
        return Target("message", slug, (kwargs["conversation_id"], kwargs["message_ts"]))
    if name == "chat:thread":
        return Target("message", slug, (kwargs["conversation_id"], param("reply") or kwargs["message_ts"]))
    if name == "chat:conversation":
        if param("message"):
            return Target("message", slug, (kwargs["conversation_id"], param("message")))
        return Target("conversation", slug, (kwargs["conversation_id"],))
    if name == "chat:upload":
        return Target("upload", slug, (kwargs["upload_id"],))
    if name in ("workspaces:profile", "workspaces:profile_card"):
        return Target("person", slug, (kwargs["member_id"],))
    return None


def readable_by_all(target: Conversation | None, here_id: int) -> bool:
    """Everyone who can read a message in conversation `here_id` can read `target` (None: the workspace's)."""
    return target is None or target.pk == here_id or (target.is_channel and not target.is_private)


async def attach_links(messages: list[Message]) -> None:
    """Set `link_cards` on each message: a Card per link to Tether, in order. A few queries per kind, for any number of messages."""
    for m in messages:
        m.link_cards = []
    if not messages:
        return
    workspaces = {
        pk: (workspace_id, slug)
        async for pk, workspace_id, slug in Conversation.objects.filter(pk__in={m.conversation_id for m in messages}).values_list(
            "pk", "workspace_id", "workspace__slug"
        )
    }
    found: dict[int, list[Target]] = {}
    wanted: dict[tuple[int, str], set[tuple]] = {}  # (workspace id, kind) -> keys
    for m in messages:
        workspace_id, slug = workspaces[m.conversation_id]
        targets = []
        for href in link_hrefs(m.body):
            target = parse(href)
            if target is None or target.slug != slug or any(t.kind == target.kind and t.key == target.key for t in targets):
                continue
            targets.append(target)
            wanted.setdefault((workspace_id, target.kind), set()).add(target.key)
            if len(targets) == MAX_PER_MESSAGE:
                break
        found[m.pk] = targets
    if not wanted:
        return

    loaded: dict[tuple[int, str, tuple], object] = {}
    for (workspace_id, kind), keys in wanted.items():
        async for key, obj in load(kind, workspace_id, keys):
            loaded[(workspace_id, kind, key)] = obj
    quoted = [obj for (_w, kind, _k), obj in loaded.items() if kind == "message"]
    tasks = [obj for (_w, kind, _k), obj in loaded.items() if kind == "task"]
    if quoted or tasks:
        from chat.markdown import preview
        from chat.views import attach_mentions, mention_members

        await attach_mentions(quoted)
        members = await mention_members([t.title for t in tasks], {m.conversation_id for m in messages})
        for t in tasks:
            t.title_text = preview(t.title, members)

    for m in messages:
        workspace_id, _slug = workspaces[m.conversation_id]
        for target in found[m.pk]:
            obj = loaded.get((workspace_id, target.kind, target.key))
            if obj is None or obj is m:
                continue
            card = make_card(target.kind, obj, m)
            if card is not None:
                card.hidden = not readable_by_all(card.place, m.conversation_id)
                m.link_cards.append(card)

    hidden = [c for m in messages for c in m.link_cards if c.hidden]
    if hidden:
        audiences = await audiences_of({c.place.pk: c.place for c in hidden}.values())
        for c in hidden:
            c.members = audiences.get(c.place.pk, frozenset())


async def audiences_of(conversations) -> dict[int, frozenset[int]]:
    """
    Who may see what's in each private channel or DM: its members, plus, for private channels,
    the workspace's admins (Action.VIEW_PRIVATE_CHANNEL). Two queries at most.
    """
    from chat.models import ConversationMember

    conversations = list(conversations)
    found: dict[int, set[int]] = {c.pk: set() for c in conversations}
    rows = ConversationMember.objects.filter(conversation_id__in=found).values_list("conversation_id", "member_id")
    async for conversation_id, member_id in rows:
        found[conversation_id].add(member_id)
    channels = [c for c in conversations if c.is_channel]
    if channels:
        admins = Member.objects.filter(
            workspace_id__in={c.workspace_id for c in channels}, role__in=[Member.Role.OWNER, Member.Role.ADMIN], deactivated_at=None
        )
        by_workspace: dict[int, set[int]] = {}
        async for workspace_id, pk in admins.values_list("workspace_id", "pk"):
            by_workspace.setdefault(workspace_id, set()).add(pk)
        for c in channels:
            found[c.pk] |= by_workspace.get(c.workspace_id, set())
    return {pk: frozenset(ids) for pk, ids in found.items()}


async def load(kind: str, workspace_id: int, keys: set[tuple]):
    """Yield (key, object) for the keys that exist in the workspace."""
    if kind in DOCUMENTS:
        ids = {k[0] for k in keys}
        legacy = [int(i) for i in ids if i.isdigit()]
        qs = DOCUMENTS[kind].objects.select_related("workspace", "conversation").filter(Q(public_id__in=ids) | Q(pk__in=legacy), workspace_id=workspace_id)
        async for doc in qs:
            doc.kind = kind
            for key in ((doc.public_id,), (str(doc.pk),)):
                if key in keys:
                    yield key, doc
    elif kind == "task":
        lists = {tl.public_id: tl async for tl in TaskList.objects.select_related("workspace", "conversation").filter(public_id__in={k[0] for k in keys}, workspace_id=workspace_id)}
        if not lists:
            return
        deps = Prefetch("depends_on", queryset=Task.objects.only("id", "done_at"), to_attr="deps")
        numbers = Q()
        for list_id, number in keys:
            if list_id in lists:
                numbers |= Q(task_list=lists[list_id], number=number)
        from chat.tasks import decorate, with_people

        async for task in with_people(Task.objects.filter(numbers)).prefetch_related(deps):
            task.task_list = next(tl for tl in lists.values() if tl.pk == task.task_list_id)
            yield (task.task_list.public_id, task.number), decorate(task)
    elif kind == "message":
        conversations = {k[0] for k in keys}
        qs = (
            Message.objects.select_related("author", "parent", "conversation__workspace")
            .filter(conversation__public_id__in=conversations, conversation__workspace_id=workspace_id, ts__in={k[1] for k in keys})
            .annotate(file_count=Count("uploads"))
        )
        async for message in qs:
            key = (message.conversation.public_id, message.ts)
            if key in keys:
                yield key, message
    elif kind == "conversation":
        qs = Conversation.objects.select_related("workspace").filter(public_id__in={k[0] for k in keys}, workspace_id=workspace_id)
        rows = [c async for c in qs.annotate(member_count=Count("memberships"))]
        ids = {int(pk) for c in rows if not c.is_channel for pk in c.dm_key.split(":")}
        people = {p.pk: p async for p in Member.objects.filter(pk__in=ids)} if ids else {}
        for c in rows:
            if not c.is_channel:
                c.people = [people[int(pk)] for pk in dict.fromkeys(c.dm_key.split(":")) if int(pk) in people]
            yield (c.public_id,), c
    elif kind == "upload":
        qs = Upload.objects.select_related("workspace", "message__conversation", "canvas__conversation").filter(
            pk__in={k[0] for k in keys}, workspace_id=workspace_id
        )
        async for upload in qs:
            yield (upload.pk,), upload
    elif kind == "person":
        async for person in Member.objects.select_related("workspace").filter(pk__in={k[0] for k in keys}, workspace_id=workspace_id):
            yield (person.pk,), person


def make_card(kind: str, obj, m: Message) -> Card | None:
    """The card for a loaded target, with `place` set (`hidden` and `members` are the caller's)."""
    from chat.notify import message_url

    if kind in DOCUMENTS:
        return Card("document", obj, obj.get_absolute_url(), place=obj.conversation)
    if kind == "task":
        return Card("task", obj, f"{obj.task_list.get_absolute_url()}?task={obj.number}", place=obj.task_list.conversation)
    if kind == "message":
        deleted = {"deleted": True} if obj.deleted_at and not obj.body else {}
        return Card("message", obj, message_url(obj, obj.conversation), place=obj.conversation, extra=deleted)
    if kind == "conversation":
        return Card("conversation", obj, obj.get_absolute_url(), place=obj)
    if kind == "upload":
        if obj.message_id == m.pk:
            return None  # Already shown as the message's attachment.
        if obj.message_id:
            place = obj.message.conversation
        elif obj.canvas_id:
            place = obj.canvas.conversation
        else:
            return None  # Not sent yet: only its uploader may see it.
        return Card("upload", obj, obj.get_absolute_url(), place=place)
    if kind == "person":
        from django.urls import reverse

        return Card("person", obj, reverse("workspaces:profile", kwargs={"slug": obj.workspace.slug, "member_id": obj.pk}))
    return None


async def load_channels(texts, workspace_id: int) -> dict | None:
    """
    The channels that `texts` name (`<#C…>` or `#name`), for chat.markdown.render's `channels`:
    {"ids": {public id: ChannelRef}, "names": {name: ChannelRef}}. One query; None if there
    are none to look up. Up to two more with private channels: their members and admins may see their names.
    """
    from chat.markdown import ChannelRef, mentioned_channels

    ids, names = set(), set()
    for text in texts:
        found_ids, found_names = mentioned_channels(text or "")
        ids |= found_ids
        names |= found_names
    if not ids and not names:
        return None
    qs = Conversation.objects.select_related("workspace").filter(
        Q(public_id__in=ids) | Q(name__in=names), workspace_id=workspace_id, kind=Conversation.Kind.CHANNEL
    )
    rows = [c async for c in qs]
    audiences = await audiences_of(c for c in rows if c.is_private)
    channels = {"ids": {}, "names": {}}
    for c in rows:
        ref = ChannelRef(
            pk=c.pk, public_id=c.public_id, name=c.name, url=c.get_absolute_url(), is_private=c.is_private, members=audiences.get(c.pk, frozenset())
        )
        channels["ids"][c.public_id] = ref
        channels["names"][c.name] = ref
    return channels
