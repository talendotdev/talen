"""
A conversation's tabs (section 11.5): canvases, drawings and lists pinned to its header, links, and
folders. Mounted on the same prefix as the conversations router, so the paths are
`/conversations/{id}/tabs…`. Anyone who can read the conversation lists its tabs; members change
them (not while it's archived). Services: `chat.services.tabs`.
"""

from typing import Literal

from chat.models import Tab
from chat.services import tabs as service
from chat.services.errors import Invalid, NotFound
from ninja import Field, Router, Schema

from api.auth import ApiRequest
from api.ratelimit import rate_limit
from api.schemas import errors

router = Router(tags=["tabs"])


class TabOut(Schema):
    id: int
    kind: Literal["canvas", "drawing", "list", "link", "folder"]
    title: str = Field(description="A document tab shows its document's title.")
    url: str = Field(description="A link's address, or a document tab's web page. Empty for folders.")
    emoji: str
    position: int
    folder: int | None = Field(description="Id of the folder it's in. Null for top-level tabs.")
    document: str | None = Field(description="The pinned document's file id (`F…`), for canvas, drawing and list tabs.")
    items: list["TabOut"] | None = Field(description="A folder's tabs, in order. Null for other kinds.")

    @staticmethod
    def target(obj):
        return obj.canvas or obj.drawing or obj.list if obj.kind in ("canvas", "drawing", "list") else None

    @staticmethod
    def resolve_title(obj) -> str:
        doc = TabOut.target(obj)
        return doc.title if doc else obj.title

    @staticmethod
    def resolve_url(obj, context) -> str:
        doc = TabOut.target(obj)
        return context["request"].build_absolute_uri(doc.get_absolute_url()) if doc else obj.url

    @staticmethod
    def resolve_folder(obj) -> int | None:
        return obj.folder_id

    @staticmethod
    def resolve_document(obj) -> str | None:
        doc = TabOut.target(obj)
        return doc.public_id if doc else None

    @staticmethod
    def resolve_items(obj) -> list | None:
        return list(getattr(obj, "children", [])) if obj.kind == "folder" else None


class TabsOut(Schema):
    items: list[TabOut]


class TabIn(Schema):
    kind: Literal["link", "folder", "canvas", "drawing", "list"]
    title: str = Field("", max_length=200, description="A link's name (defaults to the site's name) or a folder's name (required). Document tabs show the document's title.")
    url: str = Field("", max_length=2000, description="A link's address. https:// is assumed.")
    emoji: str = Field("", max_length=32, description="A link's emoji.")
    document: str | None = Field(None, description="For canvas, drawing and list tabs: the file id of one of this conversation's documents. Pinning one that's already a tab changes nothing.")
    folder: int | None = Field(None, description="Id of a folder to put it in. Folders can't go inside folders.")


class TabPatch(Schema):
    """Send only what changes. Setting `folder` moves the tab (null moves it out to the end of the bar)."""

    title: str | None = Field(None, max_length=200, description="Links and folders only.")
    url: str | None = Field(None, max_length=2000, description="Links only.")
    emoji: str | None = Field(None, max_length=32, description="Links only. \"\" clears it.")
    folder: int | None = Field(None, description="Move into this folder, or null to move out.")
    shift: Literal["left", "right"] | None = Field(None, description="Move one place among its siblings.")


class OrderIn(Schema):
    tab_ids: list[int] = Field(description="Every tab in that place, once each, in the new order.")
    folder: int | None = Field(None, description="Order this folder's items. Omit to order the top-level tabs.")


async def all_tabs(request: ApiRequest, conversation_id: str) -> list[Tab]:
    return await service.list_tabs(actor=request.member, conversation=conversation_id)


def flatten(tabs: list[Tab]):
    for tab in tabs:
        yield tab
        yield from getattr(tab, "children", [])


async def one(request: ApiRequest, conversation_id: str, tab_id: int) -> Tab:
    tab = next((t for t in flatten(await all_tabs(request, conversation_id)) if t.pk == tab_id), None)
    if tab is None:
        raise NotFound("No such tab.")
    return tab


@router.get("/{conversation_id}/tabs", response={200: TabsOut, **errors(401, 404, 429)}, summary="A conversation's tabs")
@rate_limit("read")
async def list_tabs(request: ApiRequest, conversation_id: str):
    """The tab bar in order after Messages. Folders carry their `items`. Every canvas, drawing and list of the conversation is in `GET /documents?conversation=…`, pinned or not."""
    return {"items": await all_tabs(request, conversation_id)}


@router.post("/{conversation_id}/tabs", response={201: TabOut, **errors(400, 401, 403, 404, 429)}, summary="Add a tab")
@rate_limit("write")
async def add_tab(request: ApiRequest, conversation_id: str, payload: TabIn):
    actor, origin = request.member, request.origin
    if payload.kind == "link":
        tab = await service.add_link(
            actor=actor, conversation=conversation_id, url=payload.url, title=payload.title, emoji=payload.emoji, folder_id=payload.folder, origin=origin
        )
    elif payload.kind == "folder":
        tab = await service.add_folder(actor=actor, conversation=conversation_id, title=payload.title, folder_id=payload.folder, origin=origin)
    else:
        if not payload.document:
            raise Invalid("Say which document to pin.", code="document_required")
        doc = await service.pin_document(actor=actor, conversation=conversation_id, kind=payload.kind, doc_id=payload.document, origin=origin)
        tab = next(t for t in flatten(await all_tabs(request, conversation_id)) if getattr(t, payload.kind + "_id", None) == doc.pk)
        if payload.folder:  # pin_document pins at the top level.
            await service.move_tab(actor=actor, conversation=conversation_id, tab_id=tab.pk, folder_id=payload.folder, origin=origin)
    return 201, await one(request, conversation_id, tab.pk)


@router.post("/{conversation_id}/tabs/order", response={200: TabsOut, **errors(400, 401, 403, 404, 429)}, summary="Reorder tabs")
@rate_limit("write")
async def order_tabs(request: ApiRequest, conversation_id: str, payload: OrderIn):
    await service.reorder_tabs(actor=request.member, conversation=conversation_id, tab_ids=payload.tab_ids, folder_id=payload.folder, origin=request.origin)
    return {"items": await all_tabs(request, conversation_id)}


@router.patch("/{conversation_id}/tabs/{int:tab_id}", response={200: TabOut, **errors(400, 401, 403, 404, 429)}, summary="Edit, move or shift a tab")
@rate_limit("write")
async def patch_tab(request: ApiRequest, conversation_id: str, tab_id: int, payload: TabPatch):
    actor, origin = request.member, request.origin
    sent = payload.model_fields_set
    if sent & {"title", "url", "emoji"}:
        await service.edit_tab(
            actor=actor, conversation=conversation_id, tab_id=tab_id, title=payload.title, url=payload.url, emoji=payload.emoji, origin=origin
        )
    if "folder" in sent:
        await service.move_tab(actor=actor, conversation=conversation_id, tab_id=tab_id, folder_id=payload.folder, origin=origin)
    if payload.shift:
        await service.shift_tab(actor=actor, conversation=conversation_id, tab_id=tab_id, direction=payload.shift, origin=origin)
    return await one(request, conversation_id, tab_id)


@router.delete("/{conversation_id}/tabs/{int:tab_id}", response={204: None, **errors(401, 403, 404, 429)}, summary="Remove a tab")
@rate_limit("write")
async def delete_tab(request: ApiRequest, conversation_id: str, tab_id: int):
    """Removing a document's tab doesn't delete the document (it stays in the Files tab). Removing a folder removes its tabs."""
    await service.remove_tab(actor=request.member, conversation=conversation_id, tab_id=tab_id, origin=request.origin)
    return 204, None
