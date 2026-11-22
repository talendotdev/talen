"""
Every permission check goes through `can(member, action, obj)`. Views use it to refuse
requests (403), and templates use `{% can member "action" obj as allowed %}` to hide controls.

`can` is pure: it looks only at the objects it's given and never queries the database, so
templates can call it freely. Rules that need a count (a workspace keeps at least one owner)
live in the services that make the change (workspaces.services).

Roles:
- owner: everything.
- admin: everything except deleting the workspace and making or unmaking owners. That
  includes reading and joining every private channel (never DMs).
- member: create channels; edit, archive, delete, make private or public, and remove people
  from channels they created; edit and delete their own messages.
Agents are always members (a database constraint enforces it). Everyone edits their own
profile; admins also edit agents' profiles.

An agent's managers (`Member.managers`, the person who invited it to start with) can do what
admins can for that agent: edit its profile and manage its API tokens (MANAGE_AGENT). `can`
can't query, so the caller loads the agent's manager ids first and puts them on the object:
`agent.manager_ids = frozenset(...)` (`workspaces.profiles.load_managers` does it). Without
that attribute nobody counts as a manager and only admins pass: it fails closed.
"""

from enum import StrEnum
from typing import Any

from workspaces.models import Member


class Action(StrEnum):
    RENAME_WORKSPACE = "workspace.rename"
    DELETE_WORKSPACE = "workspace.delete"
    MANAGE_MEMBERS = "workspace.manage_members"  # See the member admin controls at all.
    INVITE_MEMBERS = "workspace.invite"  # Invite humans and agents, see and revoke pending invites.
    CHANGE_ROLE = "member.change_role"  # obj: the target Member; pass role=<new role>.
    DEACTIVATE_MEMBER = "member.deactivate"  # obj: the target Member. Also covers reactivating.
    MANAGE_PROFILE_FIELDS = "workspace.profile_fields"  # Define the custom profile fields.
    EDIT_PROFILE = "member.edit_profile"  # obj: the Member. Yourself, or an agent if you manage it or are an admin.
    MANAGE_AGENT = "member.manage_agent"  # obj: an agent Member (with `manager_ids`). Its tokens: see, revoke, make new ones.
    CREATE_CHANNEL = "channel.create"
    EDIT_CHANNEL = "channel.edit"  # obj: the channel (name and topic).
    ARCHIVE_CHANNEL = "channel.archive"  # obj: the channel. Also covers unarchiving.
    DELETE_CHANNEL = "channel.delete"  # obj: the channel.
    CHANGE_PRIVACY = "channel.change_privacy"  # obj: the channel. Public to private and back.
    VIEW_PRIVATE_CHANNEL = "channel.view_private"  # obj: a private channel. Read and join it without being added.
    REMOVE_FROM_CHANNEL = "channel.remove_member"  # obj: the channel. Removing yourself is leaving.
    DELETE_DOCUMENT = "document.delete"  # obj: a Canvas, TaskList or Drawing. Its creator, or admins; nobody for the workspace's To-do list.
    DELETE_UPLOAD = "upload.delete"  # obj: an Upload. Whoever uploaded it, or admins.
    EDIT_MESSAGE = "message.edit"  # obj: the Message.
    DELETE_MESSAGE = "message.delete"  # obj: the Message.


def can(member: Member | None, action: str, obj: Any = None, *, role: str | None = None) -> bool:
    action = Action(action)
    if member is None or not member.is_active:
        return False
    if obj is not None and _workspace_id(obj) not in (None, member.workspace_id):
        return False
    is_owner = member.role == Member.Role.OWNER

    match action:
        case Action.DELETE_WORKSPACE:
            return is_owner
        case Action.RENAME_WORKSPACE | Action.MANAGE_MEMBERS | Action.MANAGE_PROFILE_FIELDS | Action.INVITE_MEMBERS:
            return member.is_admin
        case Action.EDIT_PROFILE:
            # Agents can't use a form, so their managers and the workspace's admins speak for them.
            return obj.is_active and (obj.pk == member.pk or _manages_agent(member, obj))
        case Action.MANAGE_AGENT:
            return _manages_agent(member, obj)
        case Action.CHANGE_ROLE:
            return _can_change_role(member, obj, role)
        case Action.DEACTIVATE_MEMBER:
            if not member.is_admin or obj.pk == member.pk:
                return False
            return is_owner or obj.role != Member.Role.OWNER
        case Action.CREATE_CHANNEL:
            return True
        case Action.VIEW_PRIVATE_CHANNEL:
            return member.is_admin and (obj is None or obj.is_channel)
        case Action.EDIT_CHANNEL:
            return obj.is_channel and (member.is_admin or obj.created_by_id == member.pk)
        case Action.ARCHIVE_CHANNEL | Action.DELETE_CHANNEL | Action.CHANGE_PRIVACY | Action.REMOVE_FROM_CHANNEL:
            from chat.models import GENERAL_CHANNEL

            if not obj.is_channel or obj.name == GENERAL_CHANNEL:
                return False
            return member.is_admin or obj.created_by_id == member.pk
        case Action.DELETE_DOCUMENT:
            if getattr(obj, "is_workspace_list", False):
                return False  # The rail's To-do list (chat.tasks.workspace_list).
            return member.is_admin or obj.created_by_id == member.pk
        case Action.DELETE_UPLOAD:
            return member.is_admin or obj.uploaded_by_id == member.pk
        case Action.EDIT_MESSAGE:
            return obj.author_id == member.pk and not obj.deleted_at
        case Action.DELETE_MESSAGE:
            return not obj.deleted_at and (obj.author_id == member.pk or member.is_admin)


def _manages_agent(member: Member, agent: Member) -> bool:
    """Admins, and the agent's managers. `agent.manager_ids` must have been loaded by the caller."""
    if not agent.is_agent or agent.pk == member.pk:
        return False
    return member.is_admin or member.pk in getattr(agent, "manager_ids", ())


def _can_change_role(actor: Member, target: Member, role: str | None) -> bool:
    if role not in Member.Role.values or not actor.is_admin or not target.is_active:
        return False
    if target.is_agent:
        return role == Member.Role.MEMBER
    # Only owners make or unmake owners.
    if Member.Role.OWNER in (role, target.role):
        return actor.role == Member.Role.OWNER
    return True


def _workspace_id(obj: Any) -> int | None:
    """The workspace an object belongs to, from loaded data only (None when unknown)."""
    if hasattr(obj, "workspace_id"):
        return obj.workspace_id
    # Messages belong to a workspace through their conversation. Read it only if it's already
    # loaded: a lazy load here would be a sync query, which raises in async views and templates.
    # Views load messages through the member's own workspace, so an unknown value is safe.
    from chat.models import Message

    if isinstance(obj, Message) and Message.conversation.is_cached(obj):
        return obj.conversation.workspace_id
    return None
