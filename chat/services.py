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
def create_channel(*, workspace: Workspace, creator: Member, name: str, topic: str = "") -> Conversation:
    channel = Conversation.objects.create(
        workspace=workspace,
        kind=Conversation.Kind.CHANNEL,
        name=name,
        topic=topic,
        created_by=creator,
    )
    ConversationMember.objects.create(conversation=channel, member=creator)
    return channel
