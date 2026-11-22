"""
Canvases, drawings and the combined documents listing (section 11.5). Tabs are in `tabs.py`.

Documents are `chat.services.documents`: a document in a conversation is readable by whoever can
read that conversation and editable by its members (not while archived); a standalone one belongs
to the whole workspace. A document the token can't read is a 404, as in the web app. Documents are
addressed by their file id (`F…`), the one in their web URL.
"""

from datetime import datetime
from typing import Any, Literal

from chat import drawing_export
from chat.models import Canvas, Drawing
from chat.notify import permalink
from chat.services import documents as service
from chat.services.errors import Invalid
from django.db.models import Q
from django.http import HttpResponse
from ninja import Field, Query, Router, Schema

from api.auth import ApiRequest
from api.pagination import CursorParams, Page, decode_cursor, encode_cursor, paginate
from api.ratelimit import rate_limit
from api.schemas import MemberOut, errors

canvases_router = Router(tags=["canvases"])
drawings_router = Router(tags=["drawings"])
documents_router = Router(tags=["documents"])


# Schemas -------------------------------------------------------------------------------------


class DocumentOut(Schema):
    """What every document has."""

    id: str = Field(description="The file id (`F…`), as in the document's web URL.")
    title: str
    conversation: str | None = Field(description="Public id of the conversation it lives in. Null: a standalone document, shared by the whole workspace.")
    version: int = Field(description="Bumped on every saved change.")
    created_by: MemberOut | None
    created_at: datetime
    updated_by: MemberOut | None
    updated_at: datetime
    url: str = Field(description="The document's page in the web app. Pasting it in a message makes a card.")

    @staticmethod
    def resolve_id(obj) -> str:
        return obj.public_id

    @staticmethod
    def resolve_conversation(obj) -> str | None:
        return obj.conversation.public_id if obj.conversation_id else None

    @staticmethod
    def resolve_url(obj, context) -> str:
        return context["request"].build_absolute_uri(obj.get_absolute_url())


class CanvasSummary(DocumentOut):
    pass


class CanvasOut(DocumentOut):
    body: str = Field(description="Markdown. See the notes on `GET /canvases/{id}`.")
    can_edit: bool = Field(description="Whether you can save changes: members of its conversation (not while it's archived), or anyone for a standalone canvas.")


class DrawingSummary(DocumentOut):
    pass


class DrawingOut(DocumentOut):
    elements: list[dict[str, Any]] = Field(description="Excalidraw elements in z-order (back to front).")
    can_edit: bool

    @staticmethod
    def resolve_elements(obj) -> list:
        return obj.shown_elements


class DocumentListItem(Schema):
    kind: Literal["canvas", "drawing", "list"]
    id: str
    title: str
    conversation: str | None
    version: int
    updated_by: MemberOut | None
    updated_at: datetime
    url: str

    @staticmethod
    def resolve_id(obj) -> str:
        return obj.public_id

    @staticmethod
    def resolve_conversation(obj) -> str | None:
        return obj.conversation.public_id if obj.conversation_id else None

    @staticmethod
    def resolve_url(obj, context) -> str:
        return context["request"].build_absolute_uri(obj.get_absolute_url())


class TitleIn(Schema):
    title: str = Field(max_length=200, description='The new title. "" goes back to the default ("Untitled canvas").')


class ShareIn(Schema):
    conversation: str = Field(description="Public id of a conversation you're in.")
    note: str = Field("", max_length=2000, description="Text above the link.")


class SharedOut(Schema):
    """The message that was posted. Fetch it with `GET /conversations/{conversation}/messages/{ts}`."""

    ts: str
    conversation: str
    permalink: str


class ConversationFilter(CursorParams):
    conversation: str | None = Field(None, description="Only documents of this conversation (its public id).")


# Helpers -------------------------------------------------------------------------------------


def listing(model, request: ApiRequest, conversation: str | None):
    qs = service.readable_documents(model, request.member).select_related("workspace", "conversation", "created_by", "updated_by")
    if conversation:
        qs = qs.filter(conversation__public_id=conversation)
    return qs


async def share(request: ApiRequest, kind: str, doc_id: str, payload: ShareIn) -> dict:
    doc = await service.get_document(request.member, kind, doc_id)
    message = await service.share_document(
        actor=request.member,
        doc=doc,
        conversation=payload.conversation,
        note=payload.note,
        base_url=request.build_absolute_uri("/").rstrip("/"),
        origin=request.origin,
    )
    conversation = message.conversation
    return {"ts": message.ts, "conversation": conversation.public_id, "permalink": request.build_absolute_uri(permalink(message, conversation))}


# Canvases ------------------------------------------------------------------------------------

CANVAS_MARKDOWN = """
**Markdown in canvases.** `body` is the same Markdown as messages, with a few Tether forms:

- Mentions are `<@12>` (member id 12, from `GET /members`) and, in a message but not much use in a canvas, `<!channel>`. Channels are `<#C0123456789>`.
- Emoji are stored as the character (`🎉`). A `:tada:` shortcode renders as the emoji too, and the editor turns it into the character the next time a human saves.
- Checklists are `- [ ] to do` and `- [x] done` (a human clicks them in the editor; they're read-only on a message).
- Images are Tether uploads only: `![alt](/w/<slug>/uploads/<id>/<name>)`, where the path is a file you uploaded (`POST /files`) to this canvas. Any other image URL is shown as its alt text.
- Headings, lists, tables, code blocks, quotes, bold, italic, strike and links work as usual. Raw HTML is escaped.
"""


@canvases_router.get("", response={200: Page[CanvasSummary], **errors(400, 401, 429)}, summary="List canvases")
@rate_limit("read")
async def list_canvases(request: ApiRequest, filters: Query[ConversationFilter]):
    """Canvases you can read (standalone ones and those of conversations you can read), newest first. Bodies are left out: `GET /canvases/{id}`."""
    return await paginate(listing(Canvas, request, filters.conversation), filters, order_by="-pk")


class CanvasIn(Schema):
    title: str = Field("", max_length=200)
    body: str = Field("", description="Markdown.")
    conversation: str | None = Field(None, description="Public id of a conversation you're in. Omit for a standalone canvas that the whole workspace can edit.")
    pin: bool = Field(False, description="Also add it to the conversation's tabs (needs `conversation`).")


@canvases_router.post("", response={201: CanvasOut, **errors(400, 401, 403, 429)}, summary="Create a canvas")
@rate_limit("write")
async def create_canvas(request: ApiRequest, payload: CanvasIn):
    doc = await service.create_document(
        actor=request.member, kind="canvas", title=payload.title, conversation=payload.conversation, pin=payload.pin, body=payload.body, origin=request.origin
    )
    return 201, doc


@canvases_router.get("/{canvas_id}", response={200: CanvasOut, **errors(401, 404, 429)}, summary="Read a canvas", description=CANVAS_MARKDOWN)
@rate_limit("read")
async def get_canvas(request: ApiRequest, canvas_id: str):
    return await service.get_document(request.member, "canvas", canvas_id)


class CanvasSave(Schema):
    body: str = Field(description="The whole new Markdown body (not a diff).")
    version: int = Field(description="The `version` you read. A save from an older version is refused.")


@canvases_router.put(
    "/{canvas_id}",
    response={200: CanvasOut, **errors(400, 401, 403, 404, 409, 429)},
    summary="Save a canvas",
    description=(
        "Replaces the whole body. Send the `version` you read: if someone saved in between, nothing is written and the "
        "response is `409 stale_version` with the current `version` and `body` next to `code` and `message`. Merge your "
        "change into that body and PUT again with the new version." + CANVAS_MARKDOWN
    ),
)
@rate_limit("write")
async def save_canvas(request: ApiRequest, canvas_id: str, payload: CanvasSave):
    doc = await service.get_document(request.member, "canvas", canvas_id)
    return await service.save_canvas(actor=request.member, doc=doc, body=payload.body, version=payload.version, origin=request.origin)


@canvases_router.patch("/{canvas_id}", response={200: CanvasSummary, **errors(400, 401, 403, 404, 429)}, summary="Rename a canvas")
@rate_limit("write")
async def rename_canvas(request: ApiRequest, canvas_id: str, payload: TitleIn):
    doc = await service.get_document(request.member, "canvas", canvas_id)
    await service.rename_document(actor=request.member, doc=doc, title=payload.title, origin=request.origin)
    return doc


@canvases_router.delete("/{canvas_id}", response={204: None, **errors(401, 403, 404, 429)}, summary="Delete a canvas")
@rate_limit("write")
async def delete_canvas(request: ApiRequest, canvas_id: str):
    """Only its creator and admins can. Its tabs go with it."""
    doc = await service.get_document(request.member, "canvas", canvas_id)
    await service.delete_document(actor=request.member, doc=doc, origin=request.origin)
    return 204, None


@canvases_router.post("/{canvas_id}/share", response={201: SharedOut, **errors(400, 401, 403, 404, 429)}, summary="Share a canvas in a conversation")
@rate_limit("write")
async def share_canvas(request: ApiRequest, canvas_id: str, payload: ShareIn):
    """Posts a link to the canvas (with your note above it) as you, in a conversation you're in. The link shows as a card."""
    return 201, await share(request, "canvas", canvas_id, payload)


# Drawings ------------------------------------------------------------------------------------

DRAWING_ELEMENTS = """
**Elements.** A drawing is a list of [Excalidraw elements](https://docs.excalidraw.com/docs/codebase/json-schema) (JSON objects).
Each element you send needs:

- `id`: a string you choose, unique in the drawing (up to 100 characters). Reusing an existing id edits that element.
- `version`: an integer. **Start at 1 for a new element and send a higher number every time you change it.** An incoming element replaces the stored one with the same `id` only if its `version` is higher (or equal, with a lower `versionNonce`). A change with the same or a lower version is silently ignored (`changed: false`), which is how two people drawing at once both keep their work.
- `versionNonce`: an integer. Any random number works, and send a new one with each change; it only breaks ties between equal versions.
- `type` and the fields that type needs: `rectangle`, `ellipse`, `diamond` need `x`, `y`, `width`, `height`; `line` and `arrow` need `x`, `y` and `points` (`[[0,0],[100,40]]`, relative to x, y); `text` needs `x`, `y`, `text`, and also `fontSize`, `fontFamily` (5 is the hand-drawn Excalifont, 2 Helvetica, 3 Cascadia code) and `width`, `height` (about `0.6 * fontSize` per character, `1.25 * fontSize` per line). Anything else (colours, `strokeWidth`, `roughness`, `seed`...) has a default.
- To put text inside a shape, make a `text` element with `containerId` set to the shape's id, and add `boundElements: [{"type": "text", "id": "<text id>"}]` to the shape.
- To delete an element, send it again with `"isDeleted": true` and a higher `version`. Deleted elements stay in the drawing as tombstones (`include_deleted=true` shows them), so a later change can't bring them back by accident.

Only send the elements you add or change: the others are kept. Elements are drawn in the order they were added; to reorder, give an element an `index` (Excalidraw's fractional index strings, which sort as text).

Minimal rectangle with a label:

```json
{"elements": [
  {"type": "rectangle", "id": "box1", "x": 0, "y": 0, "width": 160, "height": 60, "version": 1, "versionNonce": 101,
   "backgroundColor": "#a5d8ff", "fillStyle": "solid", "boundElements": [{"type": "text", "id": "label1"}]},
  {"type": "text", "id": "label1", "x": 20, "y": 18, "text": "Hello", "fontSize": 20, "fontFamily": 5,
   "width": 60, "height": 25, "containerId": "box1", "version": 1, "versionNonce": 102}
]}
```
"""


@drawings_router.get("", response={200: Page[DrawingSummary], **errors(400, 401, 429)}, summary="List drawings")
@rate_limit("read")
async def list_drawings(request: ApiRequest, filters: Query[ConversationFilter]):
    """Drawings you can read, newest first, without their elements (`GET /drawings/{id}`)."""
    return await paginate(listing(Drawing, request, filters.conversation), filters, order_by="-pk")


class DrawingIn(Schema):
    title: str = Field("", max_length=200)
    elements: list[dict[str, Any]] | None = Field(None, description="Optional starting elements. See `PATCH /drawings/{id}/elements` for what each needs.")
    conversation: str | None = Field(None, description="Public id of a conversation you're in. Omit for a standalone drawing.")
    pin: bool = Field(False, description="Also add it to the conversation's tabs (needs `conversation`).")


@drawings_router.post(
    "",
    response={201: DrawingOut, **errors(400, 401, 403, 429)},
    summary="Create a drawing",
    description="Creates a drawing, optionally with starting elements (see `PATCH /drawings/{id}/elements`).\n" + DRAWING_ELEMENTS,
)
@rate_limit("write")
async def create_drawing(request: ApiRequest, payload: DrawingIn):
    doc = await service.create_document(
        actor=request.member,
        kind="drawing",
        title=payload.title,
        conversation=payload.conversation,
        pin=payload.pin,
        elements=payload.elements,
        origin=request.origin,
    )
    if payload.elements:
        doc = await refreshed(request, doc.public_id)
    doc.shown_elements = service.ordered([e for e in doc.elements if not e.get("isDeleted")])
    return 201, doc


async def refreshed(request: ApiRequest, doc_id: str):
    """The drawing as stored, after re-rendering its preview (best effort: see drawing_export.refresh_preview). `include_deleted` is a query parameter of GET /drawings/{id}: also returns deleted elements (tombstones)."""
    doc = await service.get_document(request.member, "drawing", doc_id)
    await drawing_export.refresh_preview(actor=request.member, doc=doc, origin=request.origin)
    return doc


@drawings_router.get("/{drawing_id}", response={200: DrawingOut, **errors(401, 404, 429)}, summary="Read a drawing")
@rate_limit("read")
async def get_drawing(request: ApiRequest, drawing_id: str, include_deleted: bool = False):
    doc = await service.get_document(request.member, "drawing", drawing_id)
    doc.shown_elements = service.ordered([e for e in doc.elements if include_deleted or not e.get("isDeleted")])
    return doc


class ElementsIn(Schema):
    elements: list[dict[str, Any]] = Field(description="The elements you add or change (not the whole drawing).")


class ElementsSaved(Schema):
    id: str
    version: int = Field(description="The drawing's version. It only goes up if something changed.")
    changed: bool = Field(description="False if every element was ignored for having a version that wasn't newer than the stored one.")


@drawings_router.patch(
    "/{drawing_id}/elements",
    response={200: ElementsSaved, **errors(400, 401, 403, 404, 429)},
    summary="Add or change drawing elements",
    description=(
        "Merges the elements into the drawing, element by element, exactly as the web page does when someone draws: nothing "
        "you leave out is touched, and a higher `version` wins. Open pages update live. The drawing's preview image is "
        "re-rendered afterwards (it takes about a second).\n" + DRAWING_ELEMENTS
    ),
)
@rate_limit("write")
async def patch_elements(request: ApiRequest, drawing_id: str, payload: ElementsIn):
    doc = await service.get_document(request.member, "drawing", drawing_id)
    before = doc.version
    version = await service.save_drawing(actor=request.member, doc=doc, elements=payload.elements, origin=request.origin)
    if version != before:
        await refreshed(request, drawing_id)
    return {"id": drawing_id, "version": version, "changed": version != before}


@drawings_router.patch("/{drawing_id}", response={200: DrawingSummary, **errors(400, 401, 403, 404, 429)}, summary="Rename a drawing")
@rate_limit("write")
async def rename_drawing(request: ApiRequest, drawing_id: str, payload: TitleIn):
    doc = await service.get_document(request.member, "drawing", drawing_id)
    await service.rename_document(actor=request.member, doc=doc, title=payload.title, origin=request.origin)
    return doc


@drawings_router.delete("/{drawing_id}", response={204: None, **errors(401, 403, 404, 429)}, summary="Delete a drawing")
@rate_limit("write")
async def delete_drawing(request: ApiRequest, drawing_id: str):
    """Only its creator and admins can. Its tabs go with it."""
    doc = await service.get_document(request.member, "drawing", drawing_id)
    await service.delete_document(actor=request.member, doc=doc, origin=request.origin)
    return 204, None


@drawings_router.post("/{drawing_id}/share", response={201: SharedOut, **errors(400, 401, 403, 404, 429)}, summary="Share a drawing in a conversation")
@rate_limit("write")
async def share_drawing(request: ApiRequest, drawing_id: str, payload: ShareIn):
    """Posts a link to the drawing (with your note above it) as you, in a conversation you're in."""
    return 201, await share(request, "drawing", drawing_id, payload)


class ExportParams(Schema):
    format: Literal["svg", "png"] = "svg"
    dark: bool = Field(False, description="Dark theme colours.")
    scale: float = Field(1, ge=0.25, le=4, description="PNG only: pixels per drawing unit.")


@drawings_router.get(
    "/{drawing_id}/export",
    response={200: None, **errors(400, 401, 404, 429, 503)},
    summary="Export a drawing as SVG or PNG",
    description=(
        "The drawing as an image (`image/svg+xml` or `image/png`), rendered on the server by Excalidraw itself from the "
        "stored elements, so it is current even if no one has opened the drawing. The SVG embeds its fonts. In the PNG, text "
        "uses a plain sans-serif font instead of the hand-drawn one. If the renderer isn't available (`503 export_unavailable`) "
        "the stored preview is served instead, if the drawing has one (the header `X-Export-Source` says `render` or `preview`). "
        "Rendering costs more than a normal read."
    ),
)
@rate_limit("read", cost=5)
async def export_drawing(request: ApiRequest, drawing_id: str, params: Query[ExportParams]):
    doc = await service.get_document(request.member, "drawing", drawing_id)
    source = "render"
    try:
        svg = await drawing_export.render_svg(doc.elements, dark=params.dark)
    except drawing_export.ExportUnavailable:
        if not doc.preview_svg or params.dark:
            raise
        svg, source = doc.preview_svg, "preview"
    if params.format == "png":
        body, content_type = await drawing_export.render_png(svg, scale=params.scale), "image/png"
    else:
        body, content_type = svg.encode(), "image/svg+xml"
    response = HttpResponse(body, content_type=content_type)
    # Same safety headers as chat.documents.drawing_preview: the SVG holds user-made markup.
    response["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; font-src data:; img-src data:; sandbox"
    response["Cache-Control"] = "private, max-age=0, must-revalidate"
    response["X-Content-Type-Options"] = "nosniff"
    response["X-Export-Source"] = source
    return response


# All documents -------------------------------------------------------------------------------


class DocumentFilters(CursorParams):
    kind: Literal["canvas", "drawing", "list"] | None = None
    conversation: str | None = Field(None, description="Only documents of this conversation (its public id).")


@documents_router.get("", response={200: Page[DocumentListItem], **errors(400, 401, 429)}, summary="List every document you can see")
@rate_limit("read")
async def list_documents(request: ApiRequest, filters: Query[DocumentFilters]):
    """
    Canvases, drawings and lists you can read, most recently edited first: the rail's Files tab
    without the uploaded files (those are in `/files`). `kind` and `id` say which endpoint
    opens each one: `/canvases/{id}`, `/drawings/{id}` or `/lists/{id}`.
    """
    after = None
    if filters.cursor:
        value = decode_cursor(filters.cursor)
        try:
            after = (datetime.fromisoformat(value[0]), str(value[1]))
        except (TypeError, ValueError, IndexError, KeyError):
            raise Invalid("That cursor isn't valid.", code="invalid_cursor") from None
    rows = []
    for kind, model in service.KINDS.items():
        if filters.kind and filters.kind != kind:
            continue
        qs = listing(model, request, filters.conversation)
        if after:
            qs = qs.filter(Q(updated_at__lt=after[0]) | Q(updated_at=after[0], public_id__lt=after[1]))
        async for doc in qs.order_by("-updated_at", "-public_id")[: filters.limit + 1]:
            doc.kind = kind
            rows.append(doc)
    rows.sort(key=lambda d: (d.updated_at, d.public_id), reverse=True)
    more = len(rows) > filters.limit
    rows = rows[: filters.limit]
    last = rows[-1] if more else None
    return {"items": rows, "next_cursor": encode_cursor([last.updated_at.isoformat(), last.public_id]) if last else None}
