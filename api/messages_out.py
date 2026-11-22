"""
Messages as the API shows them: `serialize_messages(messages, viewer, base_url=…)`.

Batched: a fixed number of queries whatever the number of messages (the `attach_*` helpers
the web app uses, plus one for each of conversations, parents and authors that aren't loaded).
It doesn't read a request: pass the server's base URL (`https://host`) for absolute links. The
event payloads of section 11.3 use it too, so everything about "what viewer X sees of a
message" is decided here and in the helpers it calls:

- `mentions` and `channels` are lookup tables for `<@id>` and `<#C…>` (and plain `#name`) in the
  body. A private channel's name only appears for its members and admins (chat.links, chat.markdown).
- `links` are the Tether objects the body links to. A target in a private channel or DM shows its
  `title` only to those who may see it (`Card.hidden_for`).
- `files` and `embeds` carry API URLs (`/api/v1/files/{id}/content`, `/api/v1/embeds/{id}/image`)
  that check access again when fetched.

Messages must have `conversation` set (the services and `get_message` do); the rest is loaded
here when it's missing.
"""

from chat.links import Card
from chat.markdown import mentioned_channels
from chat.models import Conversation, Message
from django.urls import reverse
from ninja import Field, Schema

from workspaces.models import Member

API_PREFIX = "/api/v1"
PREVIEW_CHARS = 200


class AuthorOut(Schema):
    id: int
    name: str
    kind: str  # "human" or "agent"


class ReactionOut(Schema):
    emoji: str
    count: int
    members: list[int]


class FileOut(Schema):
    id: int
    name: str
    content_type: str
    size: int
    width: int | None = None
    height: int | None = None
    url: str


class EmbedImageOut(Schema):
    url: str
    width: int | None = None
    height: int | None = None


class EmbedOut(Schema):
    id: int
    url: str  # The link as written in the message.
    kind: str  # "page", "image" or "video"
    title: str
    description: str
    site_name: str
    image: EmbedImageOut | None = None  # Download URL of Tether's copy of the preview image.
    video_id: str = ""


class LinkOut(Schema):
    """A link to something in Tether. `title` is missing when the viewer may not see the target."""

    kind: str  # message, conversation, canvas, list, drawing, task, file, person
    id: str
    url: str
    title: str | None = None
    conversation: str | None = None  # For messages: the conversation's id.
    number: int | None = None  # For tasks.


class MessageOut(Schema):
    ts: str
    conversation: str = Field(description="The conversation's id (C… or D…).")
    author: AuthorOut
    body: str = Field(description="The stored Markdown, with <@id> and <#C…> mentions. Empty when `deleted`.")
    mentions: dict[str, str] = Field(description="Member id to display name, for the <@id> mentions in the body.")
    channels: dict[str, str] = Field(description="Channel id to name, for the <#C…> and #name channels the viewer may see.")
    thread_ts: str | None = Field(description="For a reply, the ts of the message it replies to.")
    reply_count: int
    latest_reply: str | None = Field(description="When the newest reply was posted, for a message with a thread.")
    reactions: list[ReactionOut]
    files: list[FileOut]
    embeds: list[EmbedOut]
    links: list[LinkOut]
    created_at: str
    edited_at: str | None
    deleted: bool = Field(description="A message with replies that was deleted stays as an empty placeholder.")
    permalink: str


def iso(value) -> str | None:
    return value.isoformat() if value else None


async def serialize_message(message: Message, viewer: Member, base_url: str = "") -> dict:
    return (await serialize_messages([message], viewer, base_url))[0]


async def serialize_messages(messages: list[Message], viewer: Member, base_url: str = "") -> list[dict]:
    """The API's JSON for each message (see `MessageOut`), in the same order, as `viewer` may see them."""
    messages = list(messages)
    if not messages:
        return []
    from chat.views import attach_details  # Late: chat.views imports a lot.

    await attach_details(messages)
    places = await _places(messages)
    parents = await _parent_ts(messages)
    authors = await _authors(messages)
    return [_one(m, viewer, base_url.rstrip("/"), places[m.conversation_id], parents.get(m.parent_id), authors[m.author_id]) for m in messages]


async def _places(messages: list[Message]) -> dict[int, tuple[str, str]]:
    """conversation pk -> (public id, workspace slug)."""
    rows = Conversation.objects.filter(pk__in={m.conversation_id for m in messages}).values_list("pk", "public_id", "workspace__slug")
    return {pk: (public_id, slug) async for pk, public_id, slug in rows}


async def _parent_ts(messages: list[Message]) -> dict[int, str]:
    wanted = {m.parent_id for m in messages if m.parent_id}
    known = {m.parent_id: m.parent.ts for m in messages if m.parent_id and Message.parent.is_cached(m)}
    missing = wanted - set(known)
    if missing:
        known |= {pk: ts async for pk, ts in Message.objects.filter(pk__in=missing).values_list("pk", "ts")}
    return known


async def _authors(messages: list[Message]) -> dict[int, Member]:
    authors = {m.author_id: m.author for m in messages if Message.author.is_cached(m)}
    missing = {m.author_id for m in messages} - set(authors)
    if missing:
        authors |= {a.pk: a async for a in Member.objects.filter(pk__in=missing)}
    return authors


def _one(m: Message, viewer: Member, base: str, place: tuple[str, str], thread_ts: str | None, author: Member) -> dict:
    conversation_id, slug = place
    deleted = m.deleted_at is not None
    summary = not m.parent_id
    return {
        "ts": m.ts,
        "conversation": conversation_id,
        "author": {"id": author.pk, "name": author.display_name, "kind": author.kind},
        "body": m.body,
        "mentions": {str(pk): m.mention_map[pk].display_name for pk in sorted(m.mention_ids) if pk in m.mention_map},
        "channels": _channels(m, viewer),
        "thread_ts": thread_ts,
        "reply_count": m.reply_count if summary else 0,
        "latest_reply": iso(m.last_reply_at) if summary else None,
        "reactions": [{"emoji": g["emoji"], "count": g["count"], "members": sorted(g["member_ids"])} for g in m.reaction_groups],
        "files": [_file(u, base) for u in m.attachments],
        "embeds": [_embed(e, base) for e in m.link_embeds],
        "links": [_link(c, viewer, base) for c in m.link_cards],
        "created_at": iso(m.created_at),
        "edited_at": iso(m.edited_at),
        "deleted": deleted,
        "permalink": base + reverse("chat:message", kwargs={"slug": slug, "conversation_id": conversation_id, "message_ts": m.ts}),
    }


def _channels(m: Message, viewer: Member) -> dict[str, str]:
    """Channels named in the body that the viewer may see named: public ones, and private ones to their members and admins."""
    refs = m.channel_map
    if not refs:
        return {}
    ids, names = mentioned_channels(m.body)
    found = [refs["ids"].get(i) for i in sorted(ids)] + [refs["names"].get(n) for n in sorted(names)]
    return {
        ref.public_id: ref.name
        for ref in found
        if ref is not None and (not ref.is_private or ref.pk == m.conversation_id or viewer.pk in ref.members)
    }


def file_url(upload_id: int, base: str = "") -> str:
    return f"{base}{API_PREFIX}/files/{upload_id}/content"


def _file(upload, base: str) -> dict:
    return {
        "id": upload.pk,
        "name": upload.name,
        "content_type": upload.content_type,
        "size": upload.size,
        "width": upload.width,
        "height": upload.height,
        "url": file_url(upload.pk, base),
    }


def _embed(embed, base: str) -> dict:
    preview = embed.preview
    image = None
    if preview.image:
        image = {"url": f"{base}{API_PREFIX}/embeds/{embed.pk}/image", "width": preview.image_width, "height": preview.image_height}
    return {
        "id": embed.pk,
        "url": embed.url,
        "kind": preview.kind,
        "title": preview.title,
        "description": preview.description,
        "site_name": preview.site_name,
        "image": image,
        "video_id": preview.video_id,
    }


def _link(card: Card, viewer: Member, base: str) -> dict:
    obj = card.obj
    link = {"kind": card.kind, "id": "", "url": base + card.url, "title": None, "conversation": None, "number": None}
    if card.kind == "document":
        link.update(kind=obj.kind, id=obj.public_id)
        title = obj.title
    elif card.kind == "task":
        link.update(id=obj.task_list.public_id, number=obj.number)
        title = getattr(obj, "title_text", obj.title)
    elif card.kind == "message":
        link.update(id=obj.ts, conversation=obj.conversation.public_id)
        title = obj.body[:PREVIEW_CHARS] if not obj.deleted_at else ""
    elif card.kind == "conversation":
        link.update(id=obj.public_id)
        title = obj.name if obj.is_channel else ", ".join(p.display_name for p in getattr(obj, "people", []))
    elif card.kind == "upload":
        link.update(kind="file", id=str(obj.pk))
        title = obj.name
    else:  # person
        link.update(id=str(obj.pk))
        title = obj.display_name
    if not card.hidden_for(viewer):
        link["title"] = title
    return link


def base_url(request) -> str:
    """`https://host` of a request, for the absolute links `serialize_messages` builds."""
    return f"{request.scheme}://{request.get_host()}"
