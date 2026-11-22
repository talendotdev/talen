"""
Member profiles: the hover card, the profile pane, editing your profile, and the custom profile
fields admins define. Templates are in workspaces/profile.html and its siblings.
"""

from datetime import date

from asgiref.sync import sync_to_async
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods, require_POST
from django_htmx.http import HttpResponseClientRefresh

from api import tokens

from tether.http import WorkspaceRequest
from workspaces.access import workspace_view
from workspaces.forms import ProfileFieldForm, ProfileForm
from workspaces.models import Member, ProfileField
from workspaces.permissions import Action, can
from workspaces.services import update_profile


async def get_member(request: WorkspaceRequest, member_id: int) -> Member:
    member = await request.workspace.members.filter(pk=member_id).afirst()
    if member is None:
        raise Http404
    member.workspace = request.workspace
    if member.is_agent:
        await load_manager_ids(member)
    return member


async def load_manager_ids(agent: Member) -> Member:
    """
    Put `manager_ids` on an agent, which `can()` needs for its manager rules (it can't query).
    Without it only admins pass those checks.
    """
    agent.manager_ids = frozenset([pk async for pk in agent.managers.values_list("pk", flat=True)])
    return agent


async def profile_entries(member: Member) -> list[dict]:
    """The member's filled-in custom fields, in the workspace's order, ready to display."""
    values = {v.field_id: v.value async for v in member.profile_values.all()}
    entries = []
    async for field in ProfileField.objects.filter(workspace_id=member.workspace_id):
        value = values.get(field.pk)
        if not value:
            continue
        entry = {"field": field, "value": value}
        if field.kind == ProfileField.Kind.DATE:
            try:
                entry["date"] = date.fromisoformat(value)
            except ValueError:
                continue
        entries.append(entry)
    return entries


async def people(qs) -> list[Member]:
    return [m async for m in qs.filter(deactivated_at=None).order_by("display_name")]


async def profile_context(request: WorkspaceRequest, member: Member) -> dict:
    return {
        "workspace": request.workspace,
        "member": request.member,
        "profile": member,
        "can_edit": can(request.member, Action.EDIT_PROFILE, member),
        "can_manage": can(request.member, Action.MANAGE_AGENT, member),
    }


@workspace_view
async def profile_card(request: WorkspaceRequest, member_id: int) -> HttpResponse:
    """The card shown when hovering a name or avatar (htmx only, see tether.js)."""
    if not request.htmx:
        raise Http404
    member = await get_member(request, member_id)
    return render(request, "workspaces/profile.html#card", await profile_context(request, member))


@workspace_view
async def profile_pane(request: WorkspaceRequest, member_id: int) -> HttpResponse:
    """The full profile, in the right-hand pane (htmx only)."""
    if not request.htmx:
        return redirect(request.workspace)
    member = await get_member(request, member_id)
    context = await profile_context(request, member)
    context.update(
        entries=await profile_entries(member),
        managers=await people(member.managers.all()),
        reports=await people(member.reports.all()),
    )
    if context["can_manage"]:
        context["tokens"] = await token_list(member)
    return render(request, "workspaces/profile.html#pane", context)


async def token_list(agent: Member) -> list:
    return [t async for t in agent.tokens.all()]


async def tokens_response(request: WorkspaceRequest, agent: Member, **extra) -> HttpResponse:
    context = await profile_context(request, agent)
    return render(request, "workspaces/profile.html#tokens", {**context, "tokens": await token_list(agent), **extra})


@require_http_methods(["GET", "POST"])
@workspace_view
async def agent_tokens(request: WorkspaceRequest, member_id: int) -> HttpResponse:
    """
    The tokens section of an agent's profile (htmx only), for its managers and admins. POST makes a
    new token and shows it once, with a copy button: only its hash is stored.
    """
    agent = await get_manager_target(request, member_id)
    if request.method == "POST":
        _, raw = await sync_to_async(tokens.issue)(agent, created_by=request.member)
        return await tokens_response(request, agent, new_token=raw)
    return await tokens_response(request, agent)


@require_POST
@workspace_view
async def agent_token_revoke(request: WorkspaceRequest, member_id: int, token_id: int) -> HttpResponse:
    agent = await get_manager_target(request, member_id)
    token = await agent.tokens.filter(pk=token_id).afirst()
    if token is None:
        raise Http404
    await sync_to_async(tokens.revoke)(token)
    return await tokens_response(request, agent)


async def get_manager_target(request: WorkspaceRequest, member_id: int) -> Member:
    """The agent for a token action, once the viewer may manage it (404 for humans, 403 otherwise)."""
    if not request.htmx:
        raise Http404
    agent = await get_member(request, member_id)
    if not agent.is_agent:
        raise Http404
    if not can(request.member, Action.MANAGE_AGENT, agent):
        raise PermissionDenied
    return agent


@workspace_view
async def profile_edit(request: WorkspaceRequest, member_id: int) -> HttpResponse:
    """Modal (htmx only): edit a profile. Saving reloads the page, since names show everywhere."""
    if not request.htmx:
        return redirect(request.workspace)
    member = await get_member(request, member_id)
    if not can(request.member, Action.EDIT_PROFILE, member):
        return HttpResponseForbidden("You can't edit this profile.")
    fields = [f async for f in request.workspace.profile_fields.all()]
    values = {v.field_id: v.value async for v in member.profile_values.all()}
    member.manager_list = [m async for m in member.managers.all()]
    candidates = [
        (m.pk, m.display_name)
        async for m in request.workspace.members.filter(deactivated_at=None).exclude(pk=member.pk).order_by("display_name")
    ]
    form = ProfileForm(request.POST or None, member=member, fields=fields, values=values, candidates=candidates)
    if request.method == "POST" and form.is_valid():
        await sync_to_async(update_profile)(member, form.cleaned_data, fields)
        return HttpResponseClientRefresh()
    template = "workspaces/profile_edit.html#form" if request.method == "POST" else "workspaces/profile_edit.html"
    return render(
        request, template, {"form": form, "profile": member, "workspace": request.workspace, "member": request.member}
    )


@workspace_view
async def profile_fields(request: WorkspaceRequest) -> HttpResponse:
    """
    Modal (htmx only) for admins: the workspace's custom profile fields.
    POST `action`: add (with `label` and `kind`), delete, up or down (with `field`).
    """
    if not request.htmx:
        return redirect(request.workspace)
    if not can(request.member, Action.MANAGE_PROFILE_FIELDS):
        return HttpResponseForbidden("Only admins can change profile fields.")
    form = ProfileFieldForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "add":
            form = ProfileFieldForm(request.POST)
            if form.is_valid():
                count = await request.workspace.profile_fields.acount()
                await ProfileField.objects.acreate(
                    workspace=request.workspace, position=count, **form.cleaned_data
                )
                form = ProfileFieldForm()
        elif action in ("delete", "up", "down"):
            fields = [f async for f in request.workspace.profile_fields.all()]
            index = next((i for i, f in enumerate(fields) if str(f.pk) == request.POST.get("field")), None)
            if index is None:
                return HttpResponseBadRequest("Unknown field.")
            if action == "delete":
                await fields.pop(index).adelete()
            else:
                other = index - 1 if action == "up" else index + 1
                if 0 <= other < len(fields):
                    fields[index], fields[other] = fields[other], fields[index]
            for position, field in enumerate(fields):
                if field.position != position:
                    field.position = position
                    await field.asave(update_fields=["position"])
        else:
            return HttpResponseBadRequest("Unknown action.")
    context = {
        "workspace": request.workspace,
        "fields": [f async for f in request.workspace.profile_fields.all()],
        "form": form,
    }
    template = "workspaces/profile_fields.html#body" if request.method == "POST" else "workspaces/profile_fields.html"
    return render(request, template, context)


@workspace_view
async def person_menu(request: WorkspaceRequest, member_id: int) -> HttpResponse:
    """The right-click menu on a name or avatar (htmx only)."""
    if not request.htmx:
        raise Http404
    member = await get_member(request, member_id)
    return render(request, "workspaces/profile.html#menu", await profile_context(request, member))
