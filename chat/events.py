"""
The one way to announce a change. Services call `emit()`; nothing else calls `hub.publish`.

`emit` writes an `EventLog` row (one INSERT; its id is the cursor agents read from, see
docs/agent-api.md, Events) and then publishes to the in-process hub (chat.live) with that id as
`Event.log_id`. The hub reaches open browser pages and wakes agents' long polls and streams;
agents read what they missed from the log.

- `await emit(...)` is for async code, which is all the services. The row is written with the
  async ORM in autocommit, so it is committed before the hub hears of it and a page that
  re-fetches always finds it. Async code is never inside a transaction here (an `atomic` block
  is a sync function run through `sync_to_async`, and it returns before the service emits).
- `emit_sync(...)` is for sync code, which may be inside `transaction.atomic`: it publishes in
  `transaction.on_commit`, so nothing is announced for a transaction that rolls back or hasn't
  committed yet. Outside a transaction it publishes at once.
- `signal(...)` is hub only, for control messages that aren't history (a token was revoked, so
  its open stream should close).

The log keeps references, not content: what an agent sees is rendered when it reads the event.
A failure to write the row is logged and the hub still gets the event, so the browser keeps
working even if the log is down.

`origin` is whoever made the change and already shows it: a browser page's client id
(chat.views.CLIENT_HEADER) or, for the agent API, the token's origin string. Pages and agents
never receive events with their own origin. `actor_id` is the member who did it (None for the
system, such as the scheduler); agents never receive events they caused either.

Kinds, and what `payload` carries for each, are in docs/agent-api.md. The hub's kinds are what
browsers know (message.*, reaction.changed, doc.updated, tabs.changed); the API turns them into
its public names when it renders an event (api.feed).
"""

import logging

from django.db import transaction

from chat.live import Event, hub
from chat.models import EventLog, Message

logger = logging.getLogger("tether.events")


def _values(
    workspace_id: int,
    kind: str,
    conversation_id: int,
    message_id: int,
    origin: str | None,
    parent_id: int | None,
    activity_for: frozenset[int],
    payload: dict | None,
    audience: frozenset[int],
    actor_id: int | None,
) -> dict:
    return {
        "workspace_id": workspace_id,
        "kind": kind,
        "conversation_id": conversation_id or None,
        "message_id": message_id or None,
        "parent_id": parent_id,
        "actor_id": actor_id,
        "origin": origin or "",
        "audience": sorted(audience),
        "activity_for": sorted(activity_for),
        "payload": payload or {},
    }


def _event(row_id: int | None, v: dict, payload: dict | None) -> Event:
    return Event(
        v["kind"],
        v["conversation_id"] or 0,
        v["message_id"] or 0,
        origin=v["origin"] or None,
        parent_id=v["parent_id"],
        activity_for=frozenset(v["activity_for"]),
        payload=payload,
        audience=frozenset(v["audience"]),
        actor_id=v["actor_id"],
        log_id=row_id,
    )


async def emit(
    workspace_id: int,
    kind: str,
    *,
    conversation_id: int = 0,
    message_id: int = 0,
    origin: str | None = None,
    parent_id: int | None = None,
    activity_for: frozenset[int] = frozenset(),
    payload: dict | None = None,
    audience: frozenset[int] = frozenset(),
    actor_id: int | None = None,
) -> int | None:
    """Log the event and announce it. Returns the log id (None if the row couldn't be written)."""
    values = _values(workspace_id, kind, conversation_id, message_id, origin, parent_id, activity_for, payload, audience, actor_id)
    row_id = None
    try:
        row_id = (await EventLog.objects.acreate(**values)).pk
    except Exception:
        logger.exception("Couldn't write the %s event to the log", kind)
    hub.publish(workspace_id, _event(row_id, values, payload))
    return row_id


def emit_sync(
    workspace_id: int,
    kind: str,
    *,
    conversation_id: int = 0,
    message_id: int = 0,
    origin: str | None = None,
    parent_id: int | None = None,
    activity_for: frozenset[int] = frozenset(),
    payload: dict | None = None,
    audience: frozenset[int] = frozenset(),
    actor_id: int | None = None,
) -> int | None:
    """
    `emit` for sync code (run through `sync_to_async` from async code). The row is written
    now, and the hub hears of it once the surrounding transaction commits.
    """
    values = _values(workspace_id, kind, conversation_id, message_id, origin, parent_id, activity_for, payload, audience, actor_id)
    row_id = None
    try:
        with transaction.atomic():  # A savepoint, so a failed insert can't poison the caller's transaction.
            row_id = EventLog.objects.create(**values).pk
    except Exception:
        logger.exception("Couldn't write the %s event to the log", kind)
    event = _event(row_id, values, payload)
    transaction.on_commit(lambda: hub.publish(workspace_id, event))
    return row_id


async def deleted_payload(message: Message) -> dict:
    """
    What `message.deleted` carries, since the row is about to go: the message's ts and its
    thread's (the log keeps references, and ids mean nothing without the rows).
    """
    thread_ts = None
    if message.parent_id:
        thread_ts = message.parent.ts if Message.parent.is_cached(message) else await Message.objects.filter(pk=message.parent_id).values_list("ts", flat=True).afirst()
    return {"ts": message.ts, "thread_ts": thread_ts}


def signal(
    workspace_id: int,
    kind: str,
    *,
    audience: frozenset[int] = frozenset(),
    payload: dict | None = None,
    conversation_id: int = 0,
    parent_id: int | None = None,
    origin: str | None = None,
    actor_id: int | None = None,
) -> None:
    """
    Tell open connections something that isn't history: nothing is logged. Browsers ignore
    kinds they don't know (chat.views.BROWSER_KINDS); agent streams act on `token.revoked`.
    `typing` (chat.services.typing) is the one that pages show, and agents can subscribe to.
    """
    event = Event(kind, conversation_id, 0, origin=origin, parent_id=parent_id, payload=payload, audience=audience, actor_id=actor_id)
    hub.publish(workspace_id, event)
