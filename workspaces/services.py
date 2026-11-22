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
    if not active:
        # Closes the member's open agent event stream now rather than at its next check.
        from chat.events import signal

        transaction.on_commit(lambda: signal(target.workspace_id, "member.deactivated", audience=frozenset({target.pk})))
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
    update_fields = ["display_name", "full_name", "title"]
    if "timezone" in data:  # The API sets it; the profile form doesn't have it.
        member.timezone = data["timezone"]
        update_fields.append("timezone")
    member.save(update_fields=update_fields)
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


@transaction.atomic
def accept_agent_invite(*, token) -> tuple[Member, str]:
    """
    Redeem an agent invite's code (`POST /api/v1/auth/redeem`): create the agent member named
    and titled as the invite says, make whoever invited it its manager (if they're still active),
    join it to the default channels and give it its first API token. Returns the member and the
    raw token, which is shown once. Locks the invite, so it can't be used twice.

    Raises InviteUnusable for an unknown or malformed code, a used, revoked or expired invite,
    and a human invite, without saying which.
    """
    import uuid

    from django.utils import timezone

    from api.subscriptions import create_defaults as create_default_subscriptions
    from api.tokens import issue
    from workspaces.models import Invite

    try:
        code = uuid.UUID(str(token))
    except ValueError:
        raise InviteUnusable from None
    invite = Invite.objects.select_for_update(of=("self",)).select_related("workspace", "created_by").filter(token=code).first()
    if invite is None or not invite.is_usable or invite.kind != Member.Kind.AGENT:
        raise InviteUnusable
    member = Member.objects.create(
        workspace=invite.workspace,
        kind=Member.Kind.AGENT,
        display_name=invite.name,
        title=invite.title,
    )
    if invite.created_by is not None and invite.created_by.is_active:
        member.managers.add(invite.created_by)
    join_default_channels(member)
    create_default_subscriptions(member)  # So it hears about DMs and mentions from the start.
    _, raw = issue(member)
    invite.accepted_at, invite.accepted_by = timezone.now(), member
    invite.save(update_fields=["accepted_at", "accepted_by"])
    return member, raw


@transaction.atomic
def set_managers(*, actor: Member, member: Member, manager_ids: list[int]) -> Member:
    """
    Replace `member`'s managers (the API's `PUT /me/managers`). Every id must be another active
    member of the same workspace, or this raises `Invalid` and changes nothing.
    """
    from chat.services.errors import Forbidden, Invalid

    from workspaces.permissions import can

    if not can(actor, "member.edit_profile", member):
        raise Forbidden("You can't edit this profile.")
    wanted = set(manager_ids)
    managers = list(Member.objects.filter(workspace_id=member.workspace_id, pk__in=wanted, deactivated_at=None).exclude(pk=member.pk))
    if len(managers) != len(wanted):
        raise Invalid("Managers must be other active members of this workspace.", code="unknown_member")
    member.managers.set(managers)
    return member
