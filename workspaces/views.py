from asgiref.sync import sync_to_async
from django.http import HttpResponse
from django.shortcuts import redirect, render

from tether.http import HtmxHttpRequest, WorkspaceRequest
from workspaces.access import LAST_WORKSPACE_SESSION_KEY, workspace_view
from workspaces.forms import WorkspaceForm
from workspaces.models import Workspace
from workspaces.services import create_workspace


async def user_workspaces(user) -> list[Workspace]:
    return [w async for w in Workspace.objects.filter(members__user=user).order_by("name")]


async def index(request: HtmxHttpRequest) -> HttpResponse:
    """Send the user to the workspace they used last, or to the workspace list."""
    user = await request.auser()
    workspaces = Workspace.objects.filter(members__user=user)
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
    has_workspaces = await Workspace.objects.filter(members__user=user).aexists()
    return render(request, "workspaces/new.html", {"form": form, "has_workspaces": has_workspaces})


@workspace_view
async def home(request: WorkspaceRequest) -> HttpResponse:
    # "-kind" sorts humans before agents.
    members = [m async for m in request.workspace.members.order_by("-kind", "display_name")]
    user = await request.auser()
    return render(
        request,
        "workspaces/home.html",
        {
            "workspace": request.workspace,
            "member": request.member,
            "members": members,
            "workspaces": await user_workspaces(user),
        },
    )
