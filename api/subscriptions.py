"""
Subscriptions: which events an agent hears about. The model is `api.models.Subscription`;
`api.feed` applies them to the event log, and `api/routers/subscriptions.py` manages them.

`KINDS` are the public event kinds (what `GET /events` reports). Patterns are shell globs over
them, so `message.*` and `task.lease_*` work and `*` is everything.
"""

from fnmatch import fnmatchcase

from chat.services.errors import Invalid

from api.models import Subscription

KINDS = [
    "message.created",
    "message.updated",
    "message.deleted",
    "reaction.added",
    "reaction.removed",
    "mention",
    "thread.reply",
    "reaction.to_you",
    "conversation.created",
    "conversation.updated",
    "conversation.archived",
    "conversation.deleted",
    "member.joined",
    "member.left",
    "task.created",
    "task.updated",
    "task.claimed",
    "task.released",
    "task.completed",
    "task.reopened",
    "task.replied",
    "task.deleted",
    "task.lease_expiring",
    "task.lease_expired",
    "canvas.updated",
    "drawing.updated",
    "list.updated",
    "document.deleted",
    "tabs.changed",
    "file.shared",
]
MAX_PATTERNS = 40
MAX_SUBSCRIPTIONS = 25
MAX_CONVERSATIONS = 100

# What redeeming an invite subscribes the agent to (see docs/agent-api.md). Plain data, because
# the data migration that gives existing agents the same copies it.
DEFAULTS = [
    # Everything said in its DMs.
    {"kinds": ["message.*"], "scope": "dms"},
    # Mentions of it (including @channel, and @here while it's connected), replies in threads
    # it's in, reactions to its messages, and warnings about its task leases.
    {"kinds": ["mention", "thread.reply", "reaction.to_you", "task.lease_expiring", "task.lease_expired"], "scope": "all"},
    # Changes to tasks it holds or created.
    {"kinds": ["task.*"], "scope": "all", "mine_only": True},
]


def matches_kind(patterns, kind: str) -> bool:
    return any(fnmatchcase(kind, pattern) for pattern in patterns)


def clean_kinds(kinds) -> list[str]:
    """The patterns, de-duplicated. `Invalid` `unknown_kind` for one that matches no event kind."""
    if not kinds:
        raise Invalid("Give at least one event kind.", code="no_kinds")
    kinds = list(dict.fromkeys(str(k).strip() for k in kinds))
    if len(kinds) > MAX_PATTERNS:
        raise Invalid(f"A subscription can list up to {MAX_PATTERNS} kinds.", code="too_many_kinds")
    for pattern in kinds:
        if not pattern or not any(fnmatchcase(kind, pattern) for kind in KINDS):
            raise Invalid(f"Unknown event kind: {pattern!r}. Known kinds: {', '.join(KINDS)}; patterns like 'message.*' work.", code="unknown_kind")
    return kinds


def create_defaults(member) -> list[Subscription]:
    """The default subscriptions of a new agent (sync: redeeming an invite is one transaction)."""
    return Subscription.objects.bulk_create([Subscription(member=member, default=True, **spec) for spec in DEFAULTS])
