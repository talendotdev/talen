"""Request types for annotating views. They only add attributes that middleware or decorators set."""

from typing import TYPE_CHECKING

from django.http import HttpRequest
from django_htmx.middleware import HtmxDetails

if TYPE_CHECKING:
    from workspaces.models import Member, Workspace


class HtmxHttpRequest(HttpRequest):
    htmx: HtmxDetails


class WorkspaceRequest(HtmxHttpRequest):
    """Set by `workspaces.access.workspace_view`."""

    workspace: "Workspace"
    member: "Member"
