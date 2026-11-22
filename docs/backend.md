# Backend

## Async views and the ORM

Views are `async def`. Under ASGI, a sync database call from async code raises `SynchronousOnlyOperation`, so:

- Queries: use the async ORM (`aget`, `afirst`, `acount`, `aexists`, `acreate`, `async for … in qs`). Fetch related objects up front with `select_related` or `prefetch_related`. Accessing an unloaded FK attribute in async code is a sync query and raises.
- Current user: `await request.auser()`, not `request.user`.
- Session: `await request.session.aget(key)` and `await request.session.aset(key, value)`.
- Login and logout: `alogin`, `alogout`, `aauthenticate` from `django.contrib.auth`.
- **Forms that hit the database** run `is_valid()` (and `save()`) through `sync_to_async`. For example, `AuthenticationForm` calls `authenticate()`, and `UserCreationForm` checks username uniqueness. Forms without database validation can call `is_valid()` directly.
- **Writes that must be atomic** go in a sync function decorated with `@transaction.atomic` in the app's `services.py`, called with `await sync_to_async(fn)(…)`. The async ORM has no transactions. See `workspaces.services.create_workspace`.
- Templates are rendered synchronously by `render()`, so anything they touch must already be loaded. Pass lists (`[x async for x in qs]`), not lazy querysets, and resolve related objects in the view.

## Auth

- `LoginRequiredMiddleware` makes every view require login. Public views use `@login_not_required`: login, signup, `/health/` and the dev static file view in `tether/urls.py`. Without that exemption, CSS and JS on the login page would redirect to the login page.
- New public endpoints (webhooks, and the agent API later) also need `@login_not_required`, plus their own authentication.
- `accounts.views.safe_next_url` checks `next` with `url_has_allowed_host_and_scheme`. Use it for any redirect taken from user input.
- `LoginRequiredMiddleware` is sync, so Django runs it in a thread and loads the user through `request.user` there. Views then call `request.auser()`, which uses a separate cache, so a request costs two user lookups. Acceptable for now. A small async middleware could remove the duplicate if it matters.

## Workspaces and members

- A **`Member`** is a human or an agent in one workspace. Database constraints enforce that humans have a `user` and agents don't, and that a user has at most one member per workspace. Anything a person or agent *does* (messages, memberships, read state) points at `Member`.
- `role` is `owner`, `admin` or `member`. The creator of a workspace is its owner. Agents are always `member` (database constraint).
- **Removing a member deactivates them** (`deactivated_at`) instead of deleting the row, so their messages keep an author. `@workspace_view`, `active_workspaces()` and the DM picker only see active members. A deactivated member's open live connection runs until it reconnects, and is then refused.

## Permissions

- **Every check goes through `workspaces.permissions.can(member, action, obj)`**, in views (refuse with 403) and in templates (`{% load permissions %}{% can member "message.delete" message as allowed %}` to hide controls). Don't compare roles inline. Add a new `Action` and a rule instead, plus a row in `workspaces/tests/test_permissions.py`.
- `can` is pure, with no database queries, so templates can call it in loops. It also refuses objects from another workspace, using only loaded data (`_workspace_id`).
- **Rules that need a count** (a workspace keeps at least one active owner) live in `workspaces.services` (`change_role`, `set_active`). They check `can` first (`PermissionDenied`), then the rule (`RuleError`, whose message is shown to the user).
- Summary: owners do everything. Admins do everything except deleting the workspace and making or unmaking owners. Members create channels, manage the channels they created (rename, topic and description, archive, delete, change privacy, remove people), and edit and delete their own messages. Nobody edits someone else's message, but admins can delete it. `#general` can't be renamed, archived, deleted, made private or left, and nobody can be removed from it.
- **Archived channels** (`Conversation.archived_at`) stay readable but refuse posting, replies, reactions and edits (`write_refusal` in `chat.views`), drop out of the sidebar, and are listed last in the channel browser.
- **`@workspace_view`** (`workspaces/access.py`) is for views routed as `/w/<slug:slug>/…`. It swallows the `slug` argument and sets `request.workspace` and `request.member`. It raises 404 for non-members, so workspace slugs don't leak, and it remembers the workspace in the session so `/` can reopen it.
- Workspace slugs are derived from the name and made unique with `-2`, `-3`, … suffixes (`Workspace.unique_slug`).

## Conversations and messages

- **URLs use `Conversation.public_id`, never the database id.** It's Slack-style: `C` for channels or `D` for DMs, then 10 random characters from `0-9A-Z` (`chat/ids.py`), set on first `save()`. Routes take it as `<cid:conversation_id>`. That converter only matches IDs, so `/w/<slug>/<cid>/` doesn't shadow other workspace paths like `channels/new/`. `bulk_create` skips `save()`, so set `public_id` yourself when bulk-creating conversations. Session state and foreign keys still use the integer id.
- `Conversation` is a channel or a DM. Channel names are unique per workspace (database constraint) and normalised by `chat.forms.ChannelForm`: lowercase, spaces become hyphens.
- **Access:** any workspace member can read any public channel, but only channel members can post. Non-members see a "Join channel" bar. **Private channels** (`is_private`) and DMs return 404 to everyone except their members, admins and owners included. `chat.access.can_read` decides this, `chat.views.get_conversation` enforces it for every view and sets `conversation.is_member`, and the live stream checks it for every event.
- **Private channels:** nobody joins one on their own. Members add people from the Members tab of the channel details (`channel_add`), and the last member can't leave, since nobody could get back in. `channel_privacy` switches either way (`CHANGE_PRIVACY`: the creator or admins). Going public exposes the whole history to the workspace, so the Settings tab confirms first. Going private requires being a member, or an admin would lock themselves out. The browser lists public channels plus private ones you're in.
- **Channel details** (`channel_details`, `chat/channel_details.html`) is one modal with About, Members and Settings tabs. Tab switches, adds and removes re-render `#channel-details` inside the open dialog (`render_details` checks `HX-Target`). About edits one field at a time (`channel_field`, with `ChannelFieldForm` and `CHANNEL_FIELDS` in `chat.forms`) and answers with the row plus out-of-band copies of the header title, the modal title and the sidebar entry. Other viewers see renames and privacy changes on their next load: there's no live event for channel changes yet.
- **#general:** every workspace has one, and every member must be in it. Call `chat.services.join_default_channels(member)` whenever a member is added (`create_workspace` and `seed` do). Invites must call it too.
- **DMs** are `Conversation`s of kind `dm` between exactly two members, or one member messaging themselves. `dm_key` holds the sorted member ids (`"12:34"`, or `"12:12"` for yourself) and is unique per workspace, so always go through `chat.services.get_or_create_dm` rather than creating DMs directly. The check constraints reject a DM without a key. Templates show a DM's `partner` (the other member), which `attach_partners` loads in one query for any list of conversations.
- **Paging** is by message id, not time: `id < before` and `-id` ordering, served by the `message_page_idx` index. `load_page` fetches one extra row, so it knows whether older messages exist and can decorate the first message on the page relative to the one before it.
- **Thread replies** (`parent` set) never appear in a conversation's main list. Always filter `parent=None` for it. Threads are one level deep: views that take a parent use `get_message(..., top_level_only=True)`, so a reply can't be replied to or opened as a thread (404). Replies never mark a conversation unread.
- **Thread summaries** (`reply_count`, `last_reply_at`, up to 3 `reply_authors`) come from `attach_thread_summaries`, which uses three queries per page whatever the page size. `decorate_one` attaches them for single top-level messages. Grouping within a thread is decided against the previous reply (`siblings()`), not the main list.
- **Reactions:** `Reaction` (message, member, emoji) is unique per member and emoji, and toggled by `react_view`. Any emoji in `chat/static/chat/emoji.json` is accepted (`chat.emoji.is_emoji`). That file is also the picker's data, so the two can't disagree. Regenerate it with `scripts/build_emoji.py` (instructions in the script): it keeps fully-qualified emoji up to Emoji 15.0, because newer ones render as boxes on older systems, and leaves out skin-tone variants. `attach_reactions` groups a page's reactions in one query into `reaction_groups` that don't depend on the viewer: templates decide "you reacted" with `viewer.pk in group.member_ids`, so the same data serves every viewer's live render. Reacting needs conversation membership, like posting.
- **Message details:** call `attach_details(messages)` before rendering any message list. It attaches reactions to every message and thread summaries to top-level ones. `load_page`, `load_after`, `load_thread` and `decorate_one` already do.
- **Thread URLs:** `/w/<slug>/<cid>/messages/<id>/thread/` is both the htmx pane (pushed to the address bar) and, on a direct visit, the full conversation page with the pane open.
- `Message.created_at` is `auto_now_add`, so set a different timestamp with `.update()` after creating (`seed` does this).
- **Formatting:** bodies are stored as typed, in Markdown, and rendered per view by the `message_body` filter (`chat/markdown.py`, markdown-it-py). Raw HTML is escaped, `javascript:` and similar links are dropped by markdown-it's link validation, and images are disabled so a message can't make viewers' browsers fetch a URL. Markdown rather than Slack's mrkdwn because agents already write it; keep it that way so agents' messages render as they intend. Never mark a body safe any other way.
- **Editing and deleting:** authors edit and delete their own messages. A message with thread replies is soft-deleted (`deleted_at` set, body cleared) and shows as "This message was deleted.", so the thread survives. Other messages are deleted outright, and the response tells htmx to remove the element (`HX-Reswap: delete`).
- **Unread:** a channel is unread when someone else posted a top-level message after the viewer's `ConversationMember.last_read_at`. It's marked read on open, on posting, and when a live message arrives while it's open.
- In async views, attach already-loaded objects to related fields (`message.conversation = conversation`) before calling code that reads them. Otherwise the attribute access is a sync query and raises `SynchronousOnlyOperation`.

## Live updates (SSE)

- **Flow:** a view that changes a message calls `publish()` (`chat/views.py`). That puts an `Event` (kind, conversation id, message id, origin) on the in-process `chat.live.hub` for the workspace. Each open page holds one SSE connection (`events_view`, `/w/<slug>/events/?open=<cid>&client=<id>`) subscribed to that workspace. The connection renders the event **for its own viewer** (timezone, own-message actions) and sends it as an `oob` event: HTML with `hx-swap-oob` targets.
- **Thread replies** go to pages with that conversation open: an out-of-band append to `#thread-replies-<parent>` and a replacement of `#thread-summary-<parent>` and `#thread-count-<parent>`. The server doesn't track which pane each page has open. The client drops parts whose target isn't on the page (next point).
- **What a viewer gets:** for the open conversation, appended, replaced or deleted messages. For another channel they're in, the sidebar item re-rendered as unread. For a DM they're in, both DM lists re-rendered (`render_dm_lists`: the Home sidebar's `#dm-list` and the DMs tab's `#dm-panel-list`, of which only one is on the page), because they re-sort by activity and the DM may be new to them. The DMs tab also previews the last message, so a new message in the open DM re-renders `#dm-panel-list` too, and the sender's own POST response carries it when they're on the DMs tab. Everything else gets nothing, and `chat.access.can_read` gates all of it. Any new event kind (thread replies, reactions) must check access the same way, because the hub broadcasts to the whole workspace.
- **No echo:** each page load gets a random client id. It's sent as the `X-Tether-Client` header on htmx requests (set in `chat/shell.html`) and as `?client=` on the stream, and events whose `origin` matches are skipped. That's why the sender sees a message once (from its POST response) and other tabs, even the sender's own, see it once (from SSE).
- **Read state:** delivering a new message to a page that has that conversation open marks it read for the viewer.
- **Reconnects:** the extension reconnects on its own. `tether.js` then fetches `messages/?after=<last id>` to fill the gap. Edits and deletes missed in the gap only show up on reload.
- **Limits:** the hub is in-process, so it only works with **one server process**. Each open stream also holds a worker thread and a database connection for its lifetime, because the async ORM runs queries in a per-request thread. That's fine for development and small teams. Postgres `LISTEN/NOTIFY` (see TODOs.md) is the path to more processes. Watch connection counts against Postgres `max_connections`.
- Under the dev server, every reload drops all streams. Uvicorn's `--timeout-graceful-shutdown 1` cuts them so the restart isn't blocked (see dev-server.md).

## Tests

- Tests live in each app's `tests.py`. Use `TestCase` with `async def test_…` methods and `self.async_client`. `await self.async_client.aforce_login(user)` logs in.
- `setUpTestData` is sync: create fixtures with the sync ORM there.
- To test SSE, read `response.streaming_content` with `anext()` and publish to `chat.live.hub` between reads (see `chat.tests.LiveEventTests`). Wrap reads in `asyncio.wait_for` so a missing event fails instead of hanging.
- `AsyncClient` takes request headers as `headers={"HX-Request": "true"}`. Unlike the sync client, `HTTP_*` keyword arguments are **not** turned into headers, so they're silently ignored.
- The debug toolbar is off in tests. django-browser-reload stays installed, because `DEBUG` is read from the environment before the test runner forces it off.
- `seed` refuses to run unless `DEBUG` is on, because it creates users with a known password. Tests use `@override_settings(DEBUG=True)`.
