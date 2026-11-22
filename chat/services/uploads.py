"""
Uploaded files: creating one from a file object, who can see it, deleting it, opening it.

A file belongs to a conversation (until it's attached to a message: only the uploader sees it
until then) or to a canvas. See chat.uploads for how files are served.
"""

import mimetypes
import re
import unicodedata

from asgiref.sync import sync_to_async
from django.conf import settings

from chat.access import can_read
from chat.events import deleted_payload, emit
from chat.models import Canvas, Message, Upload
from chat.services import tabs as tab_service
from chat.services.errors import Forbidden, Invalid, NotFound
from workspaces.models import Member
from workspaces.permissions import Action, can

IMAGE_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif", "WEBP": "image/webp"}


def clean_name(name: str) -> str:
    """A filename safe to store and show: no directories or control characters, at most 255 characters."""
    name = unicodedata.normalize("NFC", name).replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().lstrip(".") or "file"
    if len(name) > 200:
        stem, dot, ext = name.rpartition(".")
        name = (stem[:190] + dot + ext[:9]) if dot else name[:200]
    return name


def inspect_image(file) -> tuple[str, int, int] | None:
    """(content type, width, height) if the file is an image we show inline, else None."""
    from PIL import Image

    try:
        file.seek(0)
        with Image.open(file) as image:
            kind, (width, height) = image.format, image.size
            image.verify()
    except Exception:  # noqa: BLE001  Not an image, a broken one, or a decompression bomb.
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


async def create_upload(
    *, actor: Member, file, conversation=None, canvas_id: str | None = None, origin: str | None = None
) -> Upload:
    """
    Store `file` (a Django `UploadedFile`) for a message in `conversation` (an object or public
    id; the actor must be in it) or for the canvas `canvas_id` (the actor must be able to edit
    it). `origin` is accepted for symmetry: nothing is announced until a message uses the file.
    """
    from chat.services.documents import get_document

    if file is None:
        raise Invalid("Send a file.", code="no_file")
    if file.size > settings.MAX_UPLOAD_BYTES:
        raise Invalid(f"Files can be up to {settings.MAX_UPLOAD_BYTES // (1024 * 1024)} MB.", code="too_large")
    target = {}
    if conversation:
        target["conversation"] = await tab_service.member_conversation(actor, conversation, "You can only upload to conversations you're in.")
    elif canvas_id:
        canvas = await get_document(actor, "canvas", canvas_id)
        if not canvas.can_edit:
            raise Forbidden("You can't edit this canvas.", code="read_only")
        target["canvas"] = canvas
    else:
        raise Invalid("Say where the file goes: `conversation` or `canvas`.", code="no_target")

    name = clean_name(file.name or "file")
    image = await sync_to_async(inspect_image)(file)
    if image:
        content_type, width, height = image
    else:
        content_type, width, height = (mimetypes.guess_type(name)[0] or "application/octet-stream"), None, None
    file.name = name
    upload = await Upload.objects.acreate(
        workspace_id=actor.workspace_id,
        uploaded_by=actor,
        file=file,
        name=name,
        content_type=content_type[:100],
        size=file.size,
        width=width,
        height=height,
        **target,
    )
    upload.workspace = actor.workspace
    return upload


async def can_see(member: Member, upload: Upload) -> bool:
    """Whoever can read its message's conversation or its canvas; before that, the uploader."""
    if upload.message_id:
        message = await Message.objects.select_related("conversation").aget(pk=upload.message_id)
        return message.deleted_at is None and await can_read(member, message.conversation)
    if upload.canvas_id:
        canvas = await Canvas.objects.select_related("conversation").aget(pk=upload.canvas_id)
        return canvas.conversation is None or await can_read(member, canvas.conversation)
    return upload.uploaded_by_id == member.pk


async def get_upload(actor: Member, upload_id: int) -> Upload:
    """The upload, or NotFound if it doesn't exist or the actor can't see it."""
    upload = (
        await Upload.objects.select_related("workspace", "message__conversation")
        .filter(pk=upload_id, workspace_id=actor.workspace_id)
        .afirst()
    )
    if upload is None or not await can_see(actor, upload):
        raise NotFound("No such file.")
    return upload


async def open_upload(upload: Upload):
    """The stored file, open for reading in binary (the caller closes it). NotFound if it's gone from disk."""
    try:
        return await sync_to_async(upload.file.open)("rb")
    except FileNotFoundError:
        raise NotFound("No such file.") from None


async def delete_upload(*, actor: Member, upload_id: int, origin: str | None = None) -> None:
    """
    Delete a file: one still in the composer, or one already shared (whoever uploaded it, or
    admins). A shared one leaves its message, and a message left with nothing in it goes too.
    """
    upload = await get_upload(actor, upload_id)
    if not can(actor, Action.DELETE_UPLOAD, upload):
        raise Forbidden("Only whoever shared a file, or an admin, can delete it.")
    message = upload.message
    await upload.adelete()
    if message is None:
        return
    gone = not message.body and not await message.uploads.aexists() and not await message.replies.aexists()
    await emit(
        message.conversation.workspace_id,
        "message.deleted" if gone else "message.updated",
        conversation_id=message.conversation_id,
        message_id=message.pk,
        origin=origin,
        parent_id=message.parent_id,
        payload=await deleted_payload(message) if gone else None,
        actor_id=actor.pk,
    )
    if gone:
        await message.adelete()
