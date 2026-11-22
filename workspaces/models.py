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
    display_name = models.CharField(max_length=80)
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
