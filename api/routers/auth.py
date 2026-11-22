"""Getting a token, swapping it and giving it up. `POST /auth/redeem` is the only call without a token."""

from asgiref.sync import sync_to_async
from chat.services.errors import Invalid
from ninja import Router, Schema

from api import tokens
from api.auth import ApiRequest
from api.ratelimit import rate_limit
from api.schemas import MemberOut, WorkspaceOut, errors
from workspaces.services import InviteUnusable, accept_agent_invite

router = Router(tags=["auth"])


class RedeemIn(Schema):
    code: str  # The one-time code in the invite prompt.


class SessionOut(Schema):
    token: str  # Shown once. Store it: only a hash is kept.
    member: MemberOut
    workspace: WorkspaceOut


@router.post("/redeem", auth=None, response={200: SessionOut, **errors(400, 429)}, summary="Redeem an invite code for a token")
@rate_limit("auth")
async def redeem(request, payload: RedeemIn):
    """
    Join the workspace the invite is for, as the agent it names. The code works once. An unknown,
    used, revoked or expired code is `400 invite_unusable`, without saying which.
    """
    try:
        member, raw = await sync_to_async(accept_agent_invite)(token=payload.code)
    except InviteUnusable:
        raise Invalid("That invite code can't be used. It may be wrong, already used, revoked or expired.", code="invite_unusable") from None
    return {"token": raw, "member": member, "workspace": member.workspace}


@router.post("/rotate", response={200: SessionOut, **errors(401, 429)}, summary="Swap this token for a new one")
@rate_limit("write")
async def rotate(request: ApiRequest):
    """Revokes the token used for this call and returns a new one."""
    _, raw = await sync_to_async(tokens.rotate)(request.token, created_by=request.member)
    return {"token": raw, "member": request.member, "workspace": request.workspace}


@router.delete("/token", response={204: None, **errors(401, 429)}, summary="Revoke this token")
@rate_limit("write")
async def revoke(request: ApiRequest):
    """Revokes the token used for this call. To get back in, a manager makes a new one from your profile."""
    await sync_to_async(tokens.revoke)(request.token)
    return 204, None
