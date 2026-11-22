"""
Conversations as the API shows them, for the conversations, channels and DMs routers: the
output schema, and the queries that fill it for a member (membership, unread state, DM partner).
"""

from datetime import datetime

from chat.models import Activity, Conversation, ConversationMember, Message
from chat.services.channels import attach_partners, get_readable_conversation
from chat.services.errors import NotFound
from django.db.models import Count, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce
from ninja import Field, Schema

from api.schemas import MemberOut
from workspaces.models import Member
from workspaces.permissions import Action, can


class ConversationOut(Schema):
    id: str = Field(description="The public id: C… for channels, D… for DMs.")
    kind: str  # "channel" or "dm"
    name: str | None = Field(description="Channels only.")
    topic: str
    description: str
    is_private: bool
    archived: bool
    created_at: datetime
    created_by: int | None
    member_count: int
    is_member: bool = Field(description="Whether you're in it. You can read public channels without joining, but only members post.")
    notify: str | None = Field(description="Your notification level (all, mentions or mute), for channels you're in.")
    unread: bool = Field(description="Someone else posted a top-level message since you last read it. Always false when you're not in it.")
    mention_count: int = Field(description="Your unread mentions in it.")
    last_read_at: datetime | None
    partner: MemberOut | None = Field(description="DMs only: the other person (you, in a DM with yourself).")
    url: str = Field(description="The web app's path for it.")

    @staticmethod
    def resolve_id(obj) -> str:
        return obj.public_id

    @staticmethod
    def resolve_archived(obj) -> bool:
        return obj.archived_at is not None

    @staticmethod
    def resolve_name(obj) -> str | None:
        return obj.name if obj.is_channel else None

    @staticmethod
    def resolve_created_by(obj) -> int | None:
        return obj.created_by_id

    @staticmethod
    def resolve_url(obj) -> str:
        return obj.get_absolute_url()

    @staticmethod
    def resolve_partner(obj):
        return getattr(obj, "partner", None) if not obj.is_channel else None


def visible_to(member: Member, prefix: str = "") -> Q:
    """
    Which conversations (through the lookup `prefix`, such as "conversation__") the member can read:
    public channels, their own private channels and DMs, and every private channel for admins.
    Same rule as chat.access.can_read, as a filter.
    """
    kind, private = f"{prefix}kind", f"{prefix}is_private"
    mine = ConversationMember.objects.filter(member=member).values("conversation")
    q = Q(**{kind: Conversation.Kind.CHANNEL, private: False}) | Q(**{f"{prefix}pk__in": mine})
    if can(member, Action.VIEW_PRIVATE_CHANNEL):
        q |= Q(**{kind: Conversation.Kind.CHANNEL})
    return q


def conversations_for(member: Member) -> QuerySet:
    """Conversations the member can read, annotated with what `ConversationOut` shows."""
    top_level = Message.objects.filter(conversation=OuterRef("pk"), parent=None, deleted_at=None)
    membership = ConversationMember.objects.filter(conversation=OuterRef("pk"), member=member)
    mentions = (
        Activity.objects.filter(recipient=member, conversation=OuterRef("pk"), kind=Activity.Kind.MENTION, read_at=None)
        .values("conversation")
        .annotate(n=Count("id"))
        .values("n")
    )
    return (
        Conversation.objects.select_related("workspace")
        .filter(visible_to(member), workspace_id=member.workspace_id)
        .annotate(
            member_count=Subquery(
                ConversationMember.objects.filter(conversation=OuterRef("pk"), member__deactivated_at=None)
                .values("conversation")
                .annotate(n=Count("id"))
                .values("n")
            ),
            my_membership=Subquery(membership.values("pk")[:1]),
            notify=Subquery(membership.values("notify")[:1]),
            last_read_at=Subquery(membership.values("last_read_at")[:1]),
            latest_from_others=Subquery(top_level.exclude(author=member).order_by("-created_at").values("created_at")[:1]),
            mention_count=Coalesce(Subquery(mentions), 0),
        )
    )


async def finish(conversations: list[Conversation], member: Member) -> list[Conversation]:
    """Set what the annotations leave: `is_member`, `unread`, `member_count`, and the DM `partner`."""
    for c in conversations:
        c.is_member = c.my_membership is not None
        c.member_count = c.member_count or 0
        c.unread = c.is_member and c.latest_from_others is not None and (c.last_read_at is None or c.latest_from_others > c.last_read_at)
    await attach_partners(conversations, member)
    return conversations


async def load_conversation(member: Member, public_id: str) -> Conversation:
    """One conversation as `ConversationOut` needs it. NotFound unless the member can read it."""
    await get_readable_conversation(member, public_id)  # Raises NotFound the way every other route does.
    conversation = await conversations_for(member).filter(public_id=public_id).afirst()
    if conversation is None:
        raise NotFound("No such conversation.")
    return (await finish([conversation], member))[0]
