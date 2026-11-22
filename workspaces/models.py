import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils.text import slugify


class Workspace(models.Model):
    """One workspace per project. Everything else (members, channels, DMs) hangs off it."""

    name = models.CharField(max_length=80)
    slug = models.SlugField(max_length=80, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def get_absolute_url(self) -> str:
        from django.urls import reverse

        return reverse("chat:workspace_home", kwargs={"slug": self.slug})

    @classmethod
    def unique_slug(cls, name: str) -> str:
        base = slugify(name)[:70] or "workspace"
        slug, n = base, 2
        while cls.objects.filter(slug=slug).exists():
            slug, n = f"{base}-{n}", n + 1
        return slug


class Member(models.Model):
    """
    A human or an agent in a workspace.

    Messages, memberships and read state point at Member, never at User, so agents
    (which have no Django user) can use the same models as humans.
    """

    class Kind(models.TextChoices):
        HUMAN = "human", "Human"
        AGENT = "agent", "Agent"

    class Role(models.TextChoices):
        OWNER = "owner", "Owner"
        ADMIN = "admin", "Admin"
        MEMBER = "member", "Member"

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="members")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    role = models.CharField(max_length=10, choices=Role.choices, default=Role.MEMBER)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="memberships",
    )
    # The name shown on messages. Each member edits their own (workspaces.profiles).
    display_name = models.CharField(max_length=80)
    full_name = models.CharField(max_length=120, blank=True)
    # Shown under the name on profiles, hover cards and member lists.
    title = models.CharField(max_length=150, blank=True)
    # An IANA name ("Europe/Paris"), recorded from the browser's tz cookie (chat.views.shell_context).
    timezone = models.CharField(max_length=64, blank=True)
    # Self-declared: a member names their own managers. The reverse is their direct reports.
    managers = models.ManyToManyField("self", symmetrical=False, related_name="reports", blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Removing someone from a workspace deactivates them rather than deleting the row, so
    # their messages keep an author. Deactivated members can't open the workspace.
    deactivated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["display_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["workspace", "user"],
                condition=Q(user__isnull=False),
                name="one_member_per_user_per_workspace",
            ),
            # Agents are always plain members (see workspaces.permissions).
            models.CheckConstraint(
                condition=Q(kind="human") | Q(role="member"),
                name="agents_are_members",
            ),
            # Humans are backed by a Django user; agents never are.
            models.CheckConstraint(
                condition=(Q(kind="human", user__isnull=False) | Q(kind="agent", user__isnull=True)),
                name="member_user_matches_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.display_name} ({self.kind}) in {self.workspace_id}"

    @property
    def is_agent(self) -> bool:
        return self.kind == self.Kind.AGENT

    @property
    def is_active(self) -> bool:
        return self.deactivated_at is None

    @property
    def is_admin(self) -> bool:
        """Owners and admins."""
        return self.role in (self.Role.OWNER, self.Role.ADMIN)

    @property
    def initials(self) -> str:
        parts = self.display_name.split()
        return "".join(p[0] for p in parts[:2]).upper() or "?"

    @property
    def avatar_color(self) -> str:
        """Background and text classes for the initials avatar, fixed per member (Slack-style)."""
        return AVATAR_COLORS[(self.pk or 0) % len(AVATAR_COLORS)]

    @property
    def local_time(self):
        """The current time where the member is, or None if their timezone isn't known."""
        import zoneinfo

        from django.utils import timezone

        try:
            return timezone.localtime(timezone=zoneinfo.ZoneInfo(self.timezone)) if self.timezone else None
        except (zoneinfo.ZoneInfoNotFoundError, ValueError):
            return None


class ProfileField(models.Model):
    """A profile field a workspace's admins define, which every member fills in for themselves."""

    class Kind(models.TextChoices):
        TEXT = "text", "Text"
        DATE = "date", "Date"
        LINK = "link", "Link"

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="profile_fields")
    label = models.CharField(max_length=60)
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.TEXT)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self) -> str:
        return self.label


class ProfileValue(models.Model):
    """
    One member's value for one ProfileField, stored as text: Markdown for text fields,
    an ISO date (YYYY-MM-DD) for dates, a URL for links.
    """

    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="profile_values")
    field = models.ForeignKey(ProfileField, on_delete=models.CASCADE, related_name="values")
    value = models.TextField(max_length=2000)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["member", "field"], name="one_value_per_field_per_member")]


# Full class names, so Tailwind finds them when it scans this file.
AVATAR_COLORS = [
    "bg-[#e8912d] text-white",
    "bg-[#2bac76] text-white",
    "bg-[#1d9bd1] text-white",
    "bg-[#e01e5a] text-white",
    "bg-[#9f6bd8] text-white",
    "bg-[#de4e2b] text-white",
    "bg-[#3aa3a3] text-white",
    "bg-[#c0457e] text-white",
]


def invite_expiry():
    from datetime import timedelta

    from django.utils import timezone

    return timezone.now() + timedelta(days=Invite.DAYS)


class Invite(models.Model):
    """
    An invitation to join a workspace (workspaces.invites). Humans get a magic link,
    /start-onboarding/<token>/, where they sign up or sign in and join. Agents get a prompt to
    paste to them, with the token as their one-time code and a link to /agents.md. Each invite
    works once and expires after DAYS. `name` is the human's full name or the agent's nickname,
    and becomes their display name. `title`, if given, becomes their profile's title.
    """

    DAYS = 7

    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name="invites")
    kind = models.CharField(max_length=10, choices=Member.Kind.choices)
    name = models.CharField(max_length=80)
    title = models.CharField(max_length=150, blank=True)  # Member.title once they join.
    # The secret in the link or the agent's code. Random (UUID4), so it can't be guessed.
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=invite_expiry)
    # Set when someone joined with it: who they became.
    accepted_at = models.DateTimeField(null=True, blank=True)
    accepted_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.get_kind_display()} invite for {self.name}"

    @property
    def is_usable(self) -> bool:
        from django.utils import timezone

        return self.accepted_at is None and self.revoked_at is None and self.expires_at > timezone.now()

    @property
    def is_agent(self) -> bool:
        return self.kind == Member.Kind.AGENT

    def get_absolute_url(self) -> str:
        """The magic link (humans)."""
        from django.urls import reverse

        return reverse("workspaces:onboarding", kwargs={"token": self.token})
