from collections.abc import Awaitable, Callable
from functools import wraps

from django.http import Http404, HttpResponse

from tether.http import WorkspaceRequest
from workspaces.models import Member

LAST_WORKSPACE_SESSION_KEY = "last_workspace"


def workspace_view(
    view: Callable[..., Awaitable[HttpResponse]],
) -> Callable[..., Awaitable[HttpResponse]]:
    """
    For async views under `/w/<slug>/`. Loads the workspace and the current user's
    Member and sets `request.workspace` and `request.member`.

    Raises 404 (not 403) for non-members and deactivated members, so workspace slugs don't leak.
    """

    @wraps(view)
    async def wrapper(request: WorkspaceRequest, slug: str, *args, **kwargs) -> HttpResponse:
        user = await request.auser()
        if not user.is_authenticated:
            raise Http404
        member = (
            await Member.objects.select_related("workspace")
            .filter(workspace__slug=slug, user=user, deactivated_at=None)
            .afirst()
        )
        if member is None:
            raise Http404
        request.workspace = member.workspace
        request.member = member
        await request.session.aset(LAST_WORKSPACE_SESSION_KEY, slug)
        return await view(request, *args, **kwargs)

    return wrapper
