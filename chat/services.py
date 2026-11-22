"""
Write operations that span several rows. Sync and atomic: call them from async views
through `sync_to_async` (see docs/backend.md).
"""

from django.db import transaction

from chat.models import GENERAL_CHANNEL, Conversation, ConversationMember
from workspaces.models import Member, Workspace


def ensure_general(workspace: Workspace) -> Conversation:
    general, _ = Conversation.objects.get_or_create(
        workspace=workspace,
        kind=Conversation.Kind.CHANNEL,
        name=GENERAL_CHANNEL,
        defaults={"topic": "Workspace-wide announcements and chat"},
    )
    return general


def join_default_channels(member: Member) -> None:
    """Every member of a workspace is in #general. Call this whenever a member is added."""
    general = ensure_general(member.workspace)
    ConversationMember.objects.get_or_create(conversation=general, member=member)


@transaction.atomic
def create_channel(
    *,
    workspace: Workspace,
    creator: Member,
    name: str,
    topic: str = "",
    description: str = "",
    is_private: bool = False,
) -> Conversation:
    channel = Conversation.objects.create(
        workspace=workspace,
        kind=Conversation.Kind.CHANNEL,
        name=name,
        topic=topic,
        description=description,
        is_private=is_private,
        created_by=creator,
    )
    ConversationMember.objects.create(conversation=channel, member=creator)
    return channel


@transaction.atomic
def get_or_create_dm(a: Member, b: Member) -> Conversation:
    """The DM between two members (or with yourself, when a == b), created if needed."""
    if a.workspace_id != b.workspace_id:
        raise ValueError("DM members must be in the same workspace.")
    dm, created = Conversation.objects.get_or_create(
        workspace_id=a.workspace_id, kind=Conversation.Kind.DM, dm_key=Conversation.make_dm_key(a, b)
    )
    if created:
        for member in {a.pk: a, b.pk: b}.values():
            ConversationMember.objects.create(conversation=dm, member=member)
    return dm
