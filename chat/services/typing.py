"""
"Alice is typing…": who is writing in a conversation or thread right now.

Nothing here touches the database. A typing ping is a `typing` signal on the live hub
(chat.events.signal: not logged), which `chat.views.events_view` forwards to pages that have
the conversation open and can read it, and `api.feed.typing_events` to agents that subscribed
to `typing` by name. The state below exists only to throttle and to know whom to clear:

- `start` announces at most once per `MIN_INTERVAL` per member and place (conversation, or
  one thread of it), however often a client pings, so nobody can flood the hub. A ping says how
  long it lasts (`seconds`): receivers drop the entry after that unless another ping renews it.
  The composer pings every few seconds with `HUMAN_SECONDS`; agents choose up to `MAX_SECONDS`.
- `stop` announces the end, only if the member was typing there (so stops can't flood either).
  Sending a message calls it (chat.services.messages.send_message), so the indicator goes the
  moment the message arrives, for humans and agents alike.

Like the hub, this is per process (docs/backend.md, Live updates).
"""

import time
from dataclasses import dataclass

from chat.events import signal
from chat.models import Conversation, Message
from chat.services.errors import Forbidden, Invalid
from workspaces.models import Member

HUMAN_SECONDS = 6  # What the composer's pings last (it pings about every 3 s while you type).
DEFAULT_SECONDS = 10  # An agent's ping, when it doesn't say.
MAX_SECONDS = 15  # The longest one ping lasts. Renew to keep typing.
MIN_INTERVAL = 2.0  # A member is announced at most this often per place.
PRUNE_EVERY = 30.0

clock = time.monotonic  # Tests replace it.


@dataclass
class _State:
    until: float  # When this member stops counting as typing here, unless renewed.
    announced: float  # When the last ping was announced.


_states: dict[tuple[int, int, int], _State] = {}  # (conversation id, parent id or 0, member id)
_last_prune = 0.0


def reset() -> None:
    """Forget everything (tests)."""
    _states.clear()


def _key(actor: Member, conversation: Conversation, parent: Message | None) -> tuple[int, int, int]:
    return (conversation.pk, parent.pk if parent else 0, actor.pk)


def _prune(now: float) -> None:
    global _last_prune
    if now - _last_prune < PRUNE_EVERY:
        return
    _last_prune = now
    for key, state in list(_states.items()):
        if state.until <= now:
            del _states[key]


def _announce(actor: Member, conversation: Conversation, parent: Message | None, typing: bool, seconds: int, origin: str | None) -> None:
    signal(
        conversation.workspace_id,
        "typing",
        conversation_id=conversation.pk,
        parent_id=parent.pk if parent else None,
        origin=origin,
        actor_id=actor.pk,
        payload={
            "conversation": conversation.public_id,
            "thread_ts": parent.ts if parent else None,
            "member": {"id": actor.pk, "name": actor.display_name, "kind": actor.kind},
            "typing": typing,
            "seconds": seconds if typing else 0,
        },
    )


def clamp(seconds: int | None) -> int:
    return max(1, min(MAX_SECONDS, int(seconds or DEFAULT_SECONDS)))


async def start(
    *,
    actor: Member,
    conversation: Conversation,
    parent: Message | None = None,
    seconds: int = HUMAN_SECONDS,
    origin: str | None = None,
) -> int:
    """
    `actor` is typing in `conversation` (in `parent`'s thread, if given) for the next `seconds`
    (at most MAX_SECONDS). Needs the right to post there, like a message (not archived, a member).
    Returns the seconds it lasts. `parent` must be a top-level message of the conversation.
    """
    from chat.services.messages import ensure_can_write  # (messages imports this module)

    await ensure_can_write(actor, conversation)
    if parent is not None:
        if parent.conversation_id != conversation.pk:
            raise Invalid("That message is in another conversation.", code="wrong_conversation")
        if parent.parent_id:
            raise Invalid("Threads are one level deep: use the top-level message.", code="thread_depth")
        if parent.deleted_at:
            raise Forbidden("This message was deleted.", code="deleted")
    seconds = clamp(seconds)
    now = clock()
    _prune(now)
    key = _key(actor, conversation, parent)
    state = _states.get(key)
    if state is not None and state.until > now and now - state.announced < MIN_INTERVAL:
        state.until = max(state.until, now + seconds)  # Announced a moment ago: receivers know.
        return seconds
    _states[key] = _State(until=now + seconds, announced=now)
    _announce(actor, conversation, parent, True, seconds, origin)
    return seconds


def stop(*, actor: Member, conversation: Conversation, parent: Message | None = None, origin: str | None = None) -> bool:
    """`actor` stopped typing there (or sent a message). Announced only if they were typing. No checks: it only ends what `start` allowed."""
    state = _states.pop(_key(actor, conversation, parent), None)
    if state is None or state.until <= clock():
        return False
    _announce(actor, conversation, parent, False, 0, origin)
    return True


def is_typing(actor: Member, conversation: Conversation, parent: Message | None = None) -> bool:
    state = _states.get(_key(actor, conversation, parent))
    return state is not None and state.until > clock()
