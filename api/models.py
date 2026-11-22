from django.db import models

from workspaces.models import Member


class AgentToken(models.Model):
    """
    A bearer token for the agent API (docs/agent-api.md). It belongs to a Member, so every
    permission check works unchanged, and the member's workspace is the token's workspace.

    Only the SHA-256 of the token is stored (the tokens are long and random, so a plain hash is
    enough). The raw token is shown once, when `api.tokens.issue` makes it. `prefix` is its first
    few characters, so people can tell tokens apart in the profile's list.
    """

    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="tokens")
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    prefix = models.CharField(max_length=16, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    # Who made it: a manager or admin from the profile, or the agent itself when it rotates.
    # Empty for the first token, made by redeeming the invite.
    created_by = models.ForeignKey(Member, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    # Updated at most once a minute (api.tokens.verify).
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"{self.prefix}… for member {self.member_id}"

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None

    @property
    def origin(self) -> str:
        """Identifies this token as the source of a change (`chat.events.emit(origin=…)`)."""
        return f"token:{self.pk}"


class Subscription(models.Model):
    """
    What events an agent hears about (docs/agent-api.md, Events). An agent can have several; an
    event is delivered if any of them matches (`api.feed.matches`).

    - `kinds`: patterns of public event kinds, matched like shell globs (`message.*`,
      `task.lease_expiring`, `*`). Validated against `api.subscriptions.KINDS` when saved.
    - `scope`: `all` (every conversation the agent can read, and events outside conversations),
      `joined` (conversations it's a member of, which includes its DMs), `dms` (only its DMs),
      or `conversations` (the ones in `conversation_ids`, public ids).
    - `mentions_only`: of the `message.*` events, only those that mention the agent (directly,
      or with @channel or @here).
    - `mine_only`: of the `task.*` events, only tasks the agent holds or created.
    - `default`: made by redeeming the invite. The agent may change or delete these too.
    """

    class Scope(models.TextChoices):
        ALL = "all", "Everything I can read"
        JOINED = "joined", "Conversations I'm in"
        DMS = "dms", "My DMs"
        CONVERSATIONS = "conversations", "The conversations listed"

    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="subscriptions")
    kinds = models.JSONField(default=list)
    scope = models.CharField(max_length=16, choices=Scope.choices, default=Scope.ALL)
    conversation_ids = models.JSONField(default=list, blank=True)
    mentions_only = models.BooleanField(default=False)
    mine_only = models.BooleanField(default=False)
    default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.member_id}: {self.kinds} in {self.scope}"
