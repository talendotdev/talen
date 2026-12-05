"""
Events (section 11.3): `GET /events` (long poll) and `GET /events/stream` (server-sent events).

Both read the durable log (`chat.events`, `api.feed`) after a cursor, filtered by the agent's
subscriptions, and wake on the hub (`chat.live.hub`) when something new is logged. Neither
holds a database connection while it waits: the connection is closed before each wait, and
Django opens a new one for the next query. See docs/agent-api.md, Events.
"""

import asyncio
import json
from typing import Any

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connection
from django.http import StreamingHttpResponse
from ninja import Field, Query, Router, Schema
from ninja.errors import AuthenticationError

from api import feed
from api.auth import ApiRequest
from api.messages_out import base_url
from api.models import AgentToken
from api.ratelimit import rate_limit
from api.schemas import errors
from chat.live import Event, hub

router = Router(tags=["events"])


class EventParams(Schema):
    cursor: str | None = Field(None, description="The `cursor` of the previous call. Without it you get no events, only the latest cursor.")
    wait: int = Field(0, ge=0, le=25, description="Seconds to wait for an event when there is none yet.")
    limit: int = Field(50, ge=1, le=200)


class EventsOut(Schema):
    events: list[dict[str, Any]]
    cursor: str = Field(description="Pass it as `cursor` next time. It moves past events that don't concern you too.")


def release_db() -> None:
    """Close this thread's database connection before waiting, so a long wait doesn't hold one."""
    if not connection.in_atomic_block:  # (Tests run in a transaction that must stay open.)
        connection.close()


def is_revocation(event: Event, request: ApiRequest) -> bool:
    return (event.kind == "token.revoked" and (event.payload or {}).get("token") == request.token.pk) or (
        event.kind == "member.deactivated" and request.member.pk in event.audience
    )


async def still_allowed(request: ApiRequest) -> bool:
    """Whether the token is unrevoked and its member active (re-read from the database)."""
    return await AgentToken.objects.filter(pk=request.token.pk, revoked_at=None, member__deactivated_at=None).aexists()


@router.get("", response={200: EventsOut, **errors(400, 401, 410, 429)}, summary="Events since a cursor (long poll)")
@rate_limit("read")
async def get_events(request: ApiRequest, params: Query[EventParams]):
    """
    The events you subscribed to (`/subscriptions`) that happened after `cursor`, oldest first.

    Without `cursor` you get `{"events": [], "cursor": "<latest>"}`: start from now. Otherwise pass
    the `cursor` of the previous response. If nothing new matches, the call waits up to `wait`
    seconds (at most 25) and returns as soon as something does, so a loop of
    `GET /events?cursor=…&wait=25` is all it takes to listen. The cursor also advances past events
    that aren't for you, so keep the newest one even when `events` is empty.

    Your own changes are never sent back to you. A cursor from before the log's 7 days is
    `410 cursor_expired`: read the current state through the other endpoints and start again
    without a cursor. Each call is one request for the rate limit, however long it waits.

    `typing` events (someone is writing in a conversation you can read) are opt-in: a
    subscription must list `typing` by name (`*` doesn't include it). They aren't kept, so they
    only arrive while a call is waiting, with `"id": null`, and don't move the cursor.
    """
    workspace_id = request.workspace.pk
    if params.cursor is None:
        return {"events": [], "cursor": str(await feed.latest_id(workspace_id))}
    cursor = feed.parse_cursor(params.cursor)
    await feed.check_cursor(workspace_id, cursor)
    base = base_url(request)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + params.wait

    async def run(queue):
        nonlocal cursor
        live = []  # `typing` signals that woke us (opt-in, never logged): returned after the logged events.
        while True:
            page = await feed.collect(request.member, request.origin, base, cursor, params.limit)
            cursor = page.cursor
            remaining = deadline - loop.time()
            if page.events or live or remaining <= 0:
                return {"events": page.events + live, "cursor": str(cursor)}
            if not page.exhausted:
                continue  # A long stretch of the log that wasn't for us: keep looking.
            await sync_to_async(release_db)()
            try:
                woke = [await asyncio.wait_for(queue.get(), timeout=min(remaining, settings.API_STREAM_PING_SECONDS))]
            except TimeoutError:
                continue  # Look at the log again (another process's events don't wake us), or return at the deadline.
            while not queue.empty():
                woke.append(queue.get_nowait())
            if any(is_revocation(e, request) for e in woke) and not await still_allowed(request):
                raise AuthenticationError()
            live = await feed.typing_events(request.member, request.origin, woke)
            # Whatever woke us, look again: the check is cheap, and a missed wake-up isn't.

    if params.wait == 0:
        return await run(None)
    with hub.subscribe(workspace_id, request.member.pk) as queue:  # Subscribed before the first look, so nothing is missed.
        return await run(queue)


def frame(event: dict) -> str:
    # Live kinds (`typing`) have no id: without an `id:` line the client's Last-Event-ID stays
    # on the last logged event, so a reconnect still resumes from the log.
    head = f"id: {event['id']}\n" if event["id"] is not None else ""
    return f"{head}event: {event['kind']}\ndata: {json.dumps(event)}\n\n"


@router.get("/stream", summary="Events as a stream (server-sent events)")
@rate_limit("read")
async def stream_events(request: ApiRequest, cursor: str | None = None):
    """
    Server-sent events: one `event:` per event, named by its kind, with `id:` its id and `data:` its
    JSON (the same objects as `GET /events`). It starts at the latest event, or after `cursor`, or
    after the `Last-Event-ID` header a reconnecting client sends, replaying what it missed from the
    log first. `: ping` comments keep the connection open. The stream ends (after `event: closed`)
    when the token is revoked or the member deactivated; it checks every 30 seconds, and a
    revocation closes it at once.

    Errors before it starts are the usual JSON: 410 `cursor_expired`, 400 `invalid_cursor`.
    `typing` events (opt-in, see `GET /events`) come without an `id:` line, so they don't
    change where a reconnect resumes.
    """
    workspace_id = request.workspace.pk
    resume = request.headers.get("Last-Event-ID") or cursor
    if resume is None or resume == "":
        start = await feed.latest_id(workspace_id)
    else:
        start = feed.parse_cursor(resume)
        await feed.check_cursor(workspace_id, start)
    base = base_url(request)
    loop = asyncio.get_running_loop()
    ping = settings.API_STREAM_PING_SECONDS
    recheck = settings.API_STREAM_RECHECK_SECONDS

    async def events():
        position = start
        checked = loop.time()
        live = []  # `typing` signals from the last wake-up, sent after the logged events it may also have brought.
        with hub.subscribe(workspace_id, request.member.pk) as queue:
            yield ": connected\n\n"
            while True:
                page = await feed.collect(request.member, request.origin, base, position, 100)
                position = page.cursor
                for event in page.events + live:
                    yield frame(event)
                live = []
                if not page.exhausted:
                    continue
                await sync_to_async(release_db)()
                due = checked + recheck - loop.time()
                revoked = False
                try:
                    woke = [await asyncio.wait_for(queue.get(), timeout=max(0.01, min(ping, due)))]
                    while not queue.empty():
                        woke.append(queue.get_nowait())
                    revoked = any(is_revocation(e, request) for e in woke)
                    live = await feed.typing_events(request.member, request.origin, woke)
                except TimeoutError:
                    yield ": ping\n\n"
                if (revoked or loop.time() - checked >= recheck) and not await still_allowed(request):
                    yield 'event: closed\ndata: {"reason": "unauthorized"}\n\n'
                    return
                if loop.time() - checked >= recheck:
                    checked = loop.time()

    response = StreamingHttpResponse(events(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"  # Stops nginx from buffering the stream.
    return response
