"""
Who can read a conversation. Every path that shows conversation content (pages, history,
live events, and later threads, reactions and search) goes through `can_read`.
"""

from chat.models import Conversation, ConversationMember
from workspaces.models import Member
from workspaces.permissions import Action, can


async def is_participant(member: Member, conversation: Conversation) -> bool:
    return await ConversationMember.objects.filter(conversation=conversation, member=member).aexists()


async def can_read(member: Member, conversation: Conversation, *, is_member: bool | None = None) -> bool:
    """Any workspace member reads public channels. Private channels are for their members and admins; DMs for their members only."""
    if conversation.workspace_id != member.workspace_id:
        return False
    if conversation.is_channel and not conversation.is_private:
        return True
    if conversation.is_channel and can(member, Action.VIEW_PRIVATE_CHANNEL, conversation):
        return True  # Admins read every private channel (workspaces.permissions).
    if is_member is None:
        is_member = await is_participant(member, conversation)
    return is_member
