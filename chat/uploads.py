"""
Uploaded files: attachments on messages, and images and files in canvases.

The composer and canvases upload as soon as a file is picked, pasted or dropped
(theme/static/js/uploads.js), then refer to it by id:
- Messages send the ids as `upload` with the message; chat.views attaches the sender's
  pending uploads from that conversation (`attach_to_message`). Until then only the uploader
  can fetch the file.
- Canvases put the file's URL in the body (`![name](url)` for images, a link otherwise).

Who can fetch a file (`upload_file`): whoever can read its message's conversation, or its
canvas. Files are never served from MEDIA_ROOT directly. Only files Pillow reads as PNG, JPEG,
GIF or WebP are shown inline (as images); everything else downloads, under a CSP sandbox, so an
uploaded HTML or SVG file can't run in Tether's origin.
"""

import asyncio

from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST

from chat.documents import origin_of
from chat.models import Conversation, Message, Upload
from chat.services import uploads as service
from chat.services.errors import ServiceError, as_response
from chat.services.uploads import (  # noqa: F401  (re-exported)
    IMAGE_TYPES,
    can_see,
    clean_name,
    inspect_image,
    public,
)
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view

MAX_PER_MESSAGE = 10
CHUNK = 256 * 1024
# How big an image shows under a message, at most (chat.views.attach_uploads).
PREVIEW_BOX = 360


@require_POST
@workspace_view
async def upload_new(request: WorkspaceRequest) -> JsonResponse:
    """
    POST `file` with `conversation` (a public id, for a message) or `canvas` (its public id). Replies
    with the upload as JSON.
    """
    try:
        upload = await service.create_upload(
            actor=request.member,
            file=request.FILES.get("file"),
            conversation=request.POST.get("conversation") or None,
            canvas_id=request.POST.get("canvas") or None,
            origin=origin_of(request),
        )
    except ServiceError as error:
        return as_response(error)
    return JsonResponse(public(upload), status=201)


@workspace_view
async def upload_file(request: WorkspaceRequest, upload_id: int, name: str) -> StreamingHttpResponse:
    """The file itself. Images show inline; `?download=1` (or any other file) downloads."""
    try:
        upload = await service.get_upload(request.member, upload_id)
        handle = await service.open_upload(upload)
    except ServiceError as error:
        return as_response(error)

    return upload_response(upload, handle, inline=upload.is_image and request.GET.get("download") != "1")


def upload_response(upload: Upload, handle, *, inline: bool) -> StreamingHttpResponse:
    """
    Stream an open upload with the headers that keep it from running in Tether's origin
    (shared by the web app and the agent API). Closes `handle` when done.
    """

    async def chunks():
        try:
            while chunk := await asyncio.to_thread(handle.read, CHUNK):
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    response = StreamingHttpResponse(chunks(), content_type=upload.content_type if inline else "application/octet-stream")
    response["Content-Length"] = str(upload.size)
    response["Content-Disposition"] = content_disposition_header(not inline, upload.name)
    response["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; sandbox"
    response["X-Content-Type-Options"] = "nosniff"
    # Private to the viewer, but it never changes: an upload's URL always means the same file.
    response["Cache-Control"] = "private, max-age=31536000, immutable"
    return response


@require_POST
@workspace_view
async def upload_delete(request: WorkspaceRequest, upload_id: int) -> HttpResponse:
    """
    Delete a file: one in the composer before sending (JSON reply), or one already shared
    (whoever uploaded it, or admins). A shared one leaves its message, and a message left with
    nothing in it goes too. htmx requests get an `HX-Refresh` for the page they came from.
    """
    try:
        await service.delete_upload(actor=request.member, upload_id=upload_id, origin=origin_of(request))
    except ServiceError as error:
        return as_response(error)
    if request.htmx:
        response = HttpResponse()
        response["HX-Refresh"] = "true"
        return response
    return JsonResponse({"deleted": upload_id})


def requested_ids(request) -> list[int]:
    ids = []
    for value in request.POST.getlist("upload")[:MAX_PER_MESSAGE]:
        try:
            ids.append(int(value))
        except ValueError:
            continue
    return ids


async def pending(request: WorkspaceRequest, conversation: Conversation) -> list[int]:
    """The ids, among those sent as `upload`, of the sender's unsent files in this conversation."""
    ids = requested_ids(request)
    if not ids:
        return []
    qs = Upload.objects.filter(pk__in=ids, uploaded_by=request.member, conversation=conversation, message=None)
    return [pk async for pk in qs.values_list("pk", flat=True)]


async def attach_to_message(upload_ids: list[int], message: Message) -> None:
    if upload_ids:
        await Upload.objects.filter(pk__in=upload_ids, message=None).aupdate(message=message)


def preview_size(upload: Upload) -> tuple[int, int]:
    """An image's size under a message: fits PREVIEW_BOX, never bigger than the image."""
    scale = min(1, PREVIEW_BOX / max(upload.width, 1), PREVIEW_BOX / max(upload.height, 1))
    return max(1, round(upload.width * scale)), max(1, round(upload.height * scale))


async def attach_uploads(messages: list[Message]) -> None:
    """Set `attachments` on each message: its files, with images' preview sizes."""
    by_id = {m.pk: m for m in messages}
    for m in messages:
        m.attachments = []
    if not by_id:
        return
    async for upload in Upload.objects.select_related("workspace").filter(message_id__in=by_id):
        if upload.is_image:
            upload.preview_width, upload.preview_height = preview_size(upload)
        by_id[upload.message_id].attachments.append(upload)
