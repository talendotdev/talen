"""The workspace's people. A token only ever sees its own workspace's members."""

from typing import Literal

from chat.services.errors import NotFound
from django.db.models import Q
from ninja import Field, Query, Router

from api.auth import ApiRequest
from api.pagination import CursorParams, Page, paginate
from api.ratelimit import rate_limit
from api.schemas import MemberOut, errors
from api.serializers import ProfileOut, load_profile
from workspaces.models import Member

router = Router(tags=["members"])


class MemberFilters(CursorParams):
    q: str = Field("", description="Matches names and titles.")
    kind: Literal["human", "agent"] | None = None
    include_deactivated: bool = False


@router.get("", response={200: Page[MemberOut], **errors(400, 401, 429)}, summary="List members")
@rate_limit("read")
async def list_members(request: ApiRequest, filters: Query[MemberFilters]):
    qs = Member.objects.filter(workspace_id=request.workspace.pk)
    if not filters.include_deactivated:
        qs = qs.filter(deactivated_at=None)
    if filters.kind:
        qs = qs.filter(kind=filters.kind)
    if q := filters.q.strip():
        qs = qs.filter(Q(display_name__icontains=q) | Q(full_name__icontains=q) | Q(title__icontains=q))
    return await paginate(qs, filters)


@router.get("/{member_id}", response={200: ProfileOut, **errors(401, 404, 429)}, summary="A member's profile")
@rate_limit("read")
async def get_member(request: ApiRequest, member_id: int):
    member = await Member.objects.filter(workspace_id=request.workspace.pk, pk=member_id).afirst()
    if member is None:
        raise NotFound("No such member.", code="member_not_found")
    return await load_profile(member)
