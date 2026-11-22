"""
Who can read a conversation. Every path that shows conversation content (pages, history,
live events, and later threads, reactions and search) goes through `can_read`.
"""

from chat.models import Conversation, ConversationMember
from workspaces.models import Member


async def is_participant(member: Member, conversation: Conversation) -> bool:
    return await ConversationMember.objects.filter(conversation=conversation, member=member).aexists()


async def can_read(member: Member, conversation: Conversation, *, is_member: bool | None = None) -> bool:
    """Any workspace member reads public channels. DMs are for their participants only."""
    if conversation.workspace_id != member.workspace_id:
        return False
    if conversation.is_channel:
        return True
    if is_member is None:
        is_member = await is_participant(member, conversation)
    return is_member
