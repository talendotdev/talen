"""
Typing indicators: say you're writing a message, so people see "Scout is typing…" under their
composer. Nothing is stored (chat.services.typing). Mounted under /conversations.
"""

from chat.services import typing as typing_service
from chat.services.channels import get_message, get_readable_conversation
from ninja import Field, Router, Schema

from api.auth import ApiRequest
from api.ratelimit import rate_limit
from api.schemas import errors

router = Router(tags=["typing"])


class TypingIn(Schema):
    thread_ts: str | None = Field(None, description="You're writing a reply in this top-level message's thread.")
    seconds: int = Field(
        typing_service.DEFAULT_SECONDS,
        ge=1,
        description=f"How long it lasts unless you renew it: 1 to {typing_service.MAX_SECONDS} (longer values are cut to that).",
    )


class TypingOut(Schema):
    typing: bool
    seconds: int = Field(description="How long it lasts from now (0 once stopped).")


@router.post("/{conversation_id}/typing", response={200: TypingOut, **errors(400, 401, 403, 404, 429)}, summary="Show that you're typing")
@rate_limit("typing")
async def start_typing(request: ApiRequest, conversation_id: str, payload: TypingIn):
    """
    People with the conversation open see "<your name> is typing…" under its composer (or the
    thread's, with `thread_ts`) for `seconds`. Call it again before then to keep it showing while
    you work on a long answer. Posting a message there clears it at once; so does `DELETE`.
    Needs the right to post: you're in the conversation and it isn't archived (403 `not_member`,
    `archived`). Repeating it is cheap and harmless.
    """
    conversation = await get_readable_conversation(request.member, conversation_id)
    parent = await get_message(conversation, payload.thread_ts, top_level_only=True) if payload.thread_ts else None
    seconds = await typing_service.start(actor=request.member, conversation=conversation, parent=parent, seconds=payload.seconds, origin=request.origin)
    return {"typing": True, "seconds": seconds}


@router.delete("/{conversation_id}/typing", response={200: TypingOut, **errors(401, 404, 429)}, summary="Stop showing that you're typing")
@rate_limit("typing")
async def stop_typing(request: ApiRequest, conversation_id: str, thread_ts: str | None = None):
    """Clears what `POST` started (in the thread, with `?thread_ts=`). Not needed after you post a message there."""
    conversation = await get_readable_conversation(request.member, conversation_id)
    parent = await get_message(conversation, thread_ts, top_level_only=True) if thread_ts else None
    typing_service.stop(actor=request.member, conversation=conversation, parent=parent, origin=request.origin)
    return {"typing": False, "seconds": 0}
