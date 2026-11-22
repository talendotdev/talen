"""
Canvases, drawings and lists as documents: loading, creating, saving, renaming, deleting, sharing.

Access: a document in a conversation is readable by whoever can read that conversation and
editable by its members (not while archived); a standalone one belongs to the workspace.
Its creator and admins delete it. Every change announces `doc.updated` (or `tabs.changed`)
through `chat.events.emit`; open pages and agents fetch the new content.

Canvases are saved whole with the version they started from (stale: Conflict `stale_version`
carrying the current version and body). Drawings merge per element, the way Excalidraw's own
collaboration does: the higher `version` wins, ties go to the lower `versionNonce`.
"""

from django.db.models import Q
from django.utils import timezone

from chat.access import can_read, is_participant
from chat.events import emit
from chat.models import Canvas, Conversation, Drawing, Tab, TaskList
from chat.services import tabs as tab_service
from chat.services.errors import Conflict, Forbidden, Invalid, NotFound
from workspaces.models import Member
from workspaces.permissions import Action, can

KINDS = {"canvas": Canvas, "list": TaskList, "drawing": Drawing}
DEFAULT_TITLES = {"canvas": "Untitled canvas", "list": "Untitled list", "drawing": "Untitled drawing"}
MAX_TITLE = 200
MAX_BODY = 200_000
MAX_PREVIEW = 1_000_000  # Characters of SVG.
MAX_ELEMENTS = 20_000


# Access ----------------------------------------------------------------------------------------


async def can_edit(member: Member, doc) -> bool:
    if doc.conversation_id is None:
        return member.is_active
    return not doc.conversation.archived_at and await is_participant(member, doc.conversation)


async def get_document(member: Member, kind: str, doc_id: str):
    """The document, with `kind` and `can_edit` set, or NotFound if the member can't read it."""
    if kind not in KINDS:
        raise NotFound("No such kind of document.")
    doc = (
        await KINDS[kind]
        .objects.select_related("workspace", "conversation__workspace", "created_by", "updated_by")
        .filter(public_id=doc_id, workspace_id=member.workspace_id)
        .afirst()
    )
    if doc is None:
        raise NotFound("No such document.")
    doc.kind = kind
    doc.can_edit = await can_edit(member, doc)
    if doc.conversation_id and not doc.can_edit and not await can_read(member, doc.conversation):
        raise NotFound("No such document.")
    return doc


def readable_documents(model, member: Member):
    """Every document of `model` the member can read: standalone ones, and those in conversations they can read."""
    return (
        model.objects.filter(workspace_id=member.workspace_id)
        .filter(
            Q(conversation=None)
            | Q(conversation__kind=Conversation.Kind.CHANNEL, conversation__is_private=False)
            | Q(conversation__memberships__member=member)
        )
        .distinct()
    )


async def announce(doc, actor: Member, origin: str | None) -> None:
    """A `doc.updated` event, after the document's version changed."""
    await emit(
        doc.workspace_id,
        "doc.updated",
        conversation_id=doc.conversation_id or 0,
        origin=origin,
        payload={"kind": doc.kind, "id": doc.public_id, "version": doc.version, "by": actor.display_name},
        actor_id=actor.pk,
    )


def require_edit(doc, message: str = "You can't edit this.") -> None:
    if not doc.can_edit:
        raise Forbidden(message, code="read_only")


# Creating --------------------------------------------------------------------------------------


def clean_elements(elements) -> list:
    if not isinstance(elements, list) or not all(valid_element(e) for e in elements):
        raise Invalid("Every element needs an id, version and versionNonce.", code="invalid_elements")
    if len(elements) > MAX_ELEMENTS:
        raise Invalid("This drawing has too many elements.", code="too_many_elements")
    return elements


async def create_document(
    *,
    actor: Member,
    kind: str,
    title: str = "",
    conversation: Conversation | str | None = None,
    pin: bool = False,
    folder_id: str | int | None = None,
    body: str = "",
    elements: list | None = None,
    origin: str | None = None,
):
    """
    A new canvas (with a Markdown `body`), drawing (with `elements`) or list: standalone, or in a
    conversation the actor is in. With `pin` it's also added to that conversation's tabs (into
    the folder, if given). Returns it with `kind` and `can_edit` set.
    """
    if kind not in KINDS:
        raise Invalid("Make a canvas, a list or a drawing.", code="invalid_kind")
    if not actor.is_active:
        raise Forbidden("You can't create documents.")
    if conversation is not None:
        conversation = await tab_service.member_conversation(actor, conversation, "You can only add to conversations you're in.")
    fields = {}
    if kind == "canvas":
        if len(body) > MAX_BODY:
            raise Invalid("This canvas is too long.", code="too_long")
        fields["body"] = body
    elif kind == "drawing" and elements:
        fields["elements"] = clean_elements(elements)
    folder = await tab_service.get_folder(conversation, folder_id) if conversation and pin else None
    doc = await KINDS[kind].objects.acreate(
        workspace_id=actor.workspace_id,
        conversation=conversation,
        title=title.strip()[:MAX_TITLE] or DEFAULT_TITLES[kind],
        created_by=actor,
        updated_by=actor,
        **fields,
    )
    doc.workspace, doc.kind, doc.can_edit = actor.workspace, kind, True
    if conversation is not None and pin:
        await tab_service.add_document_tab(actor=actor, conversation=conversation, kind=kind, doc=doc, folder_id=folder.pk if folder else None, origin=origin)
    return doc


# Canvases --------------------------------------------------------------------------------------


async def save_canvas(*, actor: Member, doc, body: str, version: int, force: bool = False, origin: str | None = None):
    """
    Replace the canvas's body, given the `version` the editor started from. If someone saved in
    between (or races this save), Conflict `stale_version` with `data` = {"version", "body"}
    (the current ones), unless `force`. Updates and returns `doc` on success.
    """
    require_edit(doc, "You can't edit this canvas.")
    if len(body) > MAX_BODY:
        raise Invalid("This canvas is too long.", code="too_long")
    if force:
        await doc.arefresh_from_db(fields=["version"])  # Overwrite whatever is there now, not what `doc` was loaded with.
    elif version != doc.version:
        raise _stale(doc)
    # Compare-and-set, so two saves racing from the same version can't both win.
    updated = await Canvas.objects.filter(pk=doc.pk, version=doc.version).aupdate(
        body=body, version=doc.version + 1, updated_by=actor, updated_at=timezone.now()
    )
    if not updated:
        current = await Canvas.objects.only("version", "body").aget(pk=doc.pk)
        raise _stale(current)
    doc.version += 1
    doc.body, doc.updated_by = body, actor
    await announce(doc, actor, origin)
    return doc


def _stale(doc) -> Conflict:
    return Conflict("Someone else saved this canvas first.", code="stale_version", data={"version": doc.version, "body": doc.body})


# Drawings --------------------------------------------------------------------------------------


def ordered(elements: list) -> list:
    """Elements in z-order: Excalidraw's fractional `index` strings sort as text."""
    return sorted(elements, key=lambda e: (e.get("index") is None, e.get("index") or ""))


def valid_element(element) -> bool:
    return (
        isinstance(element, dict)
        and isinstance(element.get("id"), str)
        and 0 < len(element["id"]) <= 100
        and isinstance(element.get("version"), int)
        and isinstance(element.get("versionNonce"), int)
    )


def merge_elements(stored: list, incoming: list) -> tuple[list, bool]:
    """Merge incoming elements into the stored ones, element by element. Returns (merged, changed)."""
    by_id = {e["id"]: e for e in stored}
    changed = False
    for element in incoming:
        current = by_id.get(element["id"])
        if (
            current is None
            or element["version"] > current["version"]
            or (element["version"] == current["version"] and element["versionNonce"] < current["versionNonce"])
        ):
            by_id[element["id"]] = element
            changed = True
    return list(by_id.values()), changed


async def save_drawing(*, actor: Member, doc, elements: list, preview: str | None = None, origin: str | None = None) -> int:
    """
    Merge the changed `elements` into the drawing (and keep `preview`, an SVG export, if it's
    plausible). Returns the drawing's version, bumped only if something changed.
    """
    require_edit(doc, "You can't edit this drawing.")
    incoming = clean_elements(elements)
    fields = {}
    # Re-read and merge in a loop: another save may land between our read and our write.
    for _attempt in range(5):
        merged, changed = merge_elements(doc.elements, incoming)
        if len(merged) > MAX_ELEMENTS:
            raise Invalid("This drawing has too many elements.", code="too_many_elements")
        updates = {"updated_at": timezone.now(), "updated_by": actor}
        if changed:
            updates.update(elements=merged, version=doc.version + 1)
        if isinstance(preview, str) and preview.startswith("<svg") and len(preview) <= MAX_PREVIEW:
            updates["preview_svg"] = preview
        if not changed and "preview_svg" not in updates:
            return doc.version
        if await Drawing.objects.filter(pk=doc.pk, version=doc.version).aupdate(**updates):
            fields = updates
            break
        await doc.arefresh_from_db()
    else:
        raise Conflict("Too many simultaneous saves; try again.", code="too_many_saves")
    if "version" in fields:
        doc.version = fields["version"]
        await announce(doc, actor, origin)
    return doc.version


# Renaming, deleting, sharing -------------------------------------------------------------------


async def tab_conversations(doc) -> list[Conversation]:
    """The conversations that have the document as a tab."""
    return [c async for c in Conversation.objects.filter(tabs__in=Tab.objects.filter(**{doc.kind: doc})).distinct()]


async def rename_document(*, actor: Member, doc, title: str, origin: str | None = None) -> str:
    """Rename (an empty title goes back to the default). Tab bars that show it re-fetch."""
    require_edit(doc)
    doc.title = title.strip()[:MAX_TITLE] or DEFAULT_TITLES[doc.kind]
    await KINDS[doc.kind].objects.filter(pk=doc.pk).aupdate(title=doc.title)
    for conversation in await tab_conversations(doc):
        await tab_service.tabs_changed(conversation, origin, actor)
    return doc.title


async def delete_document(*, actor: Member, doc, origin: str | None = None) -> None:
    """Delete it, and with it its tabs; the conversations that had it as a tab re-fetch their bars."""
    if not can(actor, Action.DELETE_DOCUMENT, doc):
        raise Forbidden("Only its creator and admins can delete it.")
    pinned_in = await tab_conversations(doc)
    details = {"kind": doc.kind, "id": doc.public_id, "title": doc.title}
    conversation_id = doc.conversation_id or 0
    await doc.adelete()
    await emit(doc.workspace_id, "document.deleted", conversation_id=conversation_id, origin=origin, payload=details, actor_id=actor.pk)
    for conversation in pinned_in:
        await tab_service.tabs_changed(conversation, origin, actor)


async def share_document(
    *, actor: Member, doc, conversation: Conversation | str, note: str = "", base_url: str = "", origin: str | None = None
):
    """
    Post a link to the document (`base_url` + its path, so the card unfurls) in a conversation
    the actor is in, with an optional note above it. Returns the message.
    """
    from chat.services.messages import send_message

    try:
        target = await tab_service.member_conversation(actor, conversation, "Pick a conversation you're in.")
    except Forbidden as error:
        raise Invalid(error.message, code="invalid_conversation") from None
    note = note.strip()[:2000]
    url = base_url.rstrip("/") + doc.get_absolute_url()
    body = f"{note}\n{url}" if note else url
    return await send_message(actor=actor, conversation=target, body=body, origin=origin)
