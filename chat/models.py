import os
from uuid import uuid4

from django.db import models
from django.db.models import Q
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.urls import reverse

from chat.ids import LENGTH as PUBLIC_ID_LENGTH
from chat.ids import TS_LENGTH, new_conversation_id, new_file_id, new_message_ts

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
    # Its Slack-style ID: a timestamp, unique in the conversation (chat.ids). Used in URLs.
    ts = models.CharField(max_length=TS_LENGTH, default=new_message_ts, editable=False)
    # Thread replies point at their top-level message. Threads are one level deep.
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="replies"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    # Messages with thread replies are soft-deleted (body cleared) so the thread survives.
    # Others are deleted outright.
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Optional, chosen by the sender (the agent API's `client_msg_id`): a retry with the same id
    # returns the message it already made instead of posting it twice.
    client_msg_id = models.CharField(max_length=64, blank=True)

    class Meta:
        indexes = [
            # Paging a conversation's top-level messages by id (see chat.views.load_page).
            models.Index(fields=["conversation", "parent", "-id"], name="message_page_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["conversation", "ts"], name="one_message_per_ts"),
            models.UniqueConstraint(
                fields=["conversation", "author", "client_msg_id"],
                condition=~Q(client_msg_id=""),
                name="one_message_per_client_msg_id",
            ),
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
    # Used in URLs instead of the database id: F and 10 random characters (chat.ids).
    public_id = models.CharField(max_length=PUBLIC_ID_LENGTH, unique=True, default=new_file_id, editable=False)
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

    def get_absolute_url(self) -> str:
        return reverse("chat:canvas", kwargs={"slug": self.workspace.slug, "doc_id": self.public_id})


class Drawing(Document):
    """An Excalidraw drawing: its scene's elements, merged by element version (chat.documents)."""

    elements = models.JSONField(default=list, blank=True)
    # An SVG export from the last save, for previews. Only ever served with a CSP that blocks scripts.
    preview_svg = models.TextField(blank=True)

    def get_absolute_url(self) -> str:
        return reverse("chat:drawing", kwargs={"slug": self.workspace.slug, "doc_id": self.public_id})


class TaskList(Document):
    """
    A to-do list, after Vercel Board's tasks: people (and, later, agents) add tasks, claim one
    under a lease while they work on it, and complete it. Tasks can wait on others. See chat.tasks.
    """

    # The workspace's own list: the rail's To-do tab (chat.tasks.workspace_list). One per
    # workspace, standalone (everyone in it can see and edit it), and never deleted.
    is_workspace_list = models.BooleanField(default=False)

    class Meta(Document.Meta):
        constraints = [
            models.UniqueConstraint(fields=["workspace"], condition=Q(is_workspace_list=True), name="one_workspace_list"),
        ]

    def get_absolute_url(self) -> str:
        return reverse("chat:list", kwargs={"slug": self.workspace.slug, "doc_id": self.public_id})


class Task(models.Model):
    """
    One task in a TaskList. Its status isn't stored but follows from its fields (`status`):
    done, claimed (someone holds an unexpired lease), blocked (a task it depends on isn't done)
    or ready. An expired lease frees the task without anyone having to release it.
    """

    class Status(models.TextChoices):
        CLAIMED = "claimed", "In progress"
        READY = "ready", "Ready"
        BLOCKED = "blocked", "Blocked"
        DONE = "done", "Done"

    task_list = models.ForeignKey(TaskList, on_delete=models.CASCADE, related_name="tasks")
    # Shown as #12 and used in URLs. Counts up within the list, never reused.
    number = models.PositiveIntegerField()
    # Markdown, like messages: can span lines and have lists, mentions and emoji.
    title = models.CharField(max_length=2000)
    notes = models.TextField(blank=True, max_length=20_000)  # Markdown.
    # Free-form: "urgent", or key=value pairs like "kind=bug" (as in Vercel Board).
    labels = models.JSONField(default=list, blank=True)
    # This task can't start until these are done.
    depends_on = models.ManyToManyField("self", symmetrical=False, related_name="dependents", blank=True)
    claimed_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    lease_until = models.DateTimeField(null=True, blank=True)
    # Set by the scheduler (chat.scheduler) once it has warned the holder that the lease is
    # about to run out, and once it has announced that it ran out. Claiming and renewing clear
    # both, so each lease gets one warning and one expiry at most.
    lease_warned_at = models.DateTimeField(null=True, blank=True)
    lease_expired_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)
    done_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["number"]
        indexes = [
            # The scheduler's scan for leases about to run out.
            models.Index(fields=["lease_until"], condition=Q(claimed_by__isnull=False), name="task_lease_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["task_list", "number"], name="one_task_per_number"),
        ]

    def __str__(self) -> str:
        return f"#{self.number} {self.title}"

    @property
    def is_claimed(self) -> bool:
        from django.utils import timezone

        return self.done_at is None and self.claimed_by_id is not None and self.lease_until is not None and self.lease_until > timezone.now()


class TaskEvent(models.Model):
    """What happened to a task, and who did it: its activity log. Comments are events too."""

    class Kind(models.TextChoices):
        CREATED = "created", "created this"
        CLAIMED = "claimed", "claimed this"
        RENEWED = "renewed", "renewed their claim"
        RELEASED = "released", "released their claim"
        COMPLETED = "completed", "marked this done"
        REOPENED = "reopened", "reopened this"
        EDITED = "edited", "edited this"
        COMMENTED = "commented", "commented"

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="events")
    actor = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, related_name="+")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    # A comment's Markdown, or a detail for the others ("for 1 hour", "added the label urgent").
    body = models.TextField(blank=True, max_length=8000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]


class Tab(models.Model):
    """
    A tab in a conversation's header, after Messages (Slack's channel tabs): one of the
    conversation's canvases or drawings, a link (an emoji, a name and a URL), or a folder of
    those. Folders hold items one level deep. Everything else the conversation has is in its
    Files tab. See chat.tabs.
    """

    class Kind(models.TextChoices):
        CANVAS = "canvas", "Canvas"
        DRAWING = "drawing", "Drawing"
        LIST = "list", "List"
        LINK = "link", "Link"
        FOLDER = "folder", "Folder"

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="tabs")
    # In a folder, the folder. Ordered by `position` among the folder's items (or the top-level tabs).
    folder = models.ForeignKey("self", on_delete=models.CASCADE, null=True, blank=True, related_name="items")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    canvas = models.ForeignKey(Canvas, on_delete=models.CASCADE, null=True, blank=True, related_name="tabs")
    drawing = models.ForeignKey(Drawing, on_delete=models.CASCADE, null=True, blank=True, related_name="tabs")
    # Named like the kind, as `canvas` and `drawing` are, so code can say Tab(**{kind: doc}).
    list = models.ForeignKey(TaskList, on_delete=models.CASCADE, null=True, blank=True, related_name="tabs")
    # Links and folders. Canvases and drawings show their own title.
    title = models.CharField(max_length=200, blank=True)
    url = models.URLField(max_length=2000, blank=True)
    emoji = models.CharField(max_length=32, blank=True)
    position = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["position", "id"]
        constraints = [
            models.UniqueConstraint(fields=["conversation", "canvas"], condition=Q(canvas__isnull=False), name="tab_canvas_once"),
            models.UniqueConstraint(fields=["conversation", "drawing"], condition=Q(drawing__isnull=False), name="tab_drawing_once"),
            models.UniqueConstraint(fields=["conversation", "list"], condition=Q(list__isnull=False), name="tab_list_once"),
            models.CheckConstraint(
                condition=Q(kind="canvas", canvas__isnull=False, drawing__isnull=True, list__isnull=True)
                | Q(kind="drawing", drawing__isnull=False, canvas__isnull=True, list__isnull=True)
                | Q(kind="list", list__isnull=False, canvas__isnull=True, drawing__isnull=True)
                | Q(kind__in=["link", "folder"], canvas__isnull=True, drawing__isnull=True, list__isnull=True),
                name="tab_kind_matches_target",
            ),
        ]

    def __str__(self) -> str:
        return self.label

    @property
    def document(self):
        return {self.Kind.CANVAS: self.canvas, self.Kind.DRAWING: self.drawing, self.Kind.LIST: self.list}.get(self.kind)

    @property
    def key(self) -> str:
        """How the tab bar names the open tab (chat.tabs.active_tab_key)."""
        return f"tab-{self.pk}"

    @property
    def label(self) -> str:
        doc = self.document
        return doc.title if doc is not None else self.title


def upload_path(instance: "Upload", filename: str) -> str:
    # A random folder per file: names can repeat, and paths can't be guessed (not that they're
    # served directly).
    return f"uploads/{instance.workspace_id}/{uuid4().hex}/{filename}"


class Upload(models.Model):
    """
    A file someone uploaded: attached to a message (listed under it), or put in a canvas (an
    image or a link in its body). Until its message is sent, only the uploader can see it.
    Served by chat.uploads.upload_file, which checks access, never straight from MEDIA_ROOT.
    """

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="+")
    # For message attachments: the conversation it was uploaded in, and the message once sent.
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    message = models.ForeignKey(Message, on_delete=models.CASCADE, null=True, blank=True, related_name="uploads")
    canvas = models.ForeignKey(Canvas, on_delete=models.CASCADE, null=True, blank=True, related_name="uploads")
    uploaded_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, related_name="+")
    file = models.FileField(upload_to=upload_path, max_length=500)
    name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    size = models.PositiveBigIntegerField()
    # Images only: set when Pillow could read the file as PNG, JPEG, GIF or WebP. Anything else
    # is served as a download.
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self) -> str:
        return self.name

    @property
    def is_image(self) -> bool:
        return self.width is not None

    def get_absolute_url(self) -> str:
        return reverse("chat:upload", kwargs={"slug": self.workspace.slug, "upload_id": self.pk, "name": self.name})


@receiver(post_delete, sender=Upload)
def delete_upload_file(sender, instance: Upload, **kwargs) -> None:
    """Rows go with their message, canvas or workspace; take the file (and its folder) with them."""
    if not instance.file:
        return
    storage, folder = instance.file.storage, os.path.dirname(instance.file.name)
    instance.file.delete(save=False)
    try:
        os.rmdir(storage.path(folder))  # Each file has a folder of its own (upload_path).
    except (NotImplementedError, OSError):
        pass


def preview_image_path(instance: "LinkPreview", filename: str) -> str:
    return f"previews/{instance.url_hash[:2]}/{uuid4().hex}{os.path.splitext(filename)[1]}"


class LinkPreview(models.Model):
    """
    What a web page says about itself (its Open Graph tags and <title>), fetched by chat.embeds
    for the cards under messages that link to it. One row per URL, shared by every message and
    workspace, since it describes a public page. Its image is a copy Tether made and serves itself
    (chat.embeds.embed_image), so a message never makes viewers' browsers fetch a remote URL.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        READY = "ready", "Ready"
        # Unreachable, not a page or an image, or nothing to show. Retried after a while.
        FAILED = "failed", "Failed"

    class Kind(models.TextChoices):
        PAGE = "page", "Page"
        IMAGE = "image", "Image"  # The link is an image itself.
        VIDEO = "video", "Video"  # YouTube: plays in place once clicked.

    # sha256 of `url`: URLs can be longer than a btree index allows.
    url_hash = models.CharField(max_length=64, unique=True)
    url = models.TextField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.PAGE)
    title = models.CharField(max_length=300, blank=True)
    description = models.CharField(max_length=1000, blank=True)
    site_name = models.CharField(max_length=200, blank=True)
    image = models.FileField(upload_to=preview_image_path, max_length=200, blank=True)
    image_width = models.PositiveIntegerField(null=True, blank=True)
    image_height = models.PositiveIntegerField(null=True, blank=True)
    video_id = models.CharField(max_length=32, blank=True)
    fetched_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.url

    @property
    def large_image(self) -> bool:
        """A big, wide image shows under the text; others (logos, square art) are a thumbnail beside it."""
        if not self.image:
            return False
        if self.kind != self.Kind.PAGE:
            return True
        width, height = self.image_width or 0, self.image_height or 1
        return width >= 400 and width / height >= 1.4


@receiver(post_delete, sender=LinkPreview)
def delete_preview_image(sender, instance: LinkPreview, **kwargs) -> None:
    if instance.image:
        instance.image.delete(save=False)


class Embed(models.Model):
    """A link preview under a message (chat.embeds.sync). The author can remove one (`dismissed`)."""

    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="embeds")
    preview = models.ForeignKey(LinkPreview, on_delete=models.CASCADE, related_name="embeds")
    # The link as written in the message, which the card links to.
    url = models.TextField()
    position = models.PositiveSmallIntegerField(default=0)
    dismissed = models.BooleanField(default=False)

    class Meta:
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["message", "preview"], name="one_embed_per_link"),
        ]


class EventLog(models.Model):
    """
    Every change announced through chat.events.emit, kept for 7 days so agents can catch up
    from a cursor (the id) after being offline. See docs/agent-api.md, Events.

    Rows hold references, not content: what an agent sees is rendered when it reads the event,
    through the usual access checks. Ids are plain integers rather than foreign keys, so an
    event outlives what it's about (a deleted message's event still says which one it was).
    """

    id = models.BigAutoField(primary_key=True)
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=40)
    conversation_id = models.BigIntegerField(null=True, blank=True)
    message_id = models.BigIntegerField(null=True, blank=True)
    parent_id = models.BigIntegerField(null=True, blank=True)
    actor_id = models.BigIntegerField(null=True, blank=True)
    origin = models.CharField(max_length=64, blank=True)
    # Members a personal event is meant for (a lease warning); empty means anyone who can see it.
    audience = models.JSONField(default=list, blank=True)
    # Members who got Activity from this change (chat.notify).
    activity_for = models.JSONField(default=list, blank=True)
    # Whatever else identifies the subject: the payload chat.events.emit was given.
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=["workspace", "id"], name="eventlog_cursor_idx")]

    def __str__(self) -> str:
        return f"{self.id} {self.kind}"
