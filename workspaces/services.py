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


class RuleError(Exception):
    """A change that's allowed in principle but would break a workspace rule. The message is shown to the user."""


def _check(actor: Member, action: str, obj=None, **kwargs) -> None:
    from django.core.exceptions import PermissionDenied

    from workspaces.permissions import can

    if not can(actor, action, obj, **kwargs):
        raise PermissionDenied


def _other_active_owners(target: Member) -> bool:
    return (
        Member.objects.filter(workspace_id=target.workspace_id, role=Member.Role.OWNER, deactivated_at=None)
        .exclude(pk=target.pk)
        .exists()
    )


@transaction.atomic
def change_role(*, actor: Member, target: Member, role: str) -> Member:
    _check(actor, "member.change_role", target, role=role)
    target = Member.objects.select_for_update().get(pk=target.pk)
    if target.role == Member.Role.OWNER and role != Member.Role.OWNER and not _other_active_owners(target):
        raise RuleError("A workspace needs at least one owner. Make someone else an owner first.")
    target.role = role
    target.save(update_fields=["role"])
    return target


@transaction.atomic
def set_active(*, actor: Member, target: Member, active: bool) -> Member:
    """Deactivate (remove from the workspace) or reactivate a member. Their messages stay."""
    from django.utils import timezone

    _check(actor, "member.deactivate", target)
    target = Member.objects.select_for_update().get(pk=target.pk)
    if not active and target.role == Member.Role.OWNER and not _other_active_owners(target):
        raise RuleError("A workspace needs at least one owner.")
    target.deactivated_at = None if active else timezone.now()
    target.save(update_fields=["deactivated_at"])
    return target


def rename_workspace(*, actor: Member, workspace: Workspace, name: str) -> Workspace:
    _check(actor, "workspace.rename")
    workspace.name = name
    workspace.save(update_fields=["name"])
    return workspace


@transaction.atomic
def delete_workspace(*, actor: Member, workspace: Workspace) -> None:
    """Deletes every channel, DM, message and membership in it. Users themselves stay."""
    _check(actor, "workspace.delete")
    workspace.delete()


@transaction.atomic
def update_profile(member: Member, data: dict, fields) -> Member:
    """Save a validated ProfileForm's `cleaned_data` for `member`."""
    from workspaces.forms import field_key
    from workspaces.models import ProfileValue

    member.display_name = data["display_name"]
    member.full_name = data["full_name"]
    member.title = data["title"]
    member.save(update_fields=["display_name", "full_name", "title"])
    member.managers.set(
        Member.objects.filter(workspace=member.workspace_id, pk__in=data["managers"], deactivated_at=None).exclude(pk=member.pk)
    )
    for field in fields:
        value = data[field_key(field)]
        if hasattr(value, "isoformat"):
            value = value.isoformat()
        value = (value or "").strip()
        if value:
            ProfileValue.objects.update_or_create(member=member, field=field, defaults={"value": value})
        else:
            ProfileValue.objects.filter(member=member, field=field).delete()
    return member


class InviteUnusable(Exception):
    """The invite was used, revoked or expired in the meantime."""


@transaction.atomic
def accept_invite(*, invite_id: int, user: AbstractBaseUser) -> Member:
    """
    Join a workspace with a human invite: add `user` as a member named as the invite says, or
    reactivate them if they had been removed. Locks the invite, so it can't be used twice.
    """
    from django.utils import timezone

    from workspaces.models import Invite

    invite = Invite.objects.select_for_update().select_related("workspace").get(pk=invite_id)
    if not invite.is_usable or invite.kind != Member.Kind.HUMAN:
        raise InviteUnusable
    member = Member.objects.filter(workspace=invite.workspace, user=user).first()
    if member is None:
        member = Member.objects.create(
            workspace=invite.workspace,
            kind=Member.Kind.HUMAN,
            user=user,
            display_name=invite.name or display_name_for(user),
            full_name=invite.name,
            title=invite.title,
        )
    elif member.deactivated_at:
        member.deactivated_at = None
        member.title = member.title or invite.title
        member.save(update_fields=["deactivated_at", "title"])
    join_default_channels(member)
    invite.accepted_at, invite.accepted_by = timezone.now(), member
    invite.save(update_fields=["accepted_at", "accepted_by"])
    return member
