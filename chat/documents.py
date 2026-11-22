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

The rules live in chat.services.documents (shared with the agent API); the views here parse
requests, render pages and turn ServiceErrors into responses.
"""

import json

from django.db.models import Q
from django.http import Http404, HttpResponse, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_http_methods, require_POST
from django_htmx.http import HttpResponseClientRedirect

from chat.access import can_read, is_participant
from chat.links import load_channels
from chat.live import Event
from chat.markdown import render as render_markdown
from chat.models import Conversation, Upload
from chat.services import documents as service
from chat.services.documents import (  # noqa: F401  (re-exported: other modules import these from here)
    DEFAULT_TITLES,
    KINDS,
    MAX_ELEMENTS,
    MAX_PREVIEW,
    can_edit,
    merge_elements,
    ordered,
    readable_documents,
    tab_conversations,
    valid_element,
)
from chat.services.errors import Conflict, Invalid, ServiceError, as_response
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.models import Member
from workspaces.permissions import Action, can

# The URL segment for each kind.
PATHS = {"canvas": "canvases", "list": "lists", "drawing": "drawings"}


# Access ----------------------------------------------------------------------------------------


async def load_document(request: WorkspaceRequest, kind: str, doc_id: str):
    """The document, with `can_edit` set, or 404 if the member can't read it."""
    try:
        return await service.get_document(request.member, kind, doc_id)
    except ServiceError as error:
        return as_response(error)


def origin_of(request: WorkspaceRequest) -> str | None:
    """The browser page that made the request (see chat.views.CLIENT_HEADER), which already shows the change."""
    from chat.views import CLIENT_HEADER

    return request.headers.get(CLIENT_HEADER)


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
    if kind not in KINDS:
        raise Http404
    conversation = request.POST.get("conversation") or None
    try:
        doc = await service.create_document(
            actor=request.member,
            kind=kind,
            title=request.POST.get("title", ""),
            conversation=conversation,
            pin=request.POST.get("tab") == "1",
            folder_id=request.POST.get("folder"),
            origin=origin_of(request),
        )
    except ServiceError as error:
        return as_response(error)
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
    channels = await load_channels([doc.body], request.workspace.pk)
    return render_markdown(doc.body, members=members, viewer_id=request.member.pk, card_url=card, channels=channels, here=doc.conversation_id)


async def render_canvas(request: WorkspaceRequest, doc) -> HttpResponse:
    context = await page_context(request, doc)
    context["html"] = await canvas_html(request, doc)
    return render(request, "chat/canvas.html", context)


async def save_canvas(request: WorkspaceRequest, doc) -> HttpResponse:
    try:
        service.require_edit(doc, "You can't edit this canvas.")  # Before the form is looked at, as ever.
        try:
            version = int(request.POST.get("version", ""))
        except ValueError:
            raise Invalid("Pass the version you started from.", code="version_required") from None
        await service.save_canvas(
            actor=request.member,
            doc=doc,
            body=request.POST.get("body", ""),
            version=version,
            force=request.POST.get("force") == "1",
            origin=origin_of(request),
        )
    except Conflict:
        # Someone saved first: reply with their version, freshly loaded (who saved it, rendered).
        return JsonResponse(await canvas_state(request, await load_document(request, "canvas", doc.public_id)), status=409)
    except ServiceError as error:
        return as_response(error)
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
    try:
        service.require_edit(doc, "You can't edit this drawing.")
        try:
            data = json.loads(request.body)
            incoming = data["elements"]
        except (ValueError, KeyError, TypeError):
            raise Invalid("Send JSON with `elements`.", code="invalid_json") from None
        version = await service.save_drawing(
            actor=request.member, doc=doc, elements=incoming, preview=data.get("preview"), origin=origin_of(request)
        )
    except ServiceError as error:
        return as_response(error)
    return JsonResponse({"version": version})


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
    try:
        title = await service.rename_document(actor=request.member, doc=doc, title=request.POST.get("title", ""), origin=origin_of(request))
    except ServiceError as error:
        return as_response(error)
    return JsonResponse({"title": title})


@require_POST
@workspace_view
async def document_delete(request: WorkspaceRequest, kind: str, doc_id: str) -> HttpResponse:
    if kind not in KINDS:
        raise Http404
    doc = await load_document(request, kind, doc_id)
    conversation = doc.conversation
    own_url = doc.get_absolute_url()
    try:
        await service.delete_document(actor=request.member, doc=doc, origin=origin_of(request))
    except ServiceError as error:
        return as_response(error)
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
    from chat.views import attach_partners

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
        try:
            await service.share_document(
                actor=request.member,
                doc=doc,
                conversation=target,
                note=request.POST.get("note", ""),
                base_url=request.build_absolute_uri("/").rstrip("/"),
                origin=origin_of(request),
            )
        except ServiceError as error:
            return as_response(error)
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
