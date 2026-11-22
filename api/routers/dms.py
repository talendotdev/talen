"""Direct messages. Sending to one is a normal message post to its conversation."""

from chat.services import channels as channel_service
from chat.services.errors import Invalid
from ninja import Field, Router, Schema

from api.auth import ApiRequest
from api.conversations_out import ConversationOut, load_conversation
from api.ratelimit import rate_limit
from api.schemas import errors
from workspaces.models import Member

router = Router(tags=["dms"])


class DmIn(Schema):
    member: int = Field(description="The other person's member id. Your own id opens your notes-to-self DM.")


@router.post("", response={200: ConversationOut, **errors(400, 401, 429)}, summary="Get or create a DM")
@rate_limit("write")
async def open_dm(request: ApiRequest, payload: DmIn):
    """Returns the existing DM with that person, or makes it."""
    other = await Member.objects.filter(workspace_id=request.workspace.pk, pk=payload.member).afirst()
    if other is None:
        raise Invalid("Unknown member.", code="unknown_member")
    dm = await channel_service.open_dm(request.member, other)
    return await load_conversation(request.member, dm.public_id)
