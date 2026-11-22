"""
A conversation's tabs (canvases, drawings and lists pinned to its header, links, folders).

Anyone who can read the conversation can list its tabs; only its members change them, and not
while it's archived. Every change announces `tabs.changed` through `chat.events.emit`.

Functions that take a `conversation` accept the object (re-checked here, so a caller can't
skip the permission check) or its public id.
"""

from urllib.parse import urlsplit

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db.models import Max, Prefetch

from chat.access import can_read, is_participant
from chat.events import emit
from chat.models import Conversation, Tab
from chat.services.errors import Forbidden, Invalid, NotFound
from workspaces.models import Member

MAX_TABS = 50
MAX_TITLE = 200


# Conversations -------------------------------------------------------------------------------


async def readable_conversation(actor: Member, conversation: Conversation | str) -> Conversation:
    """The conversation with `is_member` set, or NotFound if the actor can't read it."""
    if isinstance(conversation, str):
        conversation = (
            await Conversation.objects.select_related("workspace", "created_by")
            .filter(workspace_id=actor.workspace_id, public_id=conversation)
            .afirst()
        )
    if conversation is None:
        raise NotFound("No such conversation.")
    conversation.is_member = await is_participant(actor, conversation)
    if not await can_read(actor, conversation, is_member=conversation.is_member):
        raise NotFound("No such conversation.")
    return conversation


async def member_conversation(actor: Member, conversation: Conversation | str, message: str) -> Conversation:
    """
    A conversation the actor is in and that isn't archived, for adding things to it. Forbidden
    (with `message`) rather than NotFound for one that doesn't exist, as the HTML views always did.
    """
    if isinstance(conversation, str):
        conversation = await Conversation.objects.select_related("workspace").filter(workspace_id=actor.workspace_id, public_id=conversation).afirst()
    if conversation is None or conversation.workspace_id != actor.workspace_id or conversation.archived_at:
        raise Forbidden(message, code="not_a_member")
    if not await is_participant(actor, conversation):
        raise Forbidden(message, code="not_a_member")
    conversation.is_member = True
    return conversation


async def editable_conversation(actor: Member, conversation: Conversation | str) -> Conversation:
    """Readable (else NotFound), and the actor is in it and it isn't archived (else Forbidden)."""
    conversation = await readable_conversation(actor, conversation)
    if not conversation.is_member or conversation.archived_at:
        raise Forbidden("Only members of the conversation can change its tabs.", code="not_a_member")
    return conversation


async def tabs_changed(conversation: Conversation, origin: str | None, actor: Member | None = None) -> None:
    """Tell open pages to re-fetch the tab bar."""
    await emit(
        conversation.workspace_id,
        "tabs.changed",
        conversation_id=conversation.pk,
        origin=origin,
        payload={"conversation": conversation.public_id},
        actor_id=actor.pk if actor else None,
    )


# Loading -------------------------------------------------------------------------------------


def with_targets(qs):
    return qs.select_related("canvas__workspace", "drawing__workspace", "list__workspace")


async def load_tabs(conversation: Conversation) -> list[Tab]:
    """The top-level tabs, in order, each with `children` (a folder's items) loaded."""
    items = Prefetch("items", queryset=with_targets(Tab.objects.all()), to_attr="children")
    return [t async for t in with_targets(conversation.tabs.filter(folder=None)).prefetch_related(items)]


async def list_tabs(*, actor: Member, conversation: Conversation | str) -> list[Tab]:
    """The conversation's top-level tabs (folders carry `children`). NotFound if unreadable."""
    return await load_tabs(await readable_conversation(actor, conversation))


async def get_tab(conversation: Conversation, tab_id: int) -> Tab:
    tab = await with_targets(Tab.objects.filter(conversation=conversation, pk=tab_id)).afirst()
    if tab is None:
        raise NotFound("No such tab.")
    return tab


async def get_folder(conversation: Conversation, folder_id: str | int | None) -> Tab | None:
    if not folder_id:
        return None
    try:
        return await Tab.objects.aget(conversation=conversation, pk=int(folder_id), kind=Tab.Kind.FOLDER)
    except (ValueError, Tab.DoesNotExist):
        raise NotFound("No such folder.") from None


async def next_position(conversation: Conversation, folder: Tab | None) -> int:
    top = await Tab.objects.filter(conversation=conversation, folder=folder).aaggregate(top=Max("position"))
    return 0 if top["top"] is None else top["top"] + 1


async def renumber(tabs: list[Tab]) -> None:
    for position, t in enumerate(tabs):
        if t.position != position:
            t.position = position
            await t.asave(update_fields=["position"])


# Cleaning ------------------------------------------------------------------------------------


def clean_url(url: str) -> str:
    """A web address as typed: https:// is assumed. Invalid unless it's http(s)."""
    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    try:
        URLValidator(schemes=["http", "https"])(url)
    except ValidationError:
        raise Invalid("Enter a web address, like https://example.com.", code="invalid_url") from None
    return url[:2000]


def clean_emoji(emoji: str) -> str:
    from chat.emoji import is_emoji

    return emoji if emoji and is_emoji(emoji) else ""


def link_title(title: str, url: str) -> str:
    return title.strip()[:MAX_TITLE] or urlsplit(url).netloc.removeprefix("www.")[:MAX_TITLE]


# Adding --------------------------------------------------------------------------------------


async def create_tab(actor: Member, conversation: Conversation, folder: Tab | None = None, **fields) -> Tab:
    """
    Add a tab at the end (of the folder, if given). The caller has checked the actor may; use
    the `add_*` and `pin_document` functions from outside. Invalid if there are too many tabs.
    """
    if await Tab.objects.filter(conversation=conversation).acount() >= MAX_TABS:
        raise Invalid(f"A conversation can have up to {MAX_TABS} tabs.", code="too_many_tabs")
    return await Tab.objects.acreate(
        conversation=conversation,
        folder=folder,
        position=await next_position(conversation, folder),
        created_by=actor,
        **fields,
    )


async def add_link(
    *, actor: Member, conversation: Conversation | str, url: str, title: str = "", emoji: str = "", folder_id: str | int | None = None, origin: str | None = None
) -> Tab:
    conversation = await editable_conversation(actor, conversation)
    url = clean_url(url)
    folder = await get_folder(conversation, folder_id)
    tab = await create_tab(actor, conversation, folder, kind=Tab.Kind.LINK, url=url, title=link_title(title, url), emoji=clean_emoji(emoji))
    await tabs_changed(conversation, origin, actor)
    return tab


async def add_folder(
    *, actor: Member, conversation: Conversation | str, title: str, folder_id: str | int | None = None, origin: str | None = None
) -> Tab:
    conversation = await editable_conversation(actor, conversation)
    title = title.strip()[:MAX_TITLE]
    if not title:
        raise Invalid("Give the folder a name.", code="title_required")
    if await get_folder(conversation, folder_id) is not None:
        raise Invalid("Folders can't go inside folders.", code="folder_in_folder")
    tab = await create_tab(actor, conversation, None, kind=Tab.Kind.FOLDER, title=title)
    await tabs_changed(conversation, origin, actor)
    return tab


async def add_document_tab(
    *, actor: Member, conversation: Conversation | str, kind: str, doc, folder_id: str | int | None = None, origin: str | None = None
) -> Tab:
    """Pin a document of the conversation (already loaded) as a tab, into a folder if given."""
    conversation = await editable_conversation(actor, conversation)
    tab = await create_tab(actor, conversation, await get_folder(conversation, folder_id), kind=kind, **{kind: doc})
    await tabs_changed(conversation, origin, actor)
    return tab


async def pin_document(*, actor: Member, conversation: Conversation | str, kind: str, doc_id: str, origin: str | None = None):
    """Pin one of the conversation's canvases, drawings or lists to its tabs (nothing if it already is). Returns the document."""
    doc, conversation = await _conversation_document(actor, conversation, kind, doc_id)
    if not await Tab.objects.filter(conversation=conversation, **{kind: doc}).aexists():
        await create_tab(actor, conversation, kind=kind, **{kind: doc})
        await tabs_changed(conversation, origin, actor)
    return doc


async def unpin_document(*, actor: Member, conversation: Conversation | str, kind: str, doc_id: str, origin: str | None = None):
    """Take the document off the conversation's tabs. It stays in the Files tab. Returns the document."""
    doc, conversation = await _conversation_document(actor, conversation, kind, doc_id)
    await Tab.objects.filter(conversation=conversation, **{kind: doc}).adelete()
    await tabs_changed(conversation, origin, actor)
    return doc


async def _conversation_document(actor: Member, conversation, kind: str, doc_id: str):
    from chat.services.documents import KINDS

    conversation = await editable_conversation(actor, conversation)
    if kind not in KINDS:
        raise Invalid("Pin a canvas, a list or a drawing.", code="invalid_kind")
    model = KINDS[kind]
    doc = await model.objects.select_related("workspace", "updated_by").filter(conversation=conversation, public_id=doc_id).afirst()
    if doc is None:
        raise NotFound("No such document in this conversation.")
    doc.kind = kind
    return doc, conversation


# Editing -------------------------------------------------------------------------------------


async def edit_tab(
    *, actor: Member, conversation: Conversation | str, tab_id: int, title: str | None = None, url: str | None = None, emoji: str | None = None, origin: str | None = None
) -> Tab:
    """Change a link's name, address or emoji, or a folder's name. None leaves a field alone."""
    conversation = await editable_conversation(actor, conversation)
    tab = await get_tab(conversation, tab_id)
    if tab.kind not in (Tab.Kind.LINK, Tab.Kind.FOLDER):
        raise Invalid("Only links and folders can be edited.", code="not_editable")
    updates = {}
    if tab.kind == Tab.Kind.LINK:
        if url is not None:
            updates["url"] = clean_url(url)
        if emoji is not None:
            updates["emoji"] = clean_emoji(emoji)
        if title is not None:
            updates["title"] = link_title(title, updates.get("url", tab.url))
    elif title is not None:
        updates["title"] = title.strip()[:MAX_TITLE]
        if not updates["title"]:
            raise Invalid("Give the folder a name.", code="title_required")
    if updates:
        await Tab.objects.filter(pk=tab.pk).aupdate(**updates)
        for field, value in updates.items():
            setattr(tab, field, value)
        await tabs_changed(conversation, origin, actor)
    return tab


async def remove_tab(*, actor: Member, conversation: Conversation | str, tab_id: int, origin: str | None = None) -> None:
    conversation = await editable_conversation(actor, conversation)
    tab = await get_tab(conversation, tab_id)
    await tab.adelete()  # A folder takes its items with it.
    await tabs_changed(conversation, origin, actor)


async def shift_tab(*, actor: Member, conversation: Conversation | str, tab_id: int, direction: str, origin: str | None = None) -> None:
    """Move a tab one place `left` or `right` among its siblings."""
    if direction not in ("left", "right"):
        raise Invalid("Move left or right.", code="invalid_direction")
    conversation = await editable_conversation(actor, conversation)
    tab = await get_tab(conversation, tab_id)
    siblings = [t async for t in Tab.objects.filter(conversation=conversation, folder_id=tab.folder_id)]
    index = next(i for i, t in enumerate(siblings) if t.pk == tab.pk)
    other = index - 1 if direction == "left" else index + 1
    if 0 <= other < len(siblings):
        siblings[index], siblings[other] = siblings[other], siblings[index]
    await renumber(siblings)
    await tabs_changed(conversation, origin, actor)


async def reorder_tabs(
    *, actor: Member, conversation: Conversation | str, tab_ids: list[int], folder_id: str | int | None = None, origin: str | None = None
) -> list[Tab]:
    """Put the top-level tabs (or a folder's items) in this order. `tab_ids` must be all of them."""
    conversation = await editable_conversation(actor, conversation)
    folder = await get_folder(conversation, folder_id)
    siblings = {t.pk: t async for t in Tab.objects.filter(conversation=conversation, folder=folder)}
    if sorted(tab_ids) != sorted(siblings):
        raise Invalid("List every tab in that place, once each.", code="invalid_order")
    ordered = [siblings[pk] for pk in tab_ids]
    await renumber(ordered)
    await tabs_changed(conversation, origin, actor)
    return ordered


async def move_tab(
    *, actor: Member, conversation: Conversation | str, tab_id: int, folder_id: str | int | None = None, origin: str | None = None
) -> Tab:
    """Move a tab into a folder, or out to the end of the bar if `folder_id` is empty."""
    conversation = await editable_conversation(actor, conversation)
    tab = await get_tab(conversation, tab_id)
    folder = await get_folder(conversation, folder_id)
    if tab.kind == Tab.Kind.FOLDER and folder is not None:
        raise Invalid("Folders can't go inside folders.", code="folder_in_folder")
    if folder is None or folder.pk != tab.folder_id:
        tab.folder = folder
        tab.position = await next_position(conversation, folder)
        await tab.asave(update_fields=["folder", "position"])
    await tabs_changed(conversation, origin, actor)
    return tab
