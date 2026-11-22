"""Uploaded files, and the images of link previews."""

from chat.embeds import embed_image_response, get_embed
from chat.models import Canvas, Conversation
from chat.services import uploads as upload_service
from chat.services.errors import NotFound
from chat.uploads import upload_response
from django.http import Http404
from ninja import File, Form, Router, Schema, UploadedFile

from api.auth import ApiRequest
from api.messages_out import base_url, file_url
from api.ratelimit import rate_limit
from api.schemas import errors

router = Router(tags=["files"])
embeds_router = Router(tags=["files"])


class UploadOut(Schema):
    id: int
    name: str
    content_type: str
    size: int
    width: int | None
    height: int | None
    url: str
    conversation: str | None  # The conversation it was uploaded to (a message's file).
    canvas: str | None  # The canvas it belongs to.
    message_ts: str | None  # Set once a message uses it.
    uploaded_by: int | None
    created_at: str


async def upload_out(upload, request: ApiRequest) -> dict:
    conversation_id = canvas_id = message_ts = None
    if upload.message_id:
        message = upload.message
        conversation_id, message_ts = message.conversation.public_id, message.ts
    elif upload.conversation_id:
        conversation_id = await Conversation.objects.filter(pk=upload.conversation_id).values_list("public_id", flat=True).afirst()
    if upload.canvas_id:
        canvas_id = await Canvas.objects.filter(pk=upload.canvas_id).values_list("public_id", flat=True).afirst()
    return {
        "id": upload.pk,
        "name": upload.name,
        "content_type": upload.content_type,
        "size": upload.size,
        "width": upload.width,
        "height": upload.height,
        "url": file_url(upload.pk, base_url(request)),
        "conversation": conversation_id,
        "canvas": canvas_id,
        "message_ts": message_ts,
        "uploaded_by": upload.uploaded_by_id,
        "created_at": upload.created_at.isoformat(),
    }


@router.post("", response={201: UploadOut, **errors(400, 401, 403, 429)}, summary="Upload a file")
@rate_limit("write", cost=2)
async def upload(request: ApiRequest, file: File[UploadedFile], conversation: Form[str | None] = None, canvas: Form[str | None] = None):
    """
    Multipart form: `file`, and either `conversation` (its id: the file is for a message there; send its `id`
    in `files` when posting) or `canvas` (its id: put the file's `url` in the canvas body). Until a message
    uses it, only you can fetch it.
    """
    created = await upload_service.create_upload(
        actor=request.member, file=file, conversation=conversation or None, canvas_id=canvas or None, origin=request.origin
    )
    return 201, await upload_out(created, request)


@router.get("/{upload_id}", response={200: UploadOut, **errors(401, 404, 429)}, summary="A file's details")
@rate_limit("read")
async def get_file(request: ApiRequest, upload_id: int):
    return await upload_out(await upload_service.get_upload(request.member, upload_id), request)


@router.get("/{upload_id}/content", response={200: bytes, **errors(401, 404, 429)}, summary="Download a file")
@rate_limit("read")
async def file_content(request: ApiRequest, upload_id: int, download: bool = False):
    """The bytes. Images are inline unless `download=true`; everything else downloads."""
    upload = await upload_service.get_upload(request.member, upload_id)
    handle = await upload_service.open_upload(upload)
    return upload_response(upload, handle, inline=upload.is_image and not download)


@router.delete("/{upload_id}", response={204: None, **errors(401, 403, 404, 429)}, summary="Delete a file")
@rate_limit("write")
async def delete_file(request: ApiRequest, upload_id: int):
    """Whoever uploaded it, or an admin. A message left with nothing in it is deleted too."""
    await upload_service.delete_upload(actor=request.member, upload_id=upload_id, origin=request.origin)
    return 204, None


@embeds_router.get("/{embed_id}/image", response={200: bytes, **errors(401, 404, 429)}, summary="A link preview's image")
@rate_limit("read")
async def embed_image(request: ApiRequest, embed_id: int):
    """Tether's copy of the preview image, for whoever can read the message it's under."""
    embed = await get_embed(request.member, embed_id)
    try:
        return await embed_image_response(embed)
    except Http404:
        raise NotFound("That preview has no image.") from None
