"""
A conversation's tabs, after Messages in its header (Slack's channel tabs): canvases and
drawings from the conversation, links, and folders of those. Everything a conversation has,
pinned or not, is listed in its Files tab (`conversation_files`).

- The "+" button opens `add_menu`: a new canvas or drawing (chat.documents.document_new, with
  `tab=1`), a link, a folder, or Edit tabs. Clicking a folder opens `folder_menu`, its items.
- Right-clicking a tab opens `tab_menu` (move into or out of a folder, move, remove).
- Members of the conversation change tabs; anyone who can read it sees them. Every change
  publishes `tabs.changed`: open pages re-fetch the bar (`tab_bar`), and the page that made the
  change does the same on the `tether:tabs-changed` trigger (theme/static/js/tether.js).
"""

from django import forms
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
)
from django.shortcuts import render
from django.views.decorators.http import require_http_methods, require_POST

from chat.access import is_participant
from chat.documents import origin_of
from chat.models import Conversation, Tab, Upload
from chat.services import tabs as service
from chat.services.errors import ServiceError, as_response
from chat.services.tabs import MAX_TABS, load_tabs, with_targets  # noqa: F401  (re-exported)
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.permissions import Action, can

TRIGGER = "tether:tabs-changed"


# Loading ---------------------------------------------------------------------------------------


async def active_tab_key(conversation: Conversation, doc) -> str:
    """Which tab a canvas or drawing page highlights: its tab (or the folder holding it), else Files."""
    tab = await Tab.objects.filter(conversation=conversation, **{doc.kind: doc}).afirst()
    if tab is None:
        return "files"
    return f"tab-{tab.folder_id or tab.pk}"


async def tab_context(request: WorkspaceRequest, conversation: Conversation, active: str) -> dict:
    """What the tab bar (chat/conversation_header.html#tabs) needs."""
    if not hasattr(conversation, "is_member"):
        conversation.is_member = await is_participant(request.member, conversation)
    tabs = await load_tabs(conversation)
    return {
        "workspace": request.workspace,
        "conversation": conversation,
        "tab": active,
        "tabs": tabs,
        "folders": [t for t in tabs if t.kind == Tab.Kind.FOLDER],
        "can_edit_tabs": conversation.is_member and not conversation.archived_at,
    }


async def editable_conversation(request: WorkspaceRequest, conversation_id: str) -> Conversation:
    """The conversation (404 if unreadable) when the member may change its tabs; else PermissionError."""
    from chat.views import attach_partners

    try:
        conversation = await service.editable_conversation(request.member, conversation_id)
    except service.Forbidden:
        raise PermissionError from None
    except ServiceError as error:
        as_response(error)  # NotFound: raises Http404.
    await attach_partners([conversation], request.member)
    return conversation


async def get_tab(conversation: Conversation, tab_id: int) -> Tab:
    try:
        return await service.get_tab(conversation, tab_id)
    except ServiceError as error:
        as_response(error)


async def get_folder(conversation: Conversation, folder_id: str | None) -> Tab | None:
    try:
        return await service.get_folder(conversation, folder_id)
    except ServiceError as error:
        as_response(error)


def triggered(response: HttpResponse) -> HttpResponse:
    response["HX-Trigger"] = TRIGGER
    return response


def forbidden() -> HttpResponse:
    return HttpResponseForbidden("Only members of the conversation can change its tabs.")


# The bar and its menus -------------------------------------------------------------------------


@workspace_view
async def tab_bar(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """The tab bar alone (htmx only), with `?active=` highlighted, after a change."""
    from chat.views import get_conversation

    if not request.htmx:
        raise Http404
    conversation = await get_conversation(request, conversation_id)
    active = request.GET.get("active", "messages")
    return render(request, "chat/conversation_header.html#tabs", await tab_context(request, conversation, active))


@workspace_view
async def add_menu(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """The "+" menu (htmx only, shown in #context-menu). `?folder=` adds into that folder."""
    if not request.htmx:
        raise Http404
    try:
        conversation = await editable_conversation(request, conversation_id)
    except PermissionError:
        return forbidden()
    folder = await get_folder(conversation, request.GET.get("folder"))
    return render(request, "chat/tabs.html#add_menu", {"workspace": request.workspace, "conversation": conversation, "folder": folder})


@workspace_view
async def folder_menu(request: WorkspaceRequest, conversation_id: str, tab_id: int) -> HttpResponse:
    """A folder's items, opened by clicking the folder's tab (htmx only)."""
    from chat.views import get_conversation

    if not request.htmx:
        raise Http404
    conversation = await get_conversation(request, conversation_id)
    folder = await get_tab(conversation, tab_id)
    if folder.kind != Tab.Kind.FOLDER:
        raise Http404
    context = await tab_context(request, conversation, "")
    context.update(folder=folder, items=[t async for t in with_targets(folder.items.all())])
    return render(request, "chat/tabs.html#folder_menu", context)


@workspace_view
async def tab_menu(request: WorkspaceRequest, conversation_id: str, tab_id: int) -> HttpResponse:
    """The right-click menu on a tab (htmx only)."""
    from chat.views import get_conversation

    if not request.htmx:
        raise Http404
    conversation = await get_conversation(request, conversation_id)
    tab = await get_tab(conversation, tab_id)
    context = await tab_context(request, conversation, "")
    siblings = [t async for t in Tab.objects.filter(conversation=conversation, folder_id=tab.folder_id).values_list("pk", flat=True)]
    context.update(
        item=tab,
        link=request.build_absolute_uri(tab.document.get_absolute_url()) if tab.document else tab.url,
        folders=[t for t in context["tabs"] if t.kind == Tab.Kind.FOLDER and t.pk != tab.pk],
        first=siblings[:1] == [tab.pk],
        last=siblings[-1:] == [tab.pk],
        can_delete_document=tab.document is not None and can(request.member, Action.DELETE_DOCUMENT, tab.document),
    )
    return render(request, "chat/tabs.html#tab_menu", context)


# Links and folders -----------------------------------------------------------------------------


class LinkForm(forms.Form):
    url = forms.CharField(
        label="Link",
        max_length=2000,
        widget=forms.TextInput(attrs={"placeholder": "https://example.com", "autocomplete": "off", "autofocus": True, "inputmode": "url"}),
    )
    title = forms.CharField(
        label="Name", max_length=200, required=False, widget=forms.TextInput(attrs={"placeholder": "Defaults to the link", "autocomplete": "off"})
    )
    emoji = forms.CharField(max_length=32, required=False, widget=forms.HiddenInput)

    def clean_url(self) -> str:
        try:
            return service.clean_url(self.cleaned_data["url"])
        except service.Invalid as error:
            raise forms.ValidationError(error.message) from None

    def clean_emoji(self) -> str:
        return service.clean_emoji(self.cleaned_data["emoji"])


class FolderForm(forms.Form):
    title = forms.CharField(label="Name", max_length=200, widget=forms.TextInput(attrs={"placeholder": "e.g. Planning", "autocomplete": "off", "autofocus": True}))


@require_http_methods(["GET", "POST"])
@workspace_view
async def tab_form(request: WorkspaceRequest, conversation_id: str, kind: str, tab_id: int | None = None) -> HttpResponse:
    """Modal (htmx only): add or edit a link or a folder. `folder` (POST or GET) adds into a folder."""
    if not request.htmx or kind not in (Tab.Kind.LINK, Tab.Kind.FOLDER):
        raise Http404
    try:
        conversation = await editable_conversation(request, conversation_id)
    except PermissionError:
        return forbidden()
    tab = await get_tab(conversation, tab_id) if tab_id else None
    if tab is not None and tab.kind != kind:
        raise Http404
    folder = await get_folder(conversation, request.POST.get("folder") or request.GET.get("folder")) if tab is None else None
    form_class = LinkForm if kind == Tab.Kind.LINK else FolderForm
    initial = {"url": tab.url, "title": tab.title, "emoji": tab.emoji} if tab else {}
    form = form_class(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        call = {"actor": request.member, "conversation": conversation, "origin": origin_of(request)}
        try:
            if tab is not None:
                await service.edit_tab(**call, tab_id=tab.pk, **data)
            elif kind == Tab.Kind.LINK:
                await service.add_link(**call, folder_id=folder.pk if folder else None, **data)
            else:
                await service.add_folder(**call, folder_id=folder.pk if folder else None, **data)
        except ServiceError as error:
            return as_response(error)
        response = HttpResponse()
        response["HX-Trigger"] = f"{TRIGGER}, tether:close-modal"
        return response
    context = {"workspace": request.workspace, "conversation": conversation, "form": form, "kind": kind, "item": tab, "folder": folder}
    return render(request, "chat/tabs.html#form" if request.method == "POST" else "chat/tabs.html", context)


# Editing ---------------------------------------------------------------------------------------


@workspace_view
async def tabs_edit(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """Modal (htmx only): every tab, to reorder, move into folders, edit and remove."""
    if not request.htmx:
        raise Http404
    try:
        conversation = await editable_conversation(request, conversation_id)
    except PermissionError:
        return forbidden()
    return render(request, "chat/tabs.html#edit", await tab_context(request, conversation, ""))


@require_POST
@workspace_view
async def tab_action(request: WorkspaceRequest, conversation_id: str, tab_id: int) -> HttpResponse:
    """
    POST `action`: remove, left, right (among its siblings), or move (into `folder`, or out to
    the end of the bar if empty). From the Edit tabs modal (`from=edit`), replies with its new
    contents.
    """
    try:
        conversation = await editable_conversation(request, conversation_id)
    except PermissionError:
        return forbidden()
    action = request.POST.get("action")
    call = {"actor": request.member, "conversation": conversation, "tab_id": tab_id, "origin": origin_of(request)}
    try:
        if action == "remove":
            await service.remove_tab(**call)
        elif action in ("left", "right"):
            await service.shift_tab(**call, direction=action)
        elif action == "move":
            await service.move_tab(**call, folder_id=request.POST.get("folder"))
        else:
            return HttpResponseBadRequest("Unknown action.")
    except ServiceError as error:
        return as_response(error)
    if request.POST.get("from") == "edit":
        return triggered(render(request, "chat/tabs.html#edit_body", await tab_context(request, conversation, "")))
    return triggered(HttpResponse())


@require_POST
@workspace_view
async def tab_pin(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """
    POST `kind` (canvas or drawing) and `id` (its public id): add one of the conversation's documents to its
    tabs, or remove it with `remove=1`. Replies with its row in the Files tab.
    """
    try:
        conversation = await editable_conversation(request, conversation_id)
    except PermissionError:
        return forbidden()
    call = {
        "actor": request.member,
        "conversation": conversation,
        "kind": request.POST.get("kind"),
        "doc_id": request.POST.get("id", ""),
        "origin": origin_of(request),
    }
    try:
        doc = await (service.unpin_document if request.POST.get("remove") == "1" else service.pin_document)(**call)
    except ServiceError as error:
        return as_response(error)
    doc.pinned = await Tab.objects.filter(conversation=conversation, **{doc.kind: doc}).aexists()
    doc.can_delete = can(request.member, Action.DELETE_DOCUMENT, doc)
    context = {"workspace": request.workspace, "conversation": conversation, "f": doc, "can_edit_tabs": True}
    return triggered(render(request, "chat/files.html#doc_row", context))


# The Files tab ---------------------------------------------------------------------------------

FILE_FILTERS = [("all", "All"), ("canvas", "Canvases"), ("list", "Lists"), ("drawing", "Drawings"), ("upload", "Files")]


@workspace_view
async def conversation_files(request: WorkspaceRequest, conversation_id: str) -> HttpResponse:
    """A conversation's Files tab: its canvases and drawings (pinned or not) and the files shared in it."""
    from chat.notify import message_url
    from chat.views import get_conversation, header_context, shell_context

    conversation = await get_conversation(request, conversation_id)
    context = await shell_context(request, current=conversation)
    context.update(await header_context(request, conversation, tab="files"))
    pinned = {
        (kind, canvas_id or drawing_id or list_id)
        async for kind, canvas_id, drawing_id, list_id in Tab.objects.filter(
            conversation=conversation, kind__in=[Tab.Kind.CANVAS, Tab.Kind.DRAWING, Tab.Kind.LIST]
        ).values_list("kind", "canvas_id", "drawing_id", "list_id")
    }
    items = []
    from chat.documents import KINDS

    for kind, model in KINDS.items():
        async for doc in model.objects.select_related("workspace", "updated_by").filter(conversation=conversation):
            doc.kind, doc.pinned, doc.sort_at = kind, (kind, doc.pk) in pinned, doc.updated_at
            doc.can_delete = can(request.member, Action.DELETE_DOCUMENT, doc)
            items.append(doc)
    uploads = (
        Upload.objects.select_related("workspace", "uploaded_by", "message__parent")
        .filter(message__conversation=conversation, message__deleted_at=None)
        .order_by("-id")[:200]
    )
    async for upload in uploads:
        upload.kind, upload.sort_at = "upload", upload.created_at
        upload.message_link = message_url(upload.message, conversation)
        upload.can_delete = can(request.member, Action.DELETE_UPLOAD, upload)
        items.append(upload)
    items.sort(key=lambda i: i.sort_at, reverse=True)
    shown = request.GET.get("type", "all")
    context.update(
        files=[i for i in items if shown == "all" or i.kind == shown],
        file_filters=FILE_FILTERS,
        file_filter=shown if shown in dict(FILE_FILTERS) else "all",
        can_edit_tabs=context["conversation"].is_member and not conversation.archived_at,
    )
    return render(request, "chat/files.html", context)
