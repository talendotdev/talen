from django.db import models
from django.db.models import Q
from django.urls import reverse

from chat.ids import LENGTH as PUBLIC_ID_LENGTH
from chat.ids import new_conversation_id

from workspaces.models import Member, Workspace

GENERAL_CHANNEL = "general"


class Conversation(models.Model):
    """
    A channel or a DM. Both share this model so messages, threads and live
    updates are built once.
    """

    class Kind(models.TextChoices):
        CHANNEL = "channel", "Channel"
        DM = "dm", "Direct message"

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="conversations")
    # Used in URLs instead of the database id. Set on first save (see chat.ids).
    public_id = models.CharField(max_length=PUBLIC_ID_LENGTH, unique=True, editable=False)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    # Channels only. Lowercase, no spaces (see chat.forms.ChannelForm). Empty for DMs.
    name = models.CharField(max_length=80, blank=True)
    topic = models.CharField(max_length=250, blank=True)
    # Channels only. The longer "what's this channel about", shown in its details.
    description = models.CharField(max_length=500, blank=True)
    # DMs only: the two member ids, sorted, as "12:34" ("12:12" for a DM with yourself).
    # Unique per workspace, so a pair never has more than one DM (see chat.services.get_or_create_dm).
    dm_key = models.CharField(max_length=41, blank=True)
    created_by = models.ForeignKey(
        Member, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # Channels only. Archived channels are read-only and leave everyone's sidebar.
    archived_at = models.DateTimeField(null=True, blank=True)
    # Channels only. Private channels are invisible to non-members (see chat.access.can_read).
    is_private = models.BooleanField(default=False)
    members = models.ManyToManyField(Member, through="ConversationMember", related_name="conversations")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "name"],
                condition=Q(kind="channel"),
                name="unique_channel_name_per_workspace",
            ),
            models.CheckConstraint(
                condition=Q(kind="dm", name="") | (Q(kind="channel") & ~Q(name="")),
                name="channels_have_names_dms_do_not",
            ),
            models.CheckConstraint(
                condition=(Q(kind="dm") & ~Q(dm_key="")) | Q(kind="channel", dm_key=""),
                name="dms_have_keys_channels_do_not",
            ),
            models.CheckConstraint(condition=Q(kind="channel") | Q(is_private=False), name="only_channels_are_private"),
            models.UniqueConstraint(
                fields=["workspace", "dm_key"],
                condition=Q(kind="dm"),
                name="one_dm_per_member_pair",
            ),
        ]

    def __str__(self) -> str:
        return f"#{self.name}" if self.kind == self.Kind.CHANNEL else f"DM {self.public_id}"

    def save(self, *args, **kwargs):
        if not self.public_id:
            self.public_id = new_conversation_id(self.kind)
        super().save(*args, **kwargs)

    @property
    def is_channel(self) -> bool:
        return self.kind == self.Kind.CHANNEL

    @staticmethod
    def make_dm_key(a: Member, b: Member) -> str:
        return ":".join(str(pk) for pk in sorted([a.pk, b.pk]))

    def dm_partner_id(self, member: Member) -> int:
        """In a DM, the other member's id (or `member`'s own, in a DM with yourself)."""
        ids = [int(pk) for pk in self.dm_key.split(":")]
        others = [pk for pk in ids if pk != member.pk]
        return others[0] if others else member.pk

    def get_absolute_url(self) -> str:
        # Needs `workspace` loaded (select_related) when called from async code.
        return reverse("chat:conversation", kwargs={"slug": self.workspace.slug, "conversation_id": self.public_id})


class SidebarSection(models.Model):
    """A member's own sidebar section (Slack's custom sections), holding channels and DMs."""

    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="sidebar_sections")
    name = models.CharField(max_length=80)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self) -> str:
        return self.name


class ConversationMember(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="memberships")
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="conversation_memberships")
    class Notify(models.TextChoices):
        ALL = "all", "All new posts"
        MENTIONS = "mentions", "Just mentions"
        MUTE = "mute", "Mute and hide"

    joined_at = models.DateTimeField(auto_now_add=True)
    last_read_at = models.DateTimeField(null=True, blank=True)
    # What this member hears about from this conversation (chat.notify). Only meaningful for
    # channels: DMs always notify.
    notify = models.CharField(max_length=10, choices=Notify.choices, default=Notify.MENTIONS)
    # The member's custom sidebar section for it. None: the default Channels or Direct messages.
    section = models.ForeignKey(SidebarSection, on_delete=models.SET_NULL, null=True, blank=True, related_name="memberships")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["conversation", "member"], name="one_membership_per_conversation"),
        ]


class Message(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    author = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="messages")
    body = models.TextField()
    # Thread replies point at their top-level message. Threads are one level deep.
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="replies"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    # Messages with thread replies are soft-deleted (body cleared) so the thread survives.
    # Others are deleted outright.
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            # Paging a conversation's top-level messages by id (see chat.views.load_page).
            models.Index(fields=["conversation", "parent", "-id"], name="message_page_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.author_id}: {self.body[:40]}"


class Reaction(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="reactions")
    # A Member, so agents react the same way humans do.
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="reactions")
    # A single Unicode emoji from chat.emoji (the picker's set), stored as the character.
    emoji = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["message", "member", "emoji"], name="one_reaction_per_emoji_per_member"),
        ]


class Activity(models.Model):
    """
    Something that happened that's for one member: they were mentioned, someone replied in a
    thread they're part of, or someone reacted to their message. The Activity tab lists these,
    and unread mentions badge the sidebar. Created by chat.notify.
    """

    class Kind(models.TextChoices):
        MENTION = "mention", "Mention"
        REPLY = "reply", "Thread reply"
        REACTION = "reaction", "Reaction"

    recipient = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="activity")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="+")
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="+")
    actor = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="+")
    # Mentions: "channel" or "here" when it wasn't a direct mention. Reactions: the emoji.
    detail = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["recipient", "-id"], name="activity_feed_idx"),
            models.Index(fields=["recipient", "conversation", "read_at"], name="activity_unread_idx"),
        ]


class Document(models.Model):
    """
    What canvases and drawings share. A document either belongs to a conversation (a channel's
    canvas, a drawing shared in a DM), so whoever can read that conversation can see it, or
    stands alone in the workspace, visible to everyone in it. See chat.documents.
    """

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="+")
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    title = models.CharField(max_length=200, blank=True)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)
    # Bumped on every saved change. Canvas saves name the version they started from, to detect
    # someone else's change in between.
    version = models.PositiveIntegerField(default=1)

    class Meta:
        abstract = True
        ordering = ["-updated_at"]


class Canvas(Document):
    """A rich-text document, like a Slack canvas. The body is Markdown, like messages."""

    body = models.TextField(blank=True, max_length=200_000)
    # A conversation's own canvas (the Canvas tab). Other canvases can still be shared in it.
    is_conversation_canvas = models.BooleanField(default=False)

    class Meta(Document.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["conversation"], condition=Q(is_conversation_canvas=True), name="one_canvas_per_conversation"
            ),
        ]

    def get_absolute_url(self) -> str:
        return reverse("chat:canvas", kwargs={"slug": self.workspace.slug, "doc_id": self.pk})


class Drawing(Document):
    """An Excalidraw drawing: its scene's elements, merged by element version (chat.documents)."""

    elements = models.JSONField(default=list, blank=True)
    # An SVG export from the last save, for previews. Only ever served with a CSP that blocks scripts.
    preview_svg = models.TextField(blank=True)

    def get_absolute_url(self) -> str:
        return reverse("chat:drawing", kwargs={"slug": self.workspace.slug, "doc_id": self.pk})
