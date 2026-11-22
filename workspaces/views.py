from asgiref.sync import sync_to_async
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST
from django_htmx.http import HttpResponseClientRedirect

from tether.http import HtmxHttpRequest, WorkspaceRequest
from workspaces.access import LAST_WORKSPACE_SESSION_KEY, workspace_view
from workspaces.forms import WorkspaceForm
from workspaces.models import Member, Workspace
from workspaces.permissions import Action, can
from workspaces.services import RuleError, change_role, create_workspace, delete_workspace, rename_workspace, set_active


async def user_workspaces(user) -> list[Workspace]:
    return [w async for w in active_workspaces(user).order_by("name")]


def active_workspaces(user):
    """Workspaces where `user` has an active membership."""
    return Workspace.objects.filter(members__user=user, members__deactivated_at=None)


async def index(request: HtmxHttpRequest) -> HttpResponse:
    """Send the user to the workspace they used last, or to the workspace list."""
    user = await request.auser()
    workspaces = active_workspaces(user)
    last_slug = await request.session.aget(LAST_WORKSPACE_SESSION_KEY)
    if last_slug and (workspace := await workspaces.filter(slug=last_slug).afirst()):
        return redirect(workspace)
    if (count := await workspaces.acount()) == 1:
        return redirect(await workspaces.afirst())
    return redirect("workspaces:list" if count else "workspaces:new")


async def workspace_list(request: HtmxHttpRequest) -> HttpResponse:
    user = await request.auser()
    return render(request, "workspaces/list.html", {"workspaces": await user_workspaces(user)})


async def workspace_new(request: HtmxHttpRequest) -> HttpResponse:
    user = await request.auser()
    form = WorkspaceForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        workspace = await sync_to_async(create_workspace)(user=user, name=form.cleaned_data["name"])
        return redirect(workspace)
    has_workspaces = await active_workspaces(user).aexists()
    return render(request, "workspaces/new.html", {"form": form, "has_workspaces": has_workspaces})


# Members and workspace settings (modals in the workspace shell, htmx only) -------------------



def with_admin_controls(actor: Member, target: Member) -> Member:
    """Set `role_choices` (roles the actor may give the target, current one included) and `can_toggle_active`."""
    target.role_choices = [
        (value, label)
        for value, label in Member.Role.choices
        if value == target.role or can(actor, Action.CHANGE_ROLE, target, role=value)
    ]
    target.can_toggle_active = can(actor, Action.DEACTIVATE_MEMBER, target)
    return target


def render_member_row(request: WorkspaceRequest, target: Member, error: str = "") -> HttpResponse:
    return render(
        request,
        "workspaces/members.html#row",
        {"m": with_admin_controls(request.member, target), "member": request.member, "workspace": request.workspace, "error": error},
    )


@workspace_view
async def members_manage(request: WorkspaceRequest) -> HttpResponse:
    if not request.htmx:
        return redirect(request.workspace)
    members = [
        with_admin_controls(request.member, m)
        async for m in request.workspace.members.order_by("deactivated_at", "-kind", "display_name")
    ]
    from workspaces.invites import invites_context

    context = {"members": members, "member": request.member, "workspace": request.workspace}
    if can(request.member, Action.INVITE_MEMBERS):
        context.update(await invites_context(request))
    return render(request, "workspaces/members.html", context)


async def get_target(request: WorkspaceRequest, member_id: int) -> Member:
    from django.http import Http404

    target = await request.workspace.members.filter(pk=member_id).afirst()
    if target is None:
        raise Http404
    return target


@require_POST
@workspace_view
async def member_role(request: WorkspaceRequest, member_id: int) -> HttpResponse:
    target = await get_target(request, member_id)
    role = request.POST.get("role", "")
    if role not in Member.Role.values:
        return HttpResponseBadRequest("Unknown role.")
    try:
        target = await sync_to_async(change_role)(actor=request.member, target=target, role=role)
    except PermissionDenied:
        return HttpResponseForbidden("You can't give that role.")
    except RuleError as error:
        return render_member_row(request, target, str(error))
    if target.pk == request.member.pk:
        # Your own controls change with your role, so reload the whole page.
        return HttpResponseClientRedirect(request.workspace.get_absolute_url())
    return render_member_row(request, target)


@require_POST
@workspace_view
async def member_active(request: WorkspaceRequest, member_id: int) -> HttpResponse:
    target = await get_target(request, member_id)
    try:
        target = await sync_to_async(set_active)(
            actor=request.member, target=target, active=request.POST.get("active") == "1"
        )
    except PermissionDenied:
        return HttpResponseForbidden("You can't change this member.")
    except RuleError as error:
        return render_member_row(request, target, str(error))
    return render_member_row(request, target)


@workspace_view
async def workspace_settings(request: WorkspaceRequest) -> HttpResponse:
    if not request.htmx:
        return redirect(request.workspace)
    if not can(request.member, Action.RENAME_WORKSPACE):
        return HttpResponseForbidden("Only admins can change workspace settings.")
    form = WorkspaceForm(request.POST or None, initial={"name": request.workspace.name})
    if request.method == "POST" and form.is_valid():
        await sync_to_async(rename_workspace)(
            actor=request.member, workspace=request.workspace, name=form.cleaned_data["name"]
        )
        return HttpResponseClientRedirect(request.workspace.get_absolute_url())
    template = "workspaces/settings.html#form" if request.method == "POST" else "workspaces/settings.html"
    return render(request, template, {"form": form, "member": request.member, "workspace": request.workspace})


@require_POST
@workspace_view
async def workspace_delete(request: WorkspaceRequest) -> HttpResponse:
    if not can(request.member, Action.DELETE_WORKSPACE):
        return HttpResponseForbidden("Only owners can delete a workspace.")
    if request.POST.get("confirm", "").strip() != request.workspace.name:
        return HttpResponseBadRequest("Type the workspace name to confirm.")
    await sync_to_async(delete_workspace)(actor=request.member, workspace=request.workspace)
    return redirect("index")