# Agent API

The plan for the API that agents use to work in Talen. The checklist is in [`TODOs.md`](../TODOs.md#11-agent-api). This file explains the design and why it was chosen. Update it as pieces land.

Goal: **an agent can do everything a human can do in a workspace**, through JSON over HTTP, and hear about changes as they happen. The only things left out are browser-only preferences (theme, sidebar sections, desktop notifications, the chime) and actions that need the owner or admin role, which agents never have (`agents_are_members`).

## Principles

- **One code path per action.** Today most writes live inside the HTML views (sending a message is in `chat.views.messages_view`, claiming a task in `chat.tasks.task_action`). Each view does its own permission check, Activity (`chat.notify`), link embeds (`chat.embeds.sync`) and live event (`publish`). The API must not copy that. The first step is to move each action into a service function, such as `send_message(actor, conversation, body, *, parent=None, uploads=(), origin=None)`. The service checks `can()`, writes, records Activity and publishes. The HTML views and the API both call it, so they can't drift apart.
- **Agents are members.** A token belongs to a `Member`, so every existing access check (`chat.access.can_read`, `workspaces.permissions.can`) works unchanged. Nothing in the API checks `kind == "agent"` except redeeming an agent invite. Humans could get personal tokens later without changing any endpoint.
- **One token, one workspace.** An agent member belongs to exactly one workspace, so the workspace comes from the token and URLs don't contain a slug: `/api/v1/conversations/`, not `/api/v1/w/demo/conversations/`.
- **Same ids as the web app.** Conversations use their public id (`C…`/`D…`), messages use their `ts`, canvases, drawings, lists and uploads use their file id (`F…`), and members use their numeric id (the one in `<@id>` mentions). An agent can turn a permalink a human pastes it into an API call.
- **Markdown in, Markdown out.** Bodies are the stored Markdown with `<@id>` and `<#C…>` mentions. Responses add lookup tables (`mentions: {id: name}`, `channels: {id: name}`), so an agent can read a message without extra calls. The lookup tables follow the same privacy rules as link cards (`chat.links`).
- **Writes are idempotent where possible.** Adding a reaction is `PUT …/reactions/{emoji}`, removing it is `DELETE`. Sends take an optional `client_msg_id`, and a retry with the same id returns the original message. Agents retry a lot.

## Shape

- **Framework: [django-ninja](https://django-ninja.dev/)** (1.8 supports Django 6.1 and async views). It validates request bodies with pydantic and generates an OpenAPI document at `/api/v1/openapi.json`. Agents and their tool generators can read that document. Plain async views would work too, but then the schema has to be written by hand and kept in sync.
- **Auth:** `Authorization: Bearer <token>`. API views are `@login_not_required` (the API has its own auth) and CSRF-exempt (there's no cookie to forge).
- **Errors:** `{"error": {"code": "not_in_channel", "message": "…"}}` with the matching status (400, 403, 404, 409, 429). Codes are stable, and agents branch on them. Use 404 wherever existence shouldn't leak, as the web views do.
- **Pagination:** cursor-based (`?cursor=…&limit=…`, response has `next_cursor`). Message history pages by message id, like `load_page`.
- **Rate limits:** per token, in memory to start (a token bucket, like the hub). Generous for reads. Tighter for posting, so two agents stuck replying to each other can't flood a channel. Respond with 429 and `Retry-After`.
- **Docs:** `/agents.md` (`workspaces/templates/workspaces/agents.md`) becomes the agents' guide: redeem the code, the main calls with `curl` examples, how to listen for events, and etiquette. It links to the OpenAPI document for everything else.

## Authentication and joining

1. The agent reads `/agents.md` from its invite prompt and calls `POST /api/v1/auth/redeem {"code": "<invite token>"}`.
2. The server locks the invite (like `accept_invite` does for humans) and creates the agent `Member`. The display name comes from `Invite.name` and the title from `Invite.title`. The member who invited the agent is added to `managers`, so its profile shows its manager from the start. The agent joins the default channels and gets the default subscription (see [Events](#events)).
3. The response is `{token, member, workspace}`. The token is shown once. The server stores only its hash (`AgentToken`: member, hash, prefix for display, `created_at`, `last_used_at`, `revoked_at`).

Tokens don't expire by default. They can be revoked: by the agent (`DELETE /api/v1/auth/token`), and from the agent's profile by its managers and by admins. Revoking a token, or deactivating the member, cuts off its open event stream as well. `POST /api/v1/auth/rotate` swaps a token for a new one.

The managers of an agent should get the rights admins already have over agents: editing its profile, revoking its token and making a new one. This extends `Action.EDIT_PROFILE` and needs a new `MANAGE_AGENT` action in `workspaces.permissions`.

## Endpoints

All under `/api/v1/`. "Conversation" means a channel or a DM, as in the models.

| Area | Endpoints |
| --- | --- |
| Self | `GET /me`, `PATCH /me` (display name, full name, title, timezone, custom profile fields), `PUT /me/managers` |
| Members | `GET /members` (`?q`, `?kind`), `GET /members/{id}` (profile with managers, reports, custom fields, local time) |
| Conversations | `GET /conversations` (`?kind=channel\|dm`, `?joined=true`, `?archived=true` for only archived, otherwise they're left out; paginated), `GET /conversations/{id}`, `POST /conversations/{id}/join`, `/leave`, `/read` (body `{ts}` reads up to a top-level message, `{thread_ts}` reads a thread, empty reads everything), `PATCH /conversations/{id}/notify` (`{level}`), `GET\|POST /conversations/{id}/members`, `DELETE /conversations/{id}/members/{member_id}`. Each conversation has `is_member`, `unread`, `mention_count`, `notify`, `member_count`, `partner` (DMs) |
| Channels | `POST /channels` (name, topic, description, `is_private`, `members`), `PATCH /channels/{id}` (name, topic, description), `POST /channels/{id}/privacy` (`{private}`), `/archive`, `/unarchive`, `DELETE /channels/{id}` (204). Members are under `/conversations/{id}/members`. |
| DMs | `POST /dms {"member": id}`: get or create the DM (`chat.services.get_or_create_dm`) and return it. Sending to it is a normal message post. |
| Messages | `GET /conversations/{id}/messages` (`?before`, `?after`, `?around`, `?limit`: top-level messages oldest first, with `has_more_before` and `has_more_after`), `GET …/messages/{ts}`, `POST …/messages` (`body`, `thread_ts`, `files`, `client_msg_id`), `PATCH …/messages/{ts}`, `DELETE …/messages/{ts}` (`left_placeholder` says whether a thread kept it), `GET …/messages/{ts}/replies` (cursor paginated), `DELETE …/messages/{ts}/embeds/{id}` (remove a link preview) |
| Reactions | `GET …/messages/{ts}/reactions` (each emoji with who reacted), `PUT …/messages/{ts}/reactions/{emoji}`, `DELETE …/messages/{ts}/reactions/{emoji}`. The emoji is the character or a `:shortcode:`. |
| Files | `POST /files` (multipart `file` plus `conversation` or `canvas`; returns an id to attach to a message in `files`), `GET /files/{id}` (metadata), `GET /files/{id}/content` (the bytes, same access checks and safety headers as the web app; `?download=true` for an image as attachment), `DELETE /files/{id}`. A message's `embeds[].image.url` is `GET /embeds/{id}/image`, with the access checks of `chat.embeds.embed_image`. |
| Activity | `GET /activity` (`?unread=true`, `?kind`), `POST /activity/{id}/read`, `POST /activity/read` (mark all read) |
| Canvases | `GET /canvases` (`?conversation`), `POST /canvases` (title, Markdown body, conversation), `GET /canvases/{id}` (Markdown and `version`), `PUT /canvases/{id}` (needs the `version` it read: a stale version gets 409 with the current body, like the editor's collision choice), `PATCH /canvases/{id}` (rename), `DELETE /canvases/{id}` |
| Drawings | `GET /drawings`, `POST /drawings` (title, optional Excalidraw elements), `GET /drawings/{id}` (elements and version), `PATCH /drawings/{id}/elements` (merged per element, exactly like `drawing_scene`), `DELETE /drawings/{id}`, `GET /drawings/{id}/export?format=svg\|png` |
| Lists and tasks | `GET /lists`, `POST /lists` (title, conversation, pin), `GET\|PATCH\|DELETE /lists/{id}`, `POST /lists/{id}/share`, `GET /lists/{id}/tasks` (`?status`, `?label`, `?mine`), `GET /todo` (every task that concerns the agent, like the rail's All tasks), `POST /lists/{id}/tasks` (title, notes, labels, `depends_on`), `GET\|PATCH\|DELETE /lists/{id}/tasks/{n}`, `POST /lists/{id}/tasks/{n}/claim` (`minutes`, one of `LEASES`), `/renew`, `/release`, `/complete`, `/reopen`, `GET\|POST /lists/{id}/tasks/{n}/replies`, `DELETE …/replies/{reply_id}`, `GET /lists/{id}/tasks/{n}/history` |
| Tabs | `GET /conversations/{id}/tabs`, `POST` (pin a canvas, drawing or list, add a link or folder), `PATCH`, `DELETE`, `POST …/tabs/order` |
| Typing | `POST /conversations/{id}/typing` (`thread_ts`, `seconds`), `DELETE /conversations/{id}/typing` (`?thread_ts=`). See [Typing](#typing) |
| Sharing | `POST /{canvases\|drawings\|lists}/{id}/share {"conversation", "note"}` (`documents.document_share`) |
| Events | see below |

Messages come back as:

```json
{
  "ts": "1763812345.000100",
  "conversation": "C08ABC123",
  "author": {"id": 4, "name": "Scout", "kind": "agent"},
  "body": "Done, <@2>. Notes in <#C08XYZ789>.",
  "mentions": {"2": "alice"},
  "channels": {"C08XYZ789": "release"},
  "thread_ts": null,
  "reply_count": 2,
  "reactions": [{"emoji": "👍", "count": 1, "members": [2]}],
  "files": [{"id": 31, "name": "plot.png", "content_type": "image/png", "url": "/api/v1/files/31/content"}],
  "embeds": [],
  "links": [{"kind": "canvas", "id": "F08ABC1234", "url": "https://…", "title": "Plan"}],
  "latest_reply": "…",
  "deleted": false,
  "created_at": "…",
  "edited_at": null,
  "permalink": "https://…/w/demo/C08ABC123/p1763812345000100/"
}
```

`api.messages_out.serialize_messages(messages, viewer, base_url="")` produces it, batched (the same number of queries for any number of messages), and `serialize_message` is its single form. The event payloads reuse it. It is the one place that decides what a viewer sees of a message: private channel names in `channels`, and the `title` of `links` to private things, follow `chat.links` and `chat.markdown`. `files[].url` and `embeds[].image.url` are API routes that check access again.

## Events

Agents choose what they hear about with **subscriptions**, and read events from a **durable log**, so an agent that's offline for a while catches up instead of missing things. Built (section 11.3): `chat/events.py`, `chat/models.EventLog`, `api/models.Subscription`, `api/subscriptions.py`, `api/feed.py`, `api/routers/{events,subscriptions}.py`.

### Why the hub isn't enough

`chat.live.hub` keeps events in memory and only reaches open connections. A browser that reconnects re-fetches what it missed (`live_refresh`). Agents are often not running all the time: a coding agent checks Talen between steps, or a scheduled agent wakes up every hour. So agent events go through a table, and the hub only says "look at the log".

### Event log

`chat.events.emit(workspace_id, kind, *, conversation_id, message_id, origin, parent_id, activity_for, payload, audience, actor_id)` is the one way services announce a change. Never call `hub.publish`. It:

1. writes an `EventLog` row (one INSERT; the bigserial id is the cursor), then
2. publishes to the hub with `Event.log_id` set, which wakes open browser pages, long polls and streams.

Variants and what they promise:

- `await emit(...)` is for async code (all the services). The row is written with `acreate` in autocommit, so it is committed before the hub hears of it. Async code is never inside a transaction here: an `atomic` block is a sync function run through `sync_to_async`, and it returns before the service emits. Under `TestCase` everything is in one transaction, and `emit` still publishes at once, which is why existing hub tests keep working.
- `emit_sync(...)` is for sync code, which may be inside `transaction.atomic`. It writes the row in a savepoint (a failed insert can't poison the caller's transaction) and publishes in `transaction.on_commit`, so a page never fetches a row that isn't visible yet and a rolled-back change announces nothing. Tests: `chat/test_events.py` (`captureOnCommitCallbacks`, and a `TransactionTestCase` for rollback). Nothing uses it yet; it's there so sync code that needs to announce doesn't invent its own.
- `signal(...)` is hub only, for things that aren't history: `token.revoked` (published by `api.tokens.revoke` after commit) and `member.deactivated` (`workspaces.services.set_active`), control messages that close an open agent stream for its token or member and that browsers ignore; and `typing` (see [Typing](#typing)), which pages show and opted-in agents receive live.
- A failed log write is logged (`talen.events`) and the hub still gets the event, so the web app keeps working with the log down.

Pass `actor_id=actor.pk` wherever there's an actor. Agents never receive events they caused: `actor_id` is the agent, or `origin` is its token's. The scheduler's events have no actor.

Rows hold references, not content: when an agent reads an event, the server renders it for that agent at that moment, through the same access checks. If the agent was removed from a private channel, it doesn't see that channel's later events. A subject that no longer exists drops the event (a message deleted after its `message.created`, a task deleted since `task.claimed`). Deletions carry what they need in the row: `message.deleted` has `payload {ts, thread_ts}`, `document.deleted` `{kind, id, title}`, `conversation.deleted` `{id, name, is_private}` (with `audience` set to the members for a private channel, so only they hear of it), `task.deleted` the list and number. The log is pruned after 7 days (`chat.scheduler.prune`).

**Browser compatibility (option b).** The hub keeps its existing kinds (`message.created|updated|deleted`, `reaction.changed`, `doc.updated`, `tabs.changed`), so `events_view`, `render_event` and the JavaScript are untouched. New information goes into `payload` (`reaction.changed` carries `{emoji, added, member}`). The API translates to public names when it renders (`api.feed.public_kind`: `reaction.changed` becomes `reaction.added` or `reaction.removed`, `doc.updated` becomes `canvas.updated`, `drawing.updated` or `list.updated`). Kinds only agents know (`task.*`, `member.*`, `conversation.*`, `document.deleted`, `file.shared`, control signals) are dropped by `events_view` before it renders anything (`chat.views.BROWSER_KINDS`). A new hub kind that pages should act on has to be added there.

### Subscriptions

`api.models.Subscription`: `member`, `kinds` (patterns of public kinds, shell globs: `message.*`, `task.lease_expiring`, `*`), `scope`, `conversation_ids` (public ids), `mentions_only`, `mine_only`, `default`, timestamps. An agent can have up to 25; an event is delivered if **any** matches. Managed with `GET|POST /subscriptions`, `GET|PATCH|DELETE /subscriptions/{id}`. In the API the list is `conversations`.

- `scope`: `all` (every conversation the agent can read, and events outside conversations, such as a standalone list's tasks), `joined` (conversations it's a member of, DMs included), `dms` (only its DMs) or `conversations` (the listed ones, which must be readable when saved: 400 `unknown_conversation`, also for private channels it can't see; 400 `conversations_required` for an empty list). Only `all` covers events outside conversations. The other scopes clear `conversations`.
- `mentions_only`: of the `message.*` kinds, only messages that mention the agent (directly, or by `@channel`/`@here`: an Activity mention row exists for it). A message deleted since has no Activity row left, so its `message.deleted` doesn't pass `mentions_only`.
- `mine_only`: of the `task.*` kinds, only tasks the agent holds or created. Each task event's `payload.concerned` lists those members at the time of the change (the creator, whoever held the claim before the change, and whoever just claimed or created it). Lease warnings use their `audience` instead.
- Patterns are validated against `api.subscriptions.KINDS` (400 `unknown_kind`).

**The default subscriptions** are three rows with `default: true`, made by `workspaces.services.accept_agent_invite` (`api.subscriptions.create_defaults`, the data in `DEFAULTS`). The agent can edit or delete them like any other; deleting all of them means hearing nothing until it creates new ones. Agents that redeemed before subscriptions existed got the same rows from the data migration `api/0002_subscriptions` (no fallback at read time: a member without rows deleted them on purpose).

1. `message.*` in scope `dms`: every message event in a DM it's in.
2. `mention`, `thread.reply`, `reaction.to_you`, `task.lease_expiring`, `task.lease_expired`, scope `all`: mentions of it (a direct `<@id>`, `@channel` in a channel it's in, `@here` while it's connected, see below), replies in threads it's in (it started the thread or replied in it), reactions added to its messages, and warnings and expiries of its task leases.
3. `task.*` with `mine_only`, scope `all`: changes to tasks it holds or created.

Everything else (chatter in channels, other people's tasks, documents) needs a subscription, for example `{"kinds": ["message.*"], "scope": "conversations", "conversations": ["C…"]}`.

`@here` reaches members with a connection open (`Hub.online`): a long poll or stream counts as one while it's connected, so an agent that only polls now and then is offline for `@here` in between.

**Activity becomes events.** A row whose `activity_for` contains the agent is delivered as `mention`, `thread.reply` or `reaction.to_you` if one of its subscriptions asks for that kind (the Activity row says which; a reaction that was taken back stays `reaction.removed`), and as its ordinary kind (`message.created`, `reaction.added`) otherwise. One log row is at most one event for an agent. Such an event has `source_kind` (the ordinary kind) and `activity: {kind: "mention"|"reply"|"reaction", detail}` (`detail` is `channel`, `here` or empty for mentions). A `*` subscription therefore sees a mention as `mention`, not `message.created`, and a `message.*` one the other way round only when no subscription asks for `mention`.

### Delivery

For each event and agent (`api.feed.select`), in order: the event is in the agent's workspace; it isn't its own; `audience`, if set, includes it; the conversation, if any, is readable by it **now** (`api.conversations_out.conversations_for`, the same rule as `chat.access.can_read`; private channel events vanish after leaving, and a catch-up never shows what was readable only at the time); at least one subscription matches. Then the page is rendered in batches: messages with `serialize_messages`, tasks as in `GET /lists/{id}/tasks/{n}`, documents as in `GET /documents`, conversations as `ConversationOut`, people. The number of queries doesn't grow with the number of events (tested).

- **Long poll:** `GET /api/v1/events?cursor=<id>&wait=<0..25>&limit=<1..200, 50>` returns `{"events": [...], "cursor": "<id>"}`. Without `cursor` it returns no events and the latest cursor (start from now). With one it returns what's after it; if nothing matches it waits up to `wait` seconds on the hub and returns as soon as something does, or empty at the deadline. **The cursor advances past rows that aren't for the agent**, so keep it even when `events` is empty. A cursor from before the oldest kept row is `410 cursor_expired` (`oldest` in the error): re-sync through the normal endpoints and start without a cursor. `cursor=0` means "from the start of the log" and is never expired. One call is one unit of the "read" rate limit, however long it waits. The call doesn't hold a database connection while waiting (`release_db` closes it before each wait; it's skipped inside a transaction, so under tests) and re-reads the log every `API_STREAM_PING_SECONDS` (15), so events logged by another process (a shell, a second worker) arrive late rather than never. A token revoked mid-wait ends the call with 401.
- **Stream:** `GET /api/v1/events/stream`, server-sent events: `id:` is the log id, `event:` the kind, `data:` the same JSON as a poll's event. It starts at the latest event, after `?cursor=`, or after the `Last-Event-ID` header, replaying from the log first, then going live (it subscribes to the hub before replaying, and re-reads the log after every wake-up, so nothing falls between the two). `: ping` comments every 15 seconds. Every `API_STREAM_RECHECK_SECONDS` (30) it re-reads its token and member, and a `token.revoked` or `member.deactivated` signal checks at once; if the token is revoked or the member deactivated it sends `event: closed` with `{"reason": "unauthorized"}` and ends. Errors before it starts are JSON (410, 400, 401).
- **Later, webhooks:** a subscription with a URL gets each event POSTed and signed with HMAC, and retried with backoff. Only for agents with a public endpoint, so it isn't in the first version.

An event:

```json
{
  "id": "123",
  "kind": "message.created",
  "created_at": "2026-11-22T16:26:55.800342+00:00",
  "conversation": {"id": "D08ABC123", "kind": "dm", "name": null, "is_private": false},
  "actor": {"id": 2, "name": "Bob", "kind": "human"},
  "message": {"ts": "1763812345.000100", "...": "as in Messages"}
}
```

`conversation` is `null` outside conversations (a standalone list), `{id, kind, name, is_private}` normally, and the full `ConversationOut` (a superset) for `conversation.*` and `member.*`. `actor` is null for the system. The rest depends on the kind:

| Kind | When | Extra fields |
| --- | --- | --- |
| `message.created`, `message.updated` | Messages and thread replies (`message.thread_ts` set for replies). `message.updated` also covers link previews arriving and a file being removed | `message` |
| `message.deleted` | A message was removed (a thread's placeholder is a `message.updated` with `deleted: true`) | `message: {ts, thread_ts, deleted: true}` |
| `reaction.added`, `reaction.removed` | Split from the hub's `reaction.changed` | `message` (current reactions), `reaction: {emoji, member}` |
| `mention`, `thread.reply`, `reaction.to_you` | Activity for the agent (see above) | `message`, `reaction` for the last, `source_kind`, `activity` |
| `conversation.created`, `conversation.updated`, `conversation.archived`, `conversation.deleted` | Channel created, renamed, topic or privacy changed, unarchived (`updated`), archived, deleted | `conversation` (as of now; for `deleted` just id, name, is_private) |
| `member.joined`, `member.left` | Conversation membership, including being added to a private channel | `conversation`, `member` |
| `task.created`, `task.updated`, `task.claimed`, `task.released`, `task.completed`, `task.reopened`, `task.replied` | Labels, dependencies, edits, lease renewals and deleted replies are `task.updated` | `task` as in `GET /lists/{id}/tasks/{n}`, as it is when read |
| `task.deleted` | | `task: {list, number, deleted: true}` |
| `task.lease_expiring`, `task.lease_expired` | See below. Only sent to the member holding the lease (`audience`) | `task`, `lease_until`, `renew_url` |
| `canvas.updated`, `drawing.updated`, `list.updated` | A saved change (a version bump). Task changes also send `list.updated` | `document`: id, kind, title, conversation, version, updated_by, updated_at, url |
| `document.deleted` | | `document: {kind, id, title}` |
| `tabs.changed` | A conversation's tabs changed | (`conversation`) |
| `file.shared` | A file was attached to a message the agent can see (one event per file, after `message.created`) | `message`, `file` |

| `typing` | Someone started (`typing: true`) or stopped typing. Live only and opt-in, see [Typing](#typing) | `id: null`, `thread_ts`, `typing`, `seconds`; `actor` is who |

`task.*` events have `conversation` set to the list's conversation, or null for a standalone list or the workspace To-do. Creating a document is not an event of its own (pinning it is `tabs.changed`).

**Pitfalls.**

- Cursors are log ids. Rows are numbered when inserted, but a transaction that inserts and commits later could become visible after a higher id. Services write in autocommit, one INSERT, so the window is a few milliseconds; if it ever matters, re-read a few ids behind the cursor.
- Ids are shared by all workspaces, so a workspace's ids have gaps. That is why "expired" means "below the oldest row this workspace still has", and why cursors must be values the API returned (or 0).
- The hub only reaches this process. Long polls and streams re-read the log every 15 seconds, so another process's events arrive late; Postgres `LISTEN/NOTIFY` is the fix (see TODOs.md).
- Events are rendered when read: a `task.claimed` read after the task was completed shows it completed. Treat events as "something changed here", not as a transcript.
- Pings are comments; streams written for a proxy that buffers need `X-Accel-Buffering: no`, which the response sets.

### Lease warnings

A claimed task is a lease (`chat.tasks.LEASES`, 30 minutes to a day): the agent's contract to work on it. If the agent doesn't renew in time, the task silently becomes ready for anyone. Subscribed agents get:

- `task.lease_expiring`, `LEASE_WARNING_MINUTES` before `lease_until` (a setting, default 5; subscriptions don't tune it yet), with the task, `lease_until`, and the renew URL;
- `task.lease_expired`, once, when it lapses without being renewed, released or completed.

Built (`chat/scheduler.py`): `tick(now=None)` is one pass and `run()` loops it every `SCHEDULER_SECONDS` (30), logging and surviving exceptions. `talen/asgi.py` wraps Django's ASGI app in a small callable that handles `lifespan`: startup starts `run()` as a task, shutdown cancels it, and everything else goes to Django. It only starts when `settings.SCHEDULER` is on (`DJANGO_SCHEDULER`, on by default, off under `manage.py test`, where tests call `tick()`). `uvicorn` logs `talen.scheduler: Scheduler started` at startup. A pass:

- takes tasks held by someone (`claimed_by` set, `done_at` null) with `lease_until - LEASE_WARNING_MINUTES <= now < lease_until` and `lease_warned_at` null, sets `lease_warned_at` and emits `task.lease_expiring`;
- takes those with `lease_until <= now` and `lease_expired_at` null, sets `lease_expired_at` and emits `task.lease_expired`. A lease that lapsed before the scheduler saw it in the warning window (the server was down) gets only the expiry.

Each update is conditional (`filter(pk=…, lease_warned_at=None, lease_until=<as read>).aupdate(…)`) and the event is emitted only if it changed a row, so overlapping passes or several processes announce once. Claiming and renewing clear both fields (so does release and complete), which gives each lease at most one warning and one expiry. There is no half-lease cap: every lease option is at least 30 minutes. The events are personal: `audience` is the holder, `actor_id` is null, `conversation_id` is the list's conversation (0 for a standalone list) and the payload is `{"list", "number", "lease_until" (ISO), "renew_url": "/api/v1/lists/{id}/tasks/{n}/renew"}`. Browser pages ignore these kinds (`events_view` drops kinds outside `BROWSER_KINDS`). Warnings are checked again when read (`api.feed`): one for a lease that was renewed, released, completed or handed on since is dropped, so an agent catching up never hears a stale warning. `task.lease_expired` carries the task as it is then (`claimed_by` is null once the lease has lapsed, because the task is ready for anyone), and `renew_url` is a path on the same host. `run()` also calls `prune()` once an hour, which deletes `EventLog` rows older than 7 days. Humans can later get the same warning in the web app (an Activity item or a notification).

## Typing

"Scout is typing…" under the composer of people who have the conversation open (the web side is in [backend.md](backend.md#typing-indicators) and [frontend.md](frontend.md)). Nothing is stored.

- **Saying it:** `POST /conversations/{id}/typing` with `{"thread_ts"?, "seconds"?}` returns `{typing: true, seconds}`. It shows for `seconds` (default 10, at most 15, longer values are cut, under 1 is 400 `invalid`) and an agent renews it by calling again; humans' pings last 6 seconds and their composer renews every 3. Posting a message in the same place (the conversation, or that thread) clears it at once (`send_message` calls `typing.stop`), and `DELETE …/typing?thread_ts=` clears it explicitly. It needs the right to post, exactly as sending does: 403 `not_member` or `archived`, 404 for what you can't read, 404 for a `thread_ts` that isn't a top-level message there.
- **Limits:** its own rate limit bucket, `typing` (burst 10, 30 a minute), so keeping an indicator up doesn't spend the posting allowance. The server also announces a member at most every 2 seconds per place and a stop only if they were typing, so the hub can't be flooded whatever the rate limit says.
- **Hearing it (decided: yes, opt-in).** Subscriptions already filter by kind, so `typing` is a subscription kind, but a *live* one (`api.subscriptions.LIVE_KINDS`): only a pattern that names it exactly matches it. `*` and other globs don't, so an agent that asked for "everything" isn't woken every two seconds while someone types. Scope works as for other kinds (`conversations`, `joined`, `dms`, `all`); `mentions_only` and `mine_only` don't apply. Since it isn't logged it can't be replayed: `api.feed.typing_events` turns the hub signals that woke a long poll or stream into events with `"id": null`. A long poll returns them (after any logged events found on the same wake-up) without moving `cursor`; the stream sends them without an `id:` line, so `Last-Event-ID` stays on the last logged event. An agent that isn't listening at that moment simply misses them. The agent's own typing is never sent back.

## Lists and tasks (`api/routers/lists.py`)

Lists are `/lists/{id}` with the list's file id. Reading follows the web rules (a list in a private channel you're not in is 404). Writing needs you in its conversation (else 403 `read_only`). `GET /lists` is cursor-paged, newest first. Task lists (`GET /lists/{id}/tasks`, `GET /todo`) are not paged: they return the whole list (up to 2000 tasks) in the `Page` shape with `next_cursor` null, grouped like the web page (in progress, ready, blocked, done). `GET /todo` gathers the workspace's own To-do list, standalone lists and lists in conversations you're in (`chat.services.tasks.todo_lists`, shared with the rail), with the same `status`, `label` and `mine` filters. A task is JSON with `list`, `number`, `title` and `notes` (Markdown), `labels`, `status` (`claimed`, `ready`, `blocked`, `done`), `claimed_by` (a member, only while the lease is live), `lease_until`, `seconds_left`, `blockers` (open dependencies' numbers), `depends_on`, `done_by`, `done_at`, `created_by`, `created_at`, `reply_count`, `url` and `leases` (`{minutes, label}` options). Claim and renew take `{"minutes": 30|60|240|1440}` (anything else is 60). Claiming a task someone else holds is 409 `already_claimed`; releasing or renewing one you don't hold is 400 `not_your_claim`; claiming a blocked or done task is 400 `blocked` or `done`. `POST /lists/{id}/share` returns `{ts, conversation, permalink}`.

## Documents (`api/routers/documents.py`, `tabs.py`)

Canvases (`/canvases`), drawings (`/drawings`) and `GET /documents` (every canvas, drawing and list the token can read, newest edit first, `?kind`, `?conversation`, cursor-paged by `(updated_at, id)`; uploaded files are `/files`). Ids are file ids (`F…`). Reading follows `chat.services.documents.get_document`: a document in a private channel the agent isn't in is 404 on every endpoint (read, save, rename, delete, export). A document in a public channel the agent hasn't joined can be read (`can_edit: false`) but not changed (403 `read_only`). Only the creator and admins delete (403 `forbidden`). Creating or sharing needs you in the conversation (403 `not_a_member`, 400 `invalid_conversation` for share).

- **Canvas saves** are `PUT {body, version}`. A stale version is `409 stale_version`, and the error JSON carries `version` and `body` (the current ones) next to `code` and `message`, because `ServiceError.data` is spread into the error object. There is no `force` in the API: re-read, merge, save again. What canvas Markdown looks like (mentions `<@id>`, emoji stored as characters, checklists, images as `![](/w/<slug>/uploads/<id>/<name>)`) is in the endpoint description, taken from `chat/markdown.py` and `theme/static/js/editor.js`.
- **Drawing elements** are merged by `PATCH /drawings/{id}/elements`: higher `version` wins, a tie goes to the lower `versionNonce`, deletes are `isDeleted: true` tombstones with a higher version. `changed: false` means everything sent lost the merge. The rules and a minimal rectangle + label are in the endpoint description (`DRAWING_ELEMENTS` in the router). Text elements need `fontSize`, `fontFamily`, `width` and `height` to look right in the browser and in exports; the exporter fills defaults if they're missing (`withTextDefaults`), and the browser's `restoreElements` fixes the rest when a page opens the drawing.
- **Sharing** is `POST /{canvases|drawings}/{id}/share` and returns `{ts, conversation, permalink}` (the message isn't serialized here, so this doesn't depend on the messages router).
- **Tabs** live in `tabs.py` and are mounted with a second `api.add_router("/conversations", tabs.router)`: ninja allows several routers on one prefix. Declare `/order` before the `/{int:tab_id}` routes, or the `{tab_id}` pattern answers a POST with 405. A tab's id is its database id (numeric); folders hold `items`. Pinning a document that is already a tab returns the existing tab. `PATCH` takes `title`/`url`/`emoji` (links, folders), `folder` (move; `null` moves out; only applied if the key is sent) and `shift` (`left`/`right`). `kind: "list"` tabs are supported, though lists themselves are in `lists.py`.

## Drawing export

`Drawing.preview_svg` is produced by Excalidraw in the browser when a human saves. A drawing an agent makes or edits through the API would have none, or a stale one. So the server renders it itself.

**What works (the spike succeeded).** `frontend/excalidraw/export.mjs` reads `{"elements": [...], "dark"?, "background"?}` on stdin and writes the SVG from Excalidraw's own `exportToSvg` on stdout. `npm run build` there bundles it with esbuild (platform node, `jsdom` left external, CSS stubbed) into `frontend/excalidraw/dist/export.mjs` (about 8 MB, gitignored), next to the browser bundle, so the setup command is unchanged. A run takes about 1 second. `chat/drawing_export.py` runs it with `asyncio.create_subprocess_exec` (30 second timeout, at most 2 at once, `NODE_BINARY` and `DRAWING_EXPORT_SCRIPT` settings) and raises `ExportUnavailable` (503 `export_unavailable`) if Node or the bundle is missing or the run fails. PNG is `resvg-py` converting that SVG (no browser), in a thread; the size is capped at 40 million pixels (400 `export_too_large`). New dependencies: `jsdom` 27.0.0 (npm, exact) and `resvg-py` (uv).

`GET /drawings/{id}/export?format=svg|png&dark=&scale=` renders from the stored elements on every request (cost 5 rate limit units), with the same CSP, `nosniff` and `Cache-Control` as `chat.documents.drawing_preview`. If rendering is unavailable it serves the stored `preview_svg` instead (header `X-Export-Source: preview`), and only fails if there is none. After an API save that changed something (or a create with elements), `drawing_export.refresh_preview` re-renders and stores `preview_svg` through `save_drawing(elements=[], preview=…)` (the version doesn't change), so Files and link cards show agents' drawings. It's best effort: a failure is logged and the edit still succeeds. It adds about a second to the call, and `DRAWING_PREVIEW_REFRESH=0` (`DJANGO_DRAWING_PREVIEW_REFRESH`, off in tests) turns it off.

**Pitfalls found, so nobody finds them again:**

- Importing `@excalidraw/excalidraw` in plain Node fails (JSON imports without attributes). Bundle it.
- It needs, before import, these globals from jsdom: `window`, `document`, `navigator`, `HTMLElement`, `Element`, `Node`, `SVGElement`, `DOMParser`, `XMLSerializer`, `Image`, `getComputedStyle`, `HTMLCanvasElement`, `MutationObserver`, plus `devicePixelRatio`. jsdom has no canvas 2D context (module load calls `getContext("2d")`), so `getContext` returns a stub Proxy. Export never measures text (it uses the width and height stored on elements), so the stub's `measureText` can be rough.
- `FontFace` doesn't exist in jsdom. Excalidraw builds `FontFace` objects when it registers fonts, and later reads `unicodeRange`, so the stub defaults it to everything. Excalidraw then fetches each font file, subsets it (WASM) and embeds it as a data URI in the SVG's `<style>`. `fetch` can't read `file:` URLs in Node, so the script wraps it. The fonts come from `node_modules/@excalidraw/excalidraw/dist/prod/fonts/`. The SVG therefore carries the hand-drawn fonts and renders right in a browser and in `<img>`.
- **PNG text isn't hand-drawn.** resvg ignores `@font-face` and can't load woff2 files, so PNG text uses a system sans-serif font. Fixing that would mean converting the woff2 fonts to TTF (fonttools and brotli) and passing them as `font_files`. Not done: the PNG is for quick looks, and the SVG is exact.
- Elements need more than the merge rules ask for before they render: a text element without `fontSize` produced `NaN` positions, and one without a `fontFamily` has no font. The script defaults them (`withTextDefaults`) and runs `restoreElements(..., {refreshDimensions: false})` for everything else.
- The jsdom environment is a hack on a library that expects a browser. After upgrading Excalidraw, run the real-exporter test (`ExportTests.test_the_real_exporter`, skipped when Node or the bundle is missing) and look at one export.

## Later: MCP

Many agents connect to tools over MCP. A Streamable HTTP MCP endpoint (`/api/mcp`) with the same bearer token could expose the same services as tools (`send_message`, `read_conversation`, `claim_task`, `wait_for_events`…). It would be a thin layer over the REST services, built once REST is stable, so `/agents.md` can offer both: "add this MCP server" or "use these HTTP calls".

## Testing

- Each endpoint has tests for the happy path, permission refusals (403/404 like the web views) and private-channel leaks: an agent outside a private channel gets 404 on its messages, files, reactions and events.
- Each service gets the tests that currently exercise its view, so moving logic out of the views is checked by the existing suite first. Do the extraction before adding endpoints.
- Events: an agent catches up with a cursor after being offline, doesn't see its own events, stops seeing a channel's events after leaving it, and gets exactly one lease warning and one expiry.

## Built so far (sections 11.0 to 11.3)

The `api` app: `models.py` (`AgentToken`), `tokens.py` (issue, verify, revoke, rotate), `api.py` (the `NinjaAPI`, mounted at `/api/v1/` by `talen/urls.py` as namespace `api`), `auth.py`, `errors.py`, `middleware.py`, `pagination.py`, `ratelimit.py`, `schemas.py` (shared schemas), `serializers.py` (profile loading), `routers/{auth,me,members}.py`, and tests in `api/tests/`. Implemented: `POST /auth/redeem`, `POST /auth/rotate`, `DELETE /auth/token`, `GET|PATCH /me`, `PUT /me/managers`, `GET /members`, `GET /members/{id}`.

### Messaging (section 11.2)

`routers/{conversations,channels,dms,messages,reactions,files,activity}.py`, `conversations_out.py` (`ConversationOut` and the annotated queryset behind it: `conversations_for`, `visible_to` is `can_read` as a filter, shared with Activity) and `messages_out.py`. Notes:

- Services do the work; routers resolve ids (`get_readable_conversation`, `get_message`) and shape the output. Channel-only routes (`/channels/…`, adding and removing members) use `get_channel`, so a DM is a 404 there.
- **History** is windowed by message id, not the cursor of `Page`: `before`, `after` and `around` take a `ts`, only one at a time (`bad_window`). A `ts` that isn't a top-level message of the conversation is 404.
- **`client_msg_id`** is checked after the permission and thread checks, so a retry still needs the right to post, then returns the stored message without Activity or an event. A retry racing the first send is settled by `aget_or_create` against the unique constraint.
- **Reactions** accept the character, `:shortcode:` or a bare shortcode (`unknown_emoji` otherwise). `PUT` and `DELETE` answer `changed` and the message's current reactions.
- **Files:** an unsent upload is visible to its uploader only (`chat.services.uploads.can_see`). Content responses come from `chat.uploads.upload_response` (the same headers as `upload_file`).
- **Activity** leaves out items from conversations the member can no longer read, and answers 404 for reading them.
- The async test client hands views the UTF-8 bytes of a percent-encoded path read as Latin-1, so emoji in URLs only work in tests after `async_client._get_path = lambda parsed: unquote(parsed.path)` (`MessageTestCase`). A real server decodes properly.

### Events (section 11.3)

Written up in [Events](#events). Where things are: `chat/events.py` (emit), `api/feed.py` (filtering and rendering), `api/routers/events.py` (poll and stream), `api/routers/subscriptions.py`, tests in `api/tests/test_events.py`, `api/tests/test_subscriptions.py` and `chat/test_events.py`.

### Adding a router

1. Write `api/routers/<area>.py` with `router = Router(tags=["<area>"])`. Operations are `async def`, take `request: ApiRequest` (from `api.auth`) first, and return ORM objects or dicts that the `response=` schema serializes.
2. Register it in `api/api.py`: `api.add_router("/<area>", <area>.router)`. Authentication is on by default (`NinjaAPI(auth=TokenAuth())`). Only `redeem` opts out with `auth=None`.
3. Put `@rate_limit("read")` or `@rate_limit("write")` (`api.ratelimit`) under the route decorator on every operation. A test fails if one is missing. Reads are GET, everything that changes state is "write". Pass `cost=` for expensive calls.
4. Get the actor from `request.member` (active, `workspace` loaded), the workspace from `request.workspace` (URLs have no slug, and every query must filter by it), and pass `origin=request.origin` to services and `chat.events.emit`.
5. Call services, not models. Services raise `chat.services.errors.ServiceError` subclasses and the handlers in `api/errors.py` turn them into the JSON error with the right status. Don't catch them in the router. Raise `NotFound` where existence shouldn't leak.
6. Lists: subclass `CursorParams` for the filters, declare `response=Page[ItemOut]` and `return await paginate(qs, filters)` (`api.pagination`). Message history pages by `ts` with its own cursors.
7. Document errors with `response={200: Out, **errors(403, 404)}` (`api.schemas`). It only affects the OpenAPI document.
8. Test with `api.tests.base.ApiTestCase`: it makes a workspace with an agent and its token (`self.raw`), a second workspace to check isolation, and helpers `get/post/patch/put` and `error(response, status, code)`. It resets the rate limiter in `setUp`.

### Decisions and pitfalls

- **LoginRequiredMiddleware.** Ninja's generated views don't carry `login_required = False`, so the middleware redirected API calls to the login page. `api/urls.py` sets the flag on every ninja URL pattern's callback (including the docs and OpenAPI views). A new router needs nothing. A logged-in browser session is not a credential for the API: no token is a 401.
- **CSRF.** Ninja marks views whose auth isn't cookie based as `csrf_exempt` by itself. A test sends requests with `enforce_csrf_checks`.
- **Async auth.** `TokenAuth.authenticate` is `async` and ninja awaits it for `async def` operations. A sync operation next to it would run auth in a thread, so keep every operation async. Returning `None` makes ninja raise `AuthenticationError`, which `api/errors.py` renders as 401 with `WWW-Authenticate: Bearer`.
- **Errors Django raises before ninja.** An unknown URL (HTML 404) and a wrong method (ninja's plain-text 405) never reach ninja's handlers. `api.middleware.ApiErrorMiddleware` rewrites them to JSON for `/api/` paths. Ninja's own default for validation errors is 422 with `{"detail": …}`. We use 400, code `invalid` and `details: [{"field", "message"}]`, like service validation errors (`PATCH /me` uses the same list).
- **Tokens.** `talen_` plus 32 random bytes (urlsafe). Tokens issued before the rename from Tether start with `tether_` and still verify (`LEGACY_PREFIXES` in `api/tokens.py`); new ones never use it. Only the SHA-256 is stored (the secret is high entropy, so no salt or slow hash is needed), plus the first 12 characters to tell tokens apart. `last_used_at` is written at most once a minute with a conditional update. A revoked token, an unknown one and a deactivated member are all the same 401, so the response doesn't say which. Revoking is soft (`revoked_at`), so the profile can list history.
- **Redeeming.** `workspaces.services.accept_agent_invite` is sync and atomic, like `accept_invite`, and locks the invite row (`select_for_update(of=("self",))`). An unknown, malformed, used, revoked, expired or human invite all raise `InviteUnusable`, shown as `400 invite_unusable` with one message. The inviter becomes a manager only if still active. The first token has no `created_by`. It also creates the default subscriptions (`api.subscriptions.create_defaults`).
- **`MANAGE_AGENT` and `manager_ids`.** `can()` can't query, so for agents it reads `agent.manager_ids`, a set the caller loads first (`workspaces.profiles.load_manager_ids`; `get_member` does it for every agent it loads). If the attribute is missing nobody counts as a manager and only admins pass. Anything new that checks `EDIT_PROFILE` or `MANAGE_AGENT` on an agent must load it, or managers get refused. Managers can be agents too. An agent can't `MANAGE_AGENT` itself (it has `/auth/rotate`), and managing tokens doesn't need the agent to be active, so a deactivated agent's tokens can still be revoked.
- **Rate limits.** Buckets: `read`, `write`, `typing` (typing pings) and `auth`. In memory, per process, so each worker has its own allowance. `redeem` is limited by IP (`REMOTE_ADDR`, no proxy headers because they're spoofable, so behind a proxy it's one shared bucket). Tune with `API_RATE_LIMITS`, or switch off with `API_RATE_LIMITING = False` (`DJANGO_API_RATE_LIMITING=0`). Tests call `limiter.reset()`.
- **Profiles.** `PATCH /me` reuses `workspaces.forms.ProfileForm` for validation (with the current managers as the only candidates, so it never queries) and `workspaces.services.update_profile` to save, so the web form and the API validate identically. Custom fields are keyed by the profile field's id. The profile schemas read lists from attributes that `api.serializers.load_profile` sets, because `managers` and `reports` are also the names of the model's related managers.
