"""
Canvases (rich-text documents, like Slack's) and drawings (Excalidraw scenes).

Access: a document attached to a conversation is readable by whoever can read that
conversation, and editable by its members (not while it's archived). A standalone document
belongs to the workspace: everyone in it can read and edit it. The creator and admins delete.

Saving and live updates:
- Canvases are edited whole: a save sends the body with the version it started from. If someone
  else saved in between, the save is refused (409) with their version, and the page asks which
  to keep (theme/static/js/documents.js).
- Drawings merge per element, the way Excalidraw's own collaboration does: every element has a
  `version`, and the higher one wins (ties go to the lower `versionNonce`). Saves only send the
  elements that changed.
- Each save publishes a `doc.updated` event; open pages fetch the new content (chat.views.events_view).
"""

import json
import re

from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from django_htmx.http import HttpResponseClientRedirect

from chat.access import can_read, is_participant
from chat.live import Event, hub
from chat.markdown import render as render_markdown
from chat.models import Canvas, Conversation, ConversationMember, Drawing, Message
from chat.notify import record_message
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.models import Member
from workspaces.permissions import Action, can

KINDS = {"canvas": Canvas, "drawing": Drawing}
DEFAULT_TITLES = {"canvas": "Untitled canvas", "drawing": "Untitled drawing"}
MAX_PREVIEW = 1_000_000  # Characters of SVG.
MAX_ELEMENTS = 20_000
# Links to documents in messages, which render as cards (attach_documents).
LINK_RE = re.compile(r"/w/([a-z0-9-]+)/(canvases|drawings)/(\d+)/")


# Access ----------------------------------------------------------------------------------------


async def load_document(request: WorkspaceRequest, kind: str, doc_id: int):
    """The document, with `can_edit` set, or 404 if the member can't read it."""
    model = KINDS[kind]
    doc = await model.objects.select_related("workspace", "conversation__workspace", "updated_by").filter(
        pk=doc_id, workspace=request.workspace
    ).afirst()
    if doc is None:
        raise Http404
    doc.kind = kind
    doc.can_edit = await can_edit(request.member, doc)
    if doc.conversation_id and not doc.can_edit and not await can_read(request.member, doc.conversation):
        raise Http404
    return doc


async def can_edit(member: Member, doc) -> bool:
    if doc.conversation_id is None:
        return member.is_active
    return not doc.conversation.archived_at and await is_participant(member, doc.conversation)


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


def publish(request: WorkspaceRequest, doc) -> None:
    from chat.views import CLIENT_HEADER

    hub.publish(
        request.workspace.pk,
        Event(
            "doc.updated",
            doc.conversation_id or 0,
            0,
            origin=request.headers.get(CLIENT_HEADER),
            payload={"kind": doc.kind, "id": doc.pk, "version": doc.version, "by": request.member.display_name},
        ),
    )


async def event_payload(event: Event, viewer: Member) -> dict | None:
    """A `doc.updated` event's payload, if the viewer may know about it (chat.views.events_view)."""
    if not event.conversation_id:
        return event.payload
    conversation = await Conversation.objects.filter(pk=event.conversation_id).afirst()
    return event.payload if conversation and await can_read(viewer, conversation) else None


async def page_context(request: WorkspaceRequest, doc) -> dict:
    from chat.views import header_context, shell_context

    conversation = None
    if doc.conversation_id:
        conversation = await Conversation.objects.select_related("workspace", "created_by").aget(pk=doc.conversation_id)
        conversation.is_member = await is_participant(request.member, conversation)
        from chat.views import attach_partners

        await attach_partners([conversation], request.member)
    context = await shell_context(request, current=conversation)
    if conversation is not None:
        tab = "canvas" if doc.kind == "canvas" and doc.is_conversation_canvas else "drawings" if doc.kind == "drawing" else "messages"
        context.update(await header_context(request, conversation, tab=tab))
    context.update(doc=doc, can_delete=can(request.member, Action.DELETE_DOCUMENT, doc))
    return context


# Creating --------------------------------------------------------------------------------------


@require_POST
@workspace_view
async def document_new(request: WorkspaceRequest, kind: str) -> HttpResponse:
    """A new canvas or drawing: standalone, or in `conversation` (a public id) if given."""
    if kind not in KINDS:
        raise Http404
    conversation = None
    if public_id := request.POST.get("conversation"):
        conversation = await Conversation.objects.filter(workspace=request.workspace, public_id=public_id).afirst()
        if conversation is None or not await is_participant(request.member, conversation) or conversation.archived_at:
            return HttpResponseForbidden("You can only add to conversations you're in.")
    is_conversation_canvas = kind == "canvas" and request.POST.get("conversation_canvas") == "1" and conversation is not None
    if is_conversation_canvas:
        existing = await Canvas.objects.filter(conversation=conversation, is_conversation_canvas=True).afirst()
        if existing:
            url = conversation_canvas_url(request, conversation)
            return HttpResponseClientRedirect(url) if request.htmx else redirect(url)
    title = request.POST.get("title", "").strip()[:200]
    if not title and is_conversation_canvas:
        title = f"#{conversation.name}" if conversation.is_channel else "Canvas"
    doc = await KINDS[kind].objects.acreate(
        workspace=request.workspace,
        conversation=conversation,
        title=title or DEFAULT_TITLES[kind],
        created_by=request.member,
        updated_by=request.member,
        **({"is_conversation_canvas": True} if is_conversation_canvas else {}),
    )
    doc.workspace = request.workspace
    url = doc.get_absolute_url()
    if is_conversation_canvas:
        url = conversation_canvas_url(request, conversation)
    return HttpResponseClientRedirect(url) if request.htmx else redirect(url)


def conversation_canvas_url(request: WorkspaceRequest, conversation: Conversation) -> str:
    from django.urls import reverse

    return reverse("chat:conversation_canvas", kwargs={"slug": request.workspace.slug, "conversation_id": conversation.public_id})


# Canvases --------------------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
@workspace_view
async def canvas_view(request: WorkspaceRequest, doc_id: int) -> HttpResponse:
    """GET: the canvas page. POST `body` and `version`: save (JSON reply; 409 if someone else saved first)."""
    doc = await load_document(request, "canvas", doc_id)
    if request.method == "POST":
        return await save_canvas(request, doc)
    if doc.is_conversation_canvas:
        return redirect(conversation_canvas_url(request, doc.conversation))
    return await render_canvas(request, doc)


async def canvas_html(request: WorkspaceRequest, doc) -> str:
    """The canvas body as HTML, with mentions named (and highlighted for the viewer)."""
    from django.urls import reverse

    from chat.markdown import mentioned_ids

    ids = mentioned_ids(doc.body)[0]
    members = {m.pk: m async for m in Member.objects.filter(pk__in=ids, workspace=request.workspace)} if ids else {}
    card = reverse("workspaces:profile_card", kwargs={"slug": request.workspace.slug, "member_id": 0})
    return render_markdown(doc.body, members=members, viewer_id=request.member.pk, card_url=card)


async def render_canvas(request: WorkspaceRequest, doc) -> HttpResponse:
    context = await page_context(request, doc)
    context["html"] = await canvas_html(request, doc)
    return render(request, "chat/canvas.html", context)


async def save_canvas(request: WorkspaceRequest, doc) -> HttpResponse:
    if not doc.can_edit:
        return HttpResponseForbidden("You can't edit this canvas.")
    body = request.POST.get("body", "")
    if len(body) > 200_000:
        return HttpResponseBadRequest("This canvas is too long.")
    try:
        base = int(request.POST.get("version", ""))
    except ValueError:
        return HttpResponseBadRequest("Pass the version you started from.")
    if base != doc.version and request.POST.get("force") != "1":
        return JsonResponse(await canvas_state(request, doc), status=409)
    # Compare-and-set, so two saves racing from the same version can't both win.
    updated = await Canvas.objects.filter(pk=doc.pk, version=doc.version).aupdate(
        body=body, version=doc.version + 1, updated_by=request.member, updated_at=timezone.now()
    )
    if not updated:
        await doc.arefresh_from_db()
        return JsonResponse(await canvas_state(request, doc), status=409)
    doc.version += 1
    doc.body, doc.updated_by = body, request.member
    publish(request, doc)
    return JsonResponse({"version": doc.version})


async def canvas_state(request: WorkspaceRequest, doc) -> dict:
    return {
        "version": doc.version,
        "body": doc.body,
        "html": await canvas_html(request, doc),
        "title": doc.title,
        "by": doc.updated_by.display_name if doc.updated_by else "",
    }


@workspace_view
async def canvas_content(request: WorkspaceRequest, doc_id: int) -> HttpResponse:
    """The canvas as JSON, for pages to pick up someone else's save."""
    doc = await load_document(request, "canvas", doc_id)
    return JsonResponse(await canvas_state(request, doc))


@require_http_methods(["GET", "POST"])
@workspace_view
async def conversation_canvas(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """A conversation's Canvas tab: its canvas, or a prompt to create one."""
    from chat.views import get_conversation, header_context, shell_context

    conversation = await get_conversation(request, conversation_id)
    canvas = await Canvas.objects.select_related("workspace", "conversation__workspace", "updated_by").filter(
        conversation=conversation, is_conversation_canvas=True
    ).afirst()
    if canvas is not None:
        canvas.kind = "canvas"
        canvas.can_edit = await can_edit(request.member, canvas)
        return await render_canvas(request, canvas)
    context = await shell_context(request, current=conversation)
    context.update(await header_context(request, conversation, tab="canvas"))
    return render(request, "chat/canvas_empty.html", context)


# Drawings --------------------------------------------------------------------------------------


@workspace_view
async def drawing_view(request: WorkspaceRequest, doc_id: int) -> HttpResponse:
    doc = await load_document(request, "drawing", doc_id)
    context = await page_context(request, doc)
    context["scene"] = {"version": doc.version, "elements": ordered(doc.elements)}
    return render(request, "chat/drawing.html", context)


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


@require_http_methods(["GET", "POST"])
@workspace_view
async def drawing_scene(request: WorkspaceRequest, doc_id: int) -> HttpResponse:
    """
    GET: the scene as JSON. POST (JSON `{"elements": [...], "preview": "<svg…>"}`): merge the
    changed elements in. Returns the new version.
    """
    doc = await load_document(request, "drawing", doc_id)
    if request.method == "GET":
        return JsonResponse({"version": doc.version, "elements": ordered(doc.elements)})
    if not doc.can_edit:
        return HttpResponseForbidden("You can't edit this drawing.")
    try:
        data = json.loads(request.body)
        incoming = data["elements"]
    except (ValueError, KeyError, TypeError):
        return HttpResponseBadRequest("Send JSON with `elements`.")
    if not isinstance(incoming, list) or not all(valid_element(e) for e in incoming):
        return HttpResponseBadRequest("Every element needs an id, version and versionNonce.")
    preview = data.get("preview")
    fields = []
    # Re-read and merge in a loop: another save may land between our read and our write.
    for _attempt in range(5):
        merged, changed = merge_elements(doc.elements, incoming)
        if len(merged) > MAX_ELEMENTS:
            return HttpResponseBadRequest("This drawing has too many elements.")
        updates = {"updated_at": timezone.now(), "updated_by": request.member}
        if changed:
            updates.update(elements=merged, version=doc.version + 1)
        if isinstance(preview, str) and preview.startswith("<svg") and len(preview) <= MAX_PREVIEW:
            updates["preview_svg"] = preview
        if not changed and "preview_svg" not in updates:
            return JsonResponse({"version": doc.version})
        if await Drawing.objects.filter(pk=doc.pk, version=doc.version).aupdate(**updates):
            fields = updates
            break
        await doc.arefresh_from_db()
    else:
        return HttpResponse("Too many simultaneous saves; try again.", status=409)
    if "version" in fields:
        doc.version = fields["version"]
        publish(request, doc)
    return JsonResponse({"version": doc.version})


@workspace_view
async def drawing_preview(request: WorkspaceRequest, doc_id: int) -> HttpResponse:
    """The drawing's SVG preview. Served with a CSP that blocks scripts: it's user-made SVG."""
    doc = await load_document(request, "drawing", doc_id)
    if not doc.preview_svg:
        raise Http404
    response = HttpResponse(doc.preview_svg, content_type="image/svg+xml")
    response["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:; sandbox"
    response["Cache-Control"] = "private, max-age=0, must-revalidate"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@workspace_view
async def conversation_drawings(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """A conversation's Drawings tab: its drawings, and a button for a new one."""
    from chat.views import get_conversation, header_context, shell_context

    conversation = await get_conversation(request, conversation_id)
    context = await shell_context(request, current=conversation)
    context.update(await header_context(request, conversation, tab="drawings"))
    context["drawings"] = [
        d async for d in Drawing.objects.select_related("workspace", "updated_by").filter(conversation=conversation)
    ]
    return render(request, "chat/drawings.html", context)


# Renaming, deleting, sharing -------------------------------------------------------------------


@require_POST
@workspace_view
async def document_rename(request: WorkspaceRequest, kind: str, doc_id: int) -> HttpResponse:
    if kind not in KINDS:
        raise Http404
    doc = await load_document(request, kind, doc_id)
    if not doc.can_edit:
        return HttpResponseForbidden("You can't edit this.")
    doc.title = request.POST.get("title", "").strip()[:200] or DEFAULT_TITLES[kind]
    await KINDS[kind].objects.filter(pk=doc.pk).aupdate(title=doc.title)
    return JsonResponse({"title": doc.title})


@require_POST
@workspace_view
async def document_delete(request: WorkspaceRequest, kind: str, doc_id: int) -> HttpResponse:
    if kind not in KINDS:
        raise Http404
    doc = await load_document(request, kind, doc_id)
    if not can(request.member, Action.DELETE_DOCUMENT, doc):
        return HttpResponseForbidden("Only its creator and admins can delete it.")
    conversation = doc.conversation
    await doc.adelete()
    if conversation is not None:
        return redirect(conversation)
    return redirect("chat:files", slug=request.workspace.slug)


@require_http_methods(["GET", "POST"])
@workspace_view
async def document_share(request: WorkspaceRequest, kind: str, doc_id: int) -> HttpResponse:
    """Modal (htmx only): post a link to the document in one of the member's conversations."""
    from chat.views import attach_partners, mark_read
    from chat.views import publish as publish_message

    if kind not in KINDS or not request.htmx:
        raise Http404
    doc = await load_document(request, kind, doc_id)
    conversations = [
        c
        async for c in Conversation.objects.select_related("workspace")
        .filter(workspace=request.workspace, memberships__member=request.member, archived_at=None)
        .order_by("kind", "name")
    ]
    await attach_partners(conversations, request.member)
    if request.method == "POST":
        target = next((c for c in conversations if c.public_id == request.POST.get("conversation")), None)
        if target is None:
            return HttpResponseBadRequest("Pick a conversation you're in.")
        note = request.POST.get("note", "").strip()[:2000]
        url = request.build_absolute_uri(doc.get_absolute_url())
        body = f"{note}\n{url}" if note else url
        message = await Message.objects.acreate(conversation=target, author=request.member, body=body)
        message.conversation = target
        await mark_read(request.member, target)
        publish_message(request, "message.created", message, await record_message(message, target))
        return HttpResponseClientRedirect(target.get_absolute_url())
    return render(
        request,
        "chat/document_share.html",
        {"workspace": request.workspace, "member": request.member, "doc": doc, "kind": kind, "conversations": conversations},
    )


# The Files tab and message cards ---------------------------------------------------------------


@workspace_view
async def files_home(request: WorkspaceRequest) -> HttpResponse:
    """The rail's Files tab: the sidebar lists canvases and drawings."""
    from chat.views import SIDEBAR_TAB_KEY, workspace_home

    await request.session.aset(SIDEBAR_TAB_KEY, "files")
    return await workspace_home.__wrapped__(request)


async def files_list(member: Member, limit: int = 100) -> list:
    """Canvases and drawings the member can read, most recently edited first."""
    docs = []
    for kind, model in KINDS.items():
        async for doc in readable_documents(model, member).select_related(
            "workspace", "conversation", "updated_by"
        ).order_by("-updated_at")[:limit]:
            doc.kind = kind
            docs.append(doc)
    docs.sort(key=lambda d: d.updated_at, reverse=True)
    return docs[:limit]


async def attach_documents(messages: list[Message]) -> None:
    """
    Set `documents` on each message: the canvases and drawings it links to, shown as cards.
    A document's title only shows when everyone who can read the message may also read it:
    it's standalone, in a public channel, or in the same conversation (`hidden` otherwise).
    """
    wanted: dict[str, set[int]] = {"canvases": set(), "drawings": set()}
    links = {}
    for m in messages:
        m.documents = []
        found = list(dict.fromkeys((kind, int(pk)) for _slug, kind, pk in LINK_RE.findall(m.body)))[:3]
        links[m.pk] = found
        for kind, pk in found:
            wanted[kind].add(pk)
    if not any(wanted.values()):
        return
    conversation_ids = {m.conversation_id for m in messages}
    loaded = {}
    for kind, model in (("canvases", Canvas), ("drawings", Drawing)):
        if wanted[kind]:
            qs = model.objects.select_related("workspace", "conversation").filter(
                pk__in=wanted[kind], workspace__conversations__id__in=conversation_ids
            ).distinct()
            async for doc in qs:
                doc.kind = "canvas" if kind == "canvases" else "drawing"
                loaded[(kind, doc.pk)] = doc
    for m in messages:
        for key in links[m.pk]:
            doc = loaded.get(key)
            if doc is None:
                continue
            conversation = doc.conversation
            doc.hidden = not (
                conversation is None
                or conversation.pk == m.conversation_id
                or (conversation.is_channel and not conversation.is_private)
            )
            m.documents.append(doc)
