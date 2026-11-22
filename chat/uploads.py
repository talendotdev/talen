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
import mimetypes
import re
import unicodedata

from asgiref.sync import sync_to_async
from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse, StreamingHttpResponse
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_POST

from chat.access import can_read, is_participant
from chat.models import Canvas, Conversation, Message, Upload
from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.models import Member
from workspaces.permissions import Action, can

MAX_PER_MESSAGE = 10
IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}
CHUNK = 256 * 1024
# How big an image shows under a message, at most (chat.views.attach_uploads).
PREVIEW_BOX = 360


def clean_name(name: str) -> str:
    """A filename safe to store and show: no directories or control characters, at most 255 characters."""
    name = unicodedata.normalize("NFC", name).replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().lstrip(".") or "file"
    if len(name) > 200:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: 190] + dot + ext[:9]) if dot else name[:200]
    return name


def inspect_image(file) -> tuple[str, int, int] | None:
    """(content type, width, height) if the file is an image we show inline, else None."""
    from PIL import Image

    try:
        file.seek(0)
        with Image.open(file) as image:
            kind, (width, height) = image.format, image.size
            image.verify()
    except Exception:  # Not an image, a broken one, or a decompression bomb.
        return None
    finally:
        file.seek(0)
    return (IMAGE_TYPES[kind], width, height) if kind in IMAGE_TYPES else None


def public(upload: Upload) -> dict:
    return {
        "id": upload.pk,
        "name": upload.name,
        "size": upload.size,
        "url": upload.get_absolute_url(),
        "is_image": upload.is_image,
        "width": upload.width,
        "height": upload.height,
    }


@require_POST
@workspace_view
async def upload_new(request: WorkspaceRequest) -> JsonResponse:
    """
    POST `file` with `conversation` (a public id, for a message) or `canvas` (an id). Replies
    with the upload as JSON.
    """
    from chat.documents import load_document

    file = request.FILES.get("file")
    if file is None:
        return HttpResponseBadRequest("Send a file.")
    if file.size > settings.MAX_UPLOAD_BYTES:
        return HttpResponseBadRequest(f"Files can be up to {settings.MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    target = {}
    if public_id := request.POST.get("conversation"):
        conversation = await Conversation.objects.filter(workspace=request.workspace, public_id=public_id).afirst()
        if conversation is None or conversation.archived_at or not await is_participant(request.member, conversation):
            return HttpResponseForbidden("You can only upload to conversations you're in.")
        target["conversation"] = conversation
    elif canvas_id := request.POST.get("canvas"):
        try:
            canvas = await load_document(request, "canvas", int(canvas_id))
        except ValueError:
            raise Http404 from None
        if not canvas.can_edit:
            return HttpResponseForbidden("You can't edit this canvas.")
        target["canvas"] = canvas
    else:
        return HttpResponseBadRequest("Say where the file goes: `conversation` or `canvas`.")

    name = clean_name(file.name or "file")
    image = await sync_to_async(inspect_image)(file)
    if image:
        content_type, width, height = image
    else:
        content_type, width, height = (mimetypes.guess_type(name)[0] or "application/octet-stream"), None, None
    file.name = name
    upload = await Upload.objects.acreate(
        workspace=request.workspace,
        uploaded_by=request.member,
        file=file,
        name=name,
        content_type=content_type[:100],
        size=file.size,
        width=width,
        height=height,
        **target,
    )
    upload.workspace = request.workspace
    return JsonResponse(public(upload), status=201)


async def can_see(member: Member, upload: Upload) -> bool:
    if upload.message_id:
        message = await Message.objects.select_related("conversation").aget(pk=upload.message_id)
        return message.deleted_at is None and await can_read(member, message.conversation)
    if upload.canvas_id:
        canvas = await Canvas.objects.select_related("conversation").aget(pk=upload.canvas_id)
        return canvas.conversation is None or await can_read(member, canvas.conversation)
    return upload.uploaded_by_id == member.pk


@workspace_view
async def upload_file(request: WorkspaceRequest, upload_id: int, name: str) -> StreamingHttpResponse:
    """The file itself. Images show inline; `?download=1` (or any other file) downloads."""
    upload = await Upload.objects.filter(pk=upload_id, workspace=request.workspace).afirst()
    if upload is None or not await can_see(request.member, upload):
        raise Http404
    try:
        handle = await sync_to_async(upload.file.open)("rb")
    except FileNotFoundError:
        raise Http404 from None

    async def chunks():
        try:
            while chunk := await asyncio.to_thread(handle.read, CHUNK):
                yield chunk
        finally:
            await asyncio.to_thread(handle.close)

    inline = upload.is_image and request.GET.get("download") != "1"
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
    from chat.views import publish

    upload = await Upload.objects.select_related("message__conversation").filter(pk=upload_id, workspace=request.workspace).afirst()
    if upload is None or not await can_see(request.member, upload):
        raise Http404
    if not can(request.member, Action.DELETE_UPLOAD, upload):
        return HttpResponseForbidden("Only whoever shared a file, or an admin, can delete it.")
    message = upload.message
    await upload.adelete()
    if message is not None:
        empty = not message.body and not await message.uploads.aexists()
        if empty and not await message.replies.aexists():
            publish(request, "message.deleted", message)
            await message.adelete()
        else:
            publish(request, "message.updated", message)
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
