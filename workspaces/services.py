"""
Write operations that span several rows.

Django's async ORM has no transactions, so these are sync functions wrapped in
`transaction.atomic`. Call them from async views through `sync_to_async`.
"""

from django.contrib.auth.models import AbstractBaseUser
from django.db import transaction

from workspaces.models import Member, Workspace


def join_default_channels(member: Member) -> None:
    # Imported lazily: chat depends on workspaces, not the other way round.
    from chat.services import join_default_channels

    join_default_channels(member)


def display_name_for(user: AbstractBaseUser) -> str:
    return user.get_full_name() or user.get_username()


@transaction.atomic
def create_workspace(*, user: AbstractBaseUser, name: str) -> Workspace:
    """Create a workspace with `user` as its owner and first member, plus #general."""
    workspace = Workspace.objects.create(name=name, slug=Workspace.unique_slug(name))
    owner = Member.objects.create(
        workspace=workspace,
        kind=Member.Kind.HUMAN,
        role=Member.Role.OWNER,
        user=user,
        display_name=display_name_for(user),
    )
    join_default_channels(owner)
    return workspace
