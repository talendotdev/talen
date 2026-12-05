"""
Live updates: an in-process pub/sub hub that the SSE view (chat.views.events_view) reads.

Events only carry ids. Each SSE connection renders its own HTML, because what a viewer sees
depends on who they are (edit buttons on their own messages) and their timezone.

This only works with a single server process. Moving to several processes means replacing
`Hub` with Postgres LISTEN/NOTIFY (see TODOs.md).
"""

import asyncio
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

QUEUE_SIZE = 500


@dataclass(frozen=True)
class Event:
    # What browsers know: "message.created" | "message.updated" | "message.deleted" | "reaction.changed" |
    # "doc.updated" | "tabs.changed". Others (task.*, member.*, conversation.*, ...) are for agents (api.feed).
    kind: str
    conversation_id: int
    message_id: int
    # The page (see chat.views.CLIENT_HEADER) that made the change, which already shows it.
    origin: str | None = None
    # Set for thread replies. Kept on the event because a deleted reply can't be looked up.
    parent_id: int | None = None
    # Members who got Activity from this change (chat.notify), to update their badges.
    activity_for: frozenset[int] = frozenset()
    # "doc.updated" events: {"kind", "id", "version", "by"} (chat.documents). message_id is 0.
    payload: dict | None = None
    # Members a personal event is meant for (a lease warning). Empty: anyone who can see it.
    audience: frozenset[int] = frozenset()
    actor_id: int | None = None
    # The EventLog row's id (chat.events); None for control signals and if the log write failed.
    log_id: int | None = None


class Hub:
    def __init__(self) -> None:
        self._subscribers: dict[int, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Event], int | None]]] = defaultdict(set)

    @contextmanager
    def subscribe(self, workspace_id: int, member_id: int | None = None) -> Iterator[asyncio.Queue[Event]]:
        """`member_id` marks the member online (see `online`) while the connection is open."""
        queue: asyncio.Queue[Event] = asyncio.Queue(QUEUE_SIZE)
        entry = (asyncio.get_running_loop(), queue, member_id)
        self._subscribers[workspace_id].add(entry)
        try:
            yield queue
        finally:
            self._subscribers[workspace_id].discard(entry)
            if not self._subscribers[workspace_id]:
                del self._subscribers[workspace_id]

    def publish(self, workspace_id: int, event: Event) -> None:
        """Safe to call from any thread, including sync code run through sync_to_async."""
        for loop, queue, _member in list(self._subscribers.get(workspace_id, ())):
            loop.call_soon_threadsafe(_put, queue, event)

    def online(self, workspace_id: int) -> set[int]:
        """Members with a page open in the workspace: who @here reaches."""
        return {member for _loop, _queue, member in self._subscribers.get(workspace_id, ()) if member is not None}

    def subscriber_count(self, workspace_id: int) -> int:
        return len(self._subscribers.get(workspace_id, ()))


def _put(queue: asyncio.Queue[Event], event: Event) -> None:
    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:
        pass  # A stalled client misses events; it catches up on reconnect.


class OpenPages:
    """
    The conversation each connected page has open, which decides what its stream renders.

    A stream (chat.views.events_view) starts with the one its page was loaded with (`?open=`).
    Moving to another page of the workspace swaps the page in place (tether.navigation) and keeps
    the stream, so the view that renders the new page records it here (`navigate`) and the stream
    reads it for every event. Keyed by member and the page's client id, so a page only moves
    itself. Single-process, like Hub.
    """

    def __init__(self) -> None:
        self._pages: dict[tuple[int, str], list] = {}  # key -> [open streams, conversation id or None]

    @contextmanager
    def connect(self, member_id: int, page: str, conversation_id: int | None) -> Iterator[None]:
        key = (member_id, page)
        entry = self._pages.setdefault(key, [0, conversation_id])
        entry[0] += 1
        entry[1] = conversation_id  # A reconnect names the conversation open now.
        try:
            yield
        finally:
            entry[0] -= 1
            if not entry[0] and self._pages.get(key) is entry:
                del self._pages[key]

    def navigate(self, member_id: int, page: str, conversation_id: int | None) -> None:
        """The page now shows `conversation_id` (None: a page without one). Ignored if it isn't connected."""
        if entry := self._pages.get((member_id, page)):
            entry[1] = conversation_id

    def open(self, member_id: int, page: str, default: int | None = None) -> int | None:
        entry = self._pages.get((member_id, page))
        return entry[1] if entry else default


hub = Hub()
pages = OpenPages()


def sse_message(event: str, data: str) -> str:
    lines = "".join(f"data: {line}\n" for line in data.splitlines() or [""])
    return f"event: {event}\n{lines}\n"
