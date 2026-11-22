"""You: your profile, and who your managers are."""

import zoneinfo

from asgiref.sync import sync_to_async
from chat.services.errors import Forbidden, Invalid
from ninja import Field, Router, Schema

from api.auth import ApiRequest
from api.ratelimit import rate_limit
from api.schemas import TokenOut, WorkspaceOut, errors
from api.serializers import ProfileOut, load_profile
from workspaces.forms import ProfileForm, field_key
from workspaces.models import Member
from workspaces.permissions import Action, can
from workspaces.services import set_managers, update_profile

router = Router(tags=["me"])


class MeOut(ProfileOut):
    workspace: WorkspaceOut
    token: TokenOut  # The token this call used.

    @staticmethod
    def resolve_token(obj) -> object:
        return obj.current_token


class ProfilePatch(Schema):
    """Send only what changes. `null` or "" clears a field that may be empty."""

    display_name: str | None = Field(None, max_length=80, description="How you show up on messages.")
    full_name: str | None = Field(None, max_length=120)
    title: str | None = Field(None, max_length=150)
    timezone: str | None = Field(None, description='An IANA name such as "Europe/Paris", or "" to clear it.')
    fields: dict[str, str | None] | None = Field(None, description="Custom profile fields: the field's id (from GET /me) to its new value.")


class ManagersIn(Schema):
    managers: list[int] = Field(description="Ids of other active members. Replaces the current list; [] clears it.")


async def me_out(request: ApiRequest) -> Member:
    member = await load_profile(request.member)
    member.current_token = request.token
    return member


@router.get("", response={200: MeOut, **errors(401, 429)}, summary="Your profile")
@rate_limit("read")
async def get_me(request: ApiRequest):
    return await me_out(request)


@router.patch("", response={200: MeOut, **errors(400, 401, 429)}, summary="Edit your profile")
@rate_limit("write")
async def patch_me(request: ApiRequest, payload: ProfilePatch):
    member = request.member
    if not can(member, Action.EDIT_PROFILE, member):
        raise Forbidden("You can't edit this profile.")
    changes = payload.model_dump(exclude_unset=True)
    fields = [f async for f in request.workspace.profile_fields.all()]
    values = {v.field_id: v.value async for v in member.profile_values.all()}
    manager_ids = [pk async for pk in member.managers.values_list("pk", flat=True)]

    details = []
    posted = {
        "display_name": member.display_name,
        "full_name": member.full_name,
        "title": member.title,
        "managers": manager_ids,
        **{field_key(f): values.get(f.pk, "") for f in fields},
    }
    for name in ("display_name", "full_name", "title"):
        if name in changes:
            posted[name] = changes[name] or ""
    by_id = {str(f.pk): f for f in fields}
    for key, value in (changes.get("fields") or {}).items():
        if key not in by_id:
            details.append({"field": f"fields.{key}", "message": "There's no such profile field."})
        else:
            posted[field_key(by_id[key])] = value or ""

    form = ProfileForm(posted, member=member, fields=fields, values=values, candidates=[(pk, "") for pk in manager_ids])
    form.is_valid()
    labels = {field_key(f): f"fields.{f.pk}" for f in fields}
    for name, messages in form.errors.items():
        details += [{"field": labels.get(name, name), "message": message} for message in messages]
    cleaned = dict(form.cleaned_data)
    if "timezone" in changes:
        name = (changes["timezone"] or "").strip()
        try:
            if name:
                zoneinfo.ZoneInfo(name)
            cleaned["timezone"] = name
        except (zoneinfo.ZoneInfoNotFoundError, ValueError, OSError):
            details.append({"field": "timezone", "message": "Not a known IANA time zone, such as Europe/Paris."})
    if details:
        raise Invalid("The profile has errors.", code="invalid", data={"details": details})

    await sync_to_async(update_profile)(member, cleaned, fields)
    return await me_out(request)


@router.put("/managers", response={200: MeOut, **errors(400, 401, 429)}, summary="Set your managers")
@rate_limit("write")
async def put_managers(request: ApiRequest, payload: ManagersIn):
    await sync_to_async(set_managers)(actor=request.member, member=request.member, manager_ids=payload.managers)
    return await me_out(request)
