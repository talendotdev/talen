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

from urllib.parse import urlsplit

from django import forms
from django.core.validators import URLValidator
from django.db.models import Max, Prefetch
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import render
from django.views.decorators.http import require_http_methods, require_POST

from chat.access import is_participant
from chat.live import Event, hub
from chat.models import Canvas, Conversation, Drawing, Tab, Upload
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.permissions import Action, can

MAX_TABS = 50
TRIGGER = "tether:tabs-changed"


# Loading ---------------------------------------------------------------------------------------


def with_targets(qs):
    return qs.select_related("canvas__workspace", "drawing__workspace", "list__workspace")


async def load_tabs(conversation: Conversation) -> list[Tab]:
    """The top-level tabs, in order, each with `children` (a folder's items) loaded."""
    items = Prefetch("items", queryset=with_targets(Tab.objects.all()), to_attr="children")
    return [t async for t in with_targets(conversation.tabs.filter(folder=None)).prefetch_related(items)]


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
    from chat.views import get_conversation

    conversation = await get_conversation(request, conversation_id)
    conversation.is_member = await is_participant(request.member, conversation)
    if not conversation.is_member or conversation.archived_at:
        raise PermissionError
    return conversation


async def get_tab(conversation: Conversation, tab_id: int) -> Tab:
    tab = await with_targets(Tab.objects.filter(conversation=conversation, pk=tab_id)).afirst()
    if tab is None:
        raise Http404
    return tab


async def get_folder(conversation: Conversation, folder_id: str | None) -> Tab | None:
    if not folder_id:
        return None
    try:
        return await Tab.objects.aget(conversation=conversation, pk=int(folder_id), kind=Tab.Kind.FOLDER)
    except (ValueError, Tab.DoesNotExist):
        raise Http404 from None


async def next_position(conversation: Conversation, folder: Tab | None) -> int:
    top = await Tab.objects.filter(conversation=conversation, folder=folder).aaggregate(top=Max("position"))
    return 0 if top["top"] is None else top["top"] + 1


async def add_tab(request: WorkspaceRequest, conversation: Conversation, folder: Tab | None = None, **fields) -> Tab | None:
    """Add a tab at the end (of the folder, if given). None if the conversation has too many."""
    if await Tab.objects.filter(conversation=conversation).acount() >= MAX_TABS:
        return None
    tab = await Tab.objects.acreate(
        conversation=conversation,
        folder=folder,
        position=await next_position(conversation, folder),
        created_by=request.member,
        **fields,
    )
    changed(request, conversation)
    return tab


def changed(request: WorkspaceRequest, conversation: Conversation) -> None:
    """Tell open pages to re-fetch the tab bar."""
    from chat.views import CLIENT_HEADER

    hub.publish(
        request.workspace.pk,
        Event(
            "tabs.changed",
            conversation.pk,
            0,
            origin=request.headers.get(CLIENT_HEADER),
            payload={"conversation": conversation.public_id},
        ),
    )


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
        url = self.cleaned_data["url"].strip()
        if "://" not in url:
            url = f"https://{url}"
        try:
            URLValidator(schemes=["http", "https"])(url)
        except forms.ValidationError:
            raise forms.ValidationError("Enter a web address, like https://example.com.") from None
        return url

    def clean_emoji(self) -> str:
        from chat.emoji import is_emoji

        emoji = self.cleaned_data["emoji"]
        return emoji if emoji and is_emoji(emoji) else ""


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
        if kind == Tab.Kind.LINK and not data["title"]:
            data["title"] = urlsplit(data["url"]).netloc.removeprefix("www.")[:200]
        if tab is None:
            if await add_tab(request, conversation, folder, kind=kind, **data) is None:
                return HttpResponseBadRequest(f"A conversation can have up to {MAX_TABS} tabs.")
        else:
            await Tab.objects.filter(pk=tab.pk).aupdate(**data)
            changed(request, conversation)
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
    tab = await get_tab(conversation, tab_id)
    action = request.POST.get("action")
    if action == "remove":
        await tab.adelete()  # A folder takes its items with it.
    elif action in ("left", "right"):
        siblings = [t async for t in Tab.objects.filter(conversation=conversation, folder_id=tab.folder_id)]
        index = next(i for i, t in enumerate(siblings) if t.pk == tab.pk)
        other = index - 1 if action == "left" else index + 1
        if 0 <= other < len(siblings):
            siblings[index], siblings[other] = siblings[other], siblings[index]
        await renumber(siblings)
    elif action == "move":
        folder = await get_folder(conversation, request.POST.get("folder"))
        if tab.kind == Tab.Kind.FOLDER and folder is not None:
            return HttpResponseBadRequest("Folders can't go inside folders.")
        if folder is None or folder.pk != tab.folder_id:
            tab.folder = folder
            tab.position = await next_position(conversation, folder)
            await tab.asave(update_fields=["folder", "position"])
    else:
        return HttpResponseBadRequest("Unknown action.")
    changed(request, conversation)
    if request.POST.get("from") == "edit":
        return triggered(render(request, "chat/tabs.html#edit_body", await tab_context(request, conversation, "")))
    return triggered(HttpResponse())


async def renumber(tabs: list[Tab]) -> None:
    for position, t in enumerate(tabs):
        if t.position != position:
            t.position = position
            await t.asave(update_fields=["position"])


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
    kind = request.POST.get("kind")
    from chat.documents import KINDS

    if kind not in KINDS:
        return HttpResponseBadRequest("Pin a canvas, a list or a drawing.")
    model = KINDS[kind]
    try:
        doc = await model.objects.select_related("workspace", "updated_by").aget(conversation=conversation, public_id=request.POST.get("id", ""))
    except model.DoesNotExist:
        raise Http404 from None
    existing = Tab.objects.filter(conversation=conversation, **{kind: doc})
    if request.POST.get("remove") == "1":
        await existing.adelete()
        changed(request, conversation)
    elif not await existing.aexists():
        if await add_tab(request, conversation, kind=kind, **{kind: doc}) is None:
            return HttpResponseBadRequest(f"A conversation can have up to {MAX_TABS} tabs.")
    doc.kind, doc.pinned = kind, await existing.aexists()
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
