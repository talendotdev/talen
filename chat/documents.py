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
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST
from django_htmx.http import HttpResponseClientRedirect

from chat.access import can_read, is_participant
from chat.live import Event, hub
from chat.markdown import render as render_markdown
from chat.models import Canvas, Conversation, Drawing, Message, Tab, TaskList, Upload
from chat.notify import record_message
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.models import Member
from workspaces.permissions import Action, can

KINDS = {"canvas": Canvas, "list": TaskList, "drawing": Drawing}
DEFAULT_TITLES = {"canvas": "Untitled canvas", "list": "Untitled list", "drawing": "Untitled drawing"}
# The URL segment for each kind.
PATHS = {"canvas": "canvases", "list": "lists", "drawing": "drawings"}
MAX_PREVIEW = 1_000_000  # Characters of SVG.
MAX_ELEMENTS = 20_000
# Links to documents in messages, which render as cards (attach_documents).
# Old links used database ids; they still resolve (legacy_redirect).
LINK_RE = re.compile(r"/w/([a-z0-9-]+)/(canvases|lists|drawings)/(F[0-9A-Z]{10}|\d+)/")


# Access ----------------------------------------------------------------------------------------


async def load_document(request: WorkspaceRequest, kind: str, doc_id: str):
    """The document, with `can_edit` set, or 404 if the member can't read it."""
    model = KINDS[kind]
    doc = await model.objects.select_related("workspace", "conversation__workspace", "updated_by").filter(
        public_id=doc_id, workspace=request.workspace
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
            payload={"kind": doc.kind, "id": doc.public_id, "version": doc.version, "by": request.member.display_name},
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
        from chat.tabs import active_tab_key

        context.update(await header_context(request, conversation, tab=await active_tab_key(conversation, doc)))
    context.update(doc=doc, can_delete=can(request.member, Action.DELETE_DOCUMENT, doc))
    return context


# Creating --------------------------------------------------------------------------------------


@require_POST
@workspace_view
async def document_new(request: WorkspaceRequest, kind: str) -> HttpResponse:
    """
    A new canvas or drawing: standalone, or in `conversation` (a public id) if given. With
    `tab=1` it's also added to the conversation's tabs (into `folder`, if given).
    """
    from chat.tabs import add_tab, get_folder

    if kind not in KINDS:
        raise Http404
    conversation = None
    if public_id := request.POST.get("conversation"):
        conversation = await Conversation.objects.select_related("workspace").filter(workspace=request.workspace, public_id=public_id).afirst()
        if conversation is None or not await is_participant(request.member, conversation) or conversation.archived_at:
            return HttpResponseForbidden("You can only add to conversations you're in.")
    folder = await get_folder(conversation, request.POST.get("folder")) if conversation and request.POST.get("tab") == "1" else None
    title = request.POST.get("title", "").strip()[:200]
    doc = await KINDS[kind].objects.acreate(
        workspace=request.workspace,
        conversation=conversation,
        title=title or DEFAULT_TITLES[kind],
        created_by=request.member,
        updated_by=request.member,
    )
    doc.workspace = request.workspace
    if conversation is not None and request.POST.get("tab") == "1":
        await add_tab(request, conversation, folder, kind=kind, **{kind: doc})
    url = doc.get_absolute_url()
    return HttpResponseClientRedirect(url) if request.htmx else redirect(url)


# Canvases --------------------------------------------------------------------------------------


@require_http_methods(["GET", "POST"])
@workspace_view
async def canvas_view(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
    """GET: the canvas page. POST `body` and `version`: save (JSON reply; 409 if someone else saved first)."""
    doc = await load_document(request, "canvas", doc_id)
    if request.method == "POST":
        return await save_canvas(request, doc)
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
async def canvas_content(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
    """The canvas as JSON, for pages to pick up someone else's save."""
    doc = await load_document(request, "canvas", doc_id)
    return JsonResponse(await canvas_state(request, doc))


# Drawings --------------------------------------------------------------------------------------


@workspace_view
async def drawing_view(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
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
async def drawing_scene(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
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
async def drawing_preview(request: WorkspaceRequest, doc_id: str) -> HttpResponse:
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
async def legacy_redirect(request: WorkspaceRequest, kind: str, pk: int) -> HttpResponse:
    """/canvases/<database id>/ and /drawings/<database id>/, from before public ids."""
    doc = await KINDS[kind].objects.select_related("workspace").filter(pk=pk, workspace=request.workspace).afirst()
    if doc is None:
        raise Http404
    return redirect(doc, permanent=True)


# Renaming, deleting, sharing -------------------------------------------------------------------


@require_POST
@workspace_view
async def document_rename(request: WorkspaceRequest, kind: str, doc_id: str) -> HttpResponse:
    if kind not in KINDS:
        raise Http404
    doc = await load_document(request, kind, doc_id)
    if not doc.can_edit:
        return HttpResponseForbidden("You can't edit this.")
    doc.title = request.POST.get("title", "").strip()[:200] or DEFAULT_TITLES[kind]
    await KINDS[kind].objects.filter(pk=doc.pk).aupdate(title=doc.title)
    tabs_changed(request, await tab_conversations(doc))
    return JsonResponse({"title": doc.title})


async def tab_conversations(doc) -> list[Conversation]:
    """The conversations that have the document as a tab."""
    return [c async for c in Conversation.objects.filter(tabs__in=Tab.objects.filter(**{doc.kind: doc})).distinct()]


def tabs_changed(request: WorkspaceRequest, conversations: list[Conversation]) -> None:
    """Their tab bars need re-fetching (chat.tabs)."""
    from chat.tabs import changed

    for conversation in conversations:
        changed(request, conversation)


@require_POST
@workspace_view
async def document_delete(request: WorkspaceRequest, kind: str, doc_id: str) -> HttpResponse:
    if kind not in KINDS:
        raise Http404
    doc = await load_document(request, kind, doc_id)
    if not can(request.member, Action.DELETE_DOCUMENT, doc):
        return HttpResponseForbidden("Only its creator and admins can delete it.")
    conversation = doc.conversation
    pinned_in = await tab_conversations(doc)
    own_url = doc.get_absolute_url()
    await doc.adelete()
    tabs_changed(request, pinned_in)
    # Back where the delete came from (the Files tab, the rail's Files), unless that was the document.
    back = request.POST.get("next", "")
    if back and url_has_allowed_host_and_scheme(back, {request.get_host()}) and not back.startswith(own_url):
        return redirect(back)
    if conversation is not None:
        return redirect(conversation)
    return redirect("chat:files", slug=request.workspace.slug)


@require_http_methods(["GET", "POST"])
@workspace_view
async def document_share(request: WorkspaceRequest, kind: str, doc_id: str) -> HttpResponse:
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
async def file_menu(request: WorkspaceRequest, kind: str, item_id: str) -> HttpResponse:
    """The right-click menu on a canvas, drawing or file in the rail's Files list (htmx only)."""
    from chat.uploads import can_see

    if not request.htmx:
        raise Http404
    context = {"workspace": request.workspace, "member": request.member, "kind": kind, "here": request.headers.get("HX-Current-URL", "")}
    if kind in KINDS:
        item = await load_document(request, kind, item_id)
        can_delete = can(request.member, Action.DELETE_DOCUMENT, item)
        link = item.get_absolute_url()
    elif kind == "upload":
        item = None
        if item_id.isdigit():
            item = await Upload.objects.select_related("workspace", "message__parent", "message__conversation__workspace").filter(pk=int(item_id), workspace=request.workspace).afirst()
        if item is None or not await can_see(request.member, item):
            raise Http404
        can_delete = can(request.member, Action.DELETE_UPLOAD, item)
        link = item.get_absolute_url()
        if item.message_id:
            from chat.notify import message_url

            context["message_link"] = message_url(item.message, item.message.conversation)
    else:
        raise Http404
    context.update(item=item, can_delete=can_delete, link=request.build_absolute_uri(link))
    return render(request, "chat/menus.html#file", context)


@workspace_view
async def files_home(request: WorkspaceRequest) -> HttpResponse:
    """The rail's Files tab: the sidebar lists canvases and drawings."""
    from chat.views import SIDEBAR_TAB_KEY, workspace_home

    await request.session.aset(SIDEBAR_TAB_KEY, "files")
    return await workspace_home.__wrapped__(request)


async def files_list(member: Member, limit: int = 100) -> list:
    """
    Canvases and drawings the member can read, and files shared in conversations they can
    read, newest first (by last edit, for documents).
    """
    items = []
    for kind, model in KINDS.items():
        async for doc in readable_documents(model, member).select_related(
            "workspace", "conversation", "updated_by"
        ).order_by("-updated_at")[:limit]:
            doc.kind, doc.sort_at = kind, doc.updated_at
            items.append(doc)
    readable = Q(message__conversation__kind=Conversation.Kind.CHANNEL, message__conversation__is_private=False) | Q(
        message__conversation__memberships__member=member
    )
    uploads = (
        Upload.objects.filter(workspace_id=member.workspace_id, message__isnull=False, message__deleted_at=None)
        .filter(readable)
        .distinct()
        .select_related("workspace", "message__conversation")
        .order_by("-id")[:limit]
    )
    async for upload in uploads:
        upload.kind, upload.sort_at, upload.conversation = "upload", upload.created_at, upload.message.conversation
        items.append(upload)
    items.sort(key=lambda i: i.sort_at, reverse=True)
    return items[:limit]


async def attach_documents(messages: list[Message]) -> None:
    """
    Set `documents` on each message: the canvases and drawings it links to, shown as cards.
    A document's title only shows when everyone who can read the message may also read it:
    it's standalone, in a public channel, or in the same conversation (`hidden` otherwise).
    """
    wanted: dict[str, set[str]] = {path: set() for path in PATHS.values()}
    links = {}
    for m in messages:
        m.documents = []
        found = list(dict.fromkeys((kind, ident) for _slug, kind, ident in LINK_RE.findall(m.body)))[:3]
        links[m.pk] = found
        for kind, ident in found:
            wanted[kind].add(ident)
    if not any(wanted.values()):
        return
    conversation_ids = {m.conversation_id for m in messages}
    loaded = {}
    for doc_kind, path in PATHS.items():
        kind, model = path, KINDS[doc_kind]
        if wanted[kind]:
            legacy = [int(i) for i in wanted[kind] if i.isdigit()]
            qs = model.objects.select_related("workspace", "conversation").filter(
                Q(public_id__in=wanted[kind]) | Q(pk__in=legacy), workspace__conversations__id__in=conversation_ids
            ).distinct()
            async for doc in qs:
                doc.kind = doc_kind
                loaded[(kind, doc.public_id)] = loaded[(kind, str(doc.pk))] = doc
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
